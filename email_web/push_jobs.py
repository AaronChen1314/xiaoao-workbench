"""Additional reminders use the existing secretary queue, locks, and recipient checks."""
import json
from datetime import datetime,timedelta
from calendar import monthrange
from push_policy import EVENTS, CUSTOM, daily_at, utc, local_day, read, profile, now_utc


def summary(user,pref,event,day):
    from models import SecretaryMemo as M,MeetingBooking as B
    from zoneinfo import ZoneInfo
    zone=ZoneInfo(pref.timezone)
    first=day+timedelta(days=1)
    end=first+timedelta(days=7 if event=='weekly' else monthrange(first.year,first.month)[1] if event=='monthly' else 1)
    start,stop=[utc(datetime.combine(d,datetime.min.time(),zone)) for d in (first,end)]
    tasks=M.query.filter_by(user_id=user.id,status='open')
    if event=='overdue':
        total=tasks.filter(M.deadline_at<now_utc()).count()
        return f'仍有 {total} 项逾期待办，请打开个人秘书处理。' if total else ''
    meetings=B.query.filter(B.user_id==user.id,B.status=='confirmed',B.hidden_at.is_(None),
                           B.start_time>=start,B.start_time<stop).count()
    due=tasks.filter(M.deadline_at>=start,M.deadline_at<stop).count()
    memos=tasks.filter(M.due_at>=start,M.due_at<stop,M.reminder_suppressed.is_(False)).count()
    title={'weekly':'未来七天','monthly':'下个月','weather_brief':'明天'}[event]
    return f'{title} · {meetings} 场会议，{memos} 条备忘提醒，{due} 项任务截止'


def schedule(user,pref,bindings,now,local,values,person):
    from secretary import _daily_delivery,_insert_delivery,_memo_version
    from models import SecretaryMemo as M, SecretaryDelivery as D
    count=0
    for event in ('weekly','monthly','overdue'):
        if not values[EVENTS[event][1]]: continue
        at=daily_at(local.date(),event,values,person,local.tzinfo)
        if at and at<=local<at+timedelta(hours=4):
            text=summary(user,pref,event,local.date())
            if not text:continue
            for b in bindings:
                key=f"{event}:{user.id}:{local.date()}:{b.id if b else 'email'}"
                count+=_daily_delivery(user,b,event,key,utc(at),pref,lambda:text)
    if values['deadline_enabled']:
        tasks=M.query.filter(M.user_id==user.id,M.status=='open',M.reminder_suppressed.is_(False),
            M.deadline_at>now,M.deadline_at<=now+timedelta(minutes=values['deadline_minutes'])).order_by(M.deadline_at).limit(100)
        for m in tasks:
            due=m.deadline_at-timedelta(minutes=values['deadline_minutes'])
            decision=person.get('slots',{}).get(f'deadline#{m.id}#{_memo_version(m)}')
            if decision=='skip' or decision=='later' and now<due+timedelta(minutes=30):continue
            if m.due_at and abs((m.due_at-due).total_seconds())<300 and values['memo_enabled']:continue
            version=_memo_version(m)
            if D.query.filter_by(user_id=user.id,event='deadline',memo_id=m.id,source_version=version).first():continue
            for b in bindings:
                key=f"deadline:{user.id}:{m.id}:{version}:{b.id if b else 'email'}"
                count+=int(_insert_delivery(user,b,'deadline',key,now,'任务即将截止',memo=m,pref=pref))
    return count


def text_for(row):
    from models import db,SecretaryPreference,SecretaryMemo
    pref=db.session.get(SecretaryPreference,row.user_id)
    if row.event=='deadline':
        m=db.session.get(SecretaryMemo,row.memo_id)
        return f'任务截止 · {local_day(m.deadline_at,pref):%m/%d %H:%M}\n{m.text}'
    return summary(row.user,pref,row.event,local_day(row.scheduled_at,pref).date())


def decorate(row,text):
    if row.event not in EVENTS:return text
    from models import db,SecretaryPreference
    pref=db.session.get(SecretaryPreference,row.user_id)
    values=profile(row.user,pref)[0]
    if row.event=='morning_brief':
        morning=json.loads(row.payload_json).get('weather',{}).get('morning')
        if morning and values['weather_am']:text=morning+'\n'+text
    if values['report']=='精简' and row.event=='morning_brief':
        text='\n'.join(text.splitlines()[:5])
    if values['report']=='详细' and row.event=='morning_brief':
        text+='\n可在个人秘书中查看全部日程及未完成事项。'
    prefix=read('system').get('templates',{}).get(row.event,'')
    return (prefix.replace('{类型}',EVENTS[row.event][0])+'\n' if prefix else '')+text


def gate(row,pref,now):
    from models import SecretaryDelivery as D
    from push_policy import delivery_allowed
    if row.event not in EVENTS:return None
    if not delivery_allowed(row,now):return 'POLICY_SKIPPED'
    if row.event=='overdue' and not text_for(row):return 'NO_LONGER_DUE'
    if values_dual_copy(row) and not profile(row.user,pref)[0]['dual']:return 'POLICY_SKIPPED'
    if row.event in ('meeting_reminder','deadline','memo_reminder'):return None
    limit=profile(row.user,pref)[0]['daily_limit']
    if limit and not (row.target_openid=='' and values_dual_copy(row)):
        start=utc(local_day(now,pref).replace(hour=0,minute=0,second=0,microsecond=0))
        if D.query.filter(D.user_id==row.user_id,D.sent_at>=start,D.event.in_(['weekly','monthly','morning_brief','weather_brief','overdue'])).count()>=limit:
            return 'DAILY_LIMIT'
    return None


def mirror_email(row):
    """After QQ acceptance enqueue a separately keyed mail copy only for opt-in digests."""
    if row.event not in ('morning_brief','weather_brief','weekly','monthly','overdue'):return
    from models import db,SecretaryDelivery as D,SecretaryPreference
    from secretary import _delivery_key
    from reminder_channel import recipient as _recipient
    pref=db.session.get(SecretaryPreference,row.user_id)
    if not pref or not pref.email_enabled or not profile(row.user,pref)[0]['dual'] or not _recipient(row.user):return
    from sqlalchemy.exc import IntegrityError
    key=_delivery_key(f'dual:{row.user_id}:{row.event}:{row.expires_at}:{row.source_version}')
    if D.query.filter_by(delivery_key=key).first():return
    try:
        with db.session.begin_nested():
            db.session.add(D(user_id=row.user_id,event=row.event,account_id='default',target_openid='',
                delivery_key=key,scheduled_at=row.scheduled_at,expires_at=row.expires_at,
                status='email_pending',source_version=row.source_version,payload_json=row.payload_json))
            db.session.flush()
    except IntegrityError:
        return


def values_dual_copy(row):
    from secretary import _delivery_key
    return row.delivery_key==_delivery_key(f'dual:{row.user_id}:{row.event}:{row.expires_at}:{row.source_version}')
