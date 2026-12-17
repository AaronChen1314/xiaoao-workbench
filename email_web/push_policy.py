"""Shared policy resolver. Existing secretary preferences remain the transport projection."""
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

BASE = dict(enabled=True,morning_enabled=True,morning_time='08:00',evening_enabled=True,evening_time='20:30',
            meeting_reminders_enabled=True,meeting_reminder_minutes=10,qq_enabled=True,email_enabled=True,
            quiet_enabled=False,quiet_start='22:00',quiet_end='07:00',notification_interval_minutes=0)
EXTRA = dict(memo_enabled=True,overdue_enabled=False,overdue_time='09:00',weekly_enabled=False,
             weekly_time='20:00',monthly_enabled=False,monthly_time='20:00',deadline_enabled=False,
             deadline_minutes=1440,followup_enabled=False,agenda_enabled=False,weather_am=False,
             report='标准',daily_limit=0,dual=False)
DEFAULTS = {**BASE,**EXTRA}
EVENTS = {
 'morning_brief':('晨间简报','morning_enabled','morning_time','今日会议、备忘与截止事项'),
 'weather_brief':('晚间简报','evening_enabled','evening_time','明后天天气与出行建议'),
 'meeting_reminder':('会议提醒','meeting_reminders_enabled','meeting_reminder_minutes','已预约会议开始前'),
 'memo_reminder':('日程与备忘','memo_enabled',None,'按单次或重复提醒时间'),
 'deadline':('任务截止','deadline_enabled','deadline_minutes','尚未完成的限期待办'),
 'overdue':('逾期汇总','overdue_enabled','overdue_time','仅在有逾期任务时发送'),
 'followup':('天气变化','followup_enabled',None,'晚报后风险升级时，最多一次'),
 'weekly':('每周简报','weekly_enabled','weekly_time','周日 · 未来七天安排'),
 'monthly':('每月简报','monthly_enabled','monthly_time','月末 · 下个月安排'),
}
NAMES = {**{k:v[0] for k,v in EVENTS.items()},'self_test':'测试通知','booking_confirmed':'会议预约',
         'booking_changed':'会议变更','booking_cancelled':'会议取消','series_reminder':'周期会议',
         'booking_failed':'预约异常','mail_delivery_alert':'邮件投递异常'}
CUSTOM = {'overdue','weekly','monthly','deadline'}


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc(dt):
    return dt.astimezone(timezone.utc).replace(tzinfo=None)


def read(key, lock=False):
    from models import PushRule
    q = PushRule.query.filter_by(scope=key)
    row = q.populate_existing().with_for_update().first() if lock else q.first()
    return json.loads(row.value) if row else {}


def save(key,value):
    from models import db,PushRule
    row=db.session.get(PushRule,key)
    if row is None:
        row=PushRule(scope=key)
        db.session.add(row)
    row.value=json.dumps(value,ensure_ascii=False,sort_keys=True)
    db.session.flush()


def profile(user,pref,rules=None):
    def get(k):
        return read(k) if rules is None else rules.get(k,{})
    system=get('system')
    team=get(f'team:{user.team_id}') if user.team_id else {}
    person=get(f'user:{user.id}')
    # Legacy rows lack per-field provenance. Preserve every non-default choice.
    legacy={k:getattr(pref,k) for k,v in BASE.items() if getattr(pref,k)!=v} if pref else {}
    own=person.get('own',legacy)
    values=dict(DEFAULTS)
    source=dict.fromkeys(values,'系统默认')
    locked={}
    for name,layer in [('系统默认',system.get('defaults',{})),('团队默认',team.get('defaults',{})),
                       ('指定默认',person.get('defaults',{})),('个人设置',own),('指定用户策略',person.get('force',{})),
                       ('团队强制',team.get('force',{})),('系统强制',system.get('force',{}))]:
        for k,v in layer.items():
            if k in values:
                values[k]=v
                source[k]=name
                if name in ('指定用户策略','团队强制','系统强制'): locked[k]=name
    if system.get('halt'):
        values['enabled']=False
        source['enabled']=locked['enabled']='系统暂停'
    return values,source,locked,own


def validate(patch):
    from secretary import SecretaryError
    if not isinstance(patch,dict) or not patch or set(patch)-set(DEFAULTS):
        raise SecretaryError('INVALID_SETTING','无法识别的设置')
    for k,v in patch.items():
        valid=type(v) is type(DEFAULTS[k])
        if valid and type(v) is str:
            valid=v in ('精简','标准','详细') if k=='report' else bool(re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d',v))
        if valid and type(v) is int:
            valid={'meeting_reminder_minutes':1<=v<=120,'deadline_minutes':1<=v<=10080,
                   'notification_interval_minutes':0<=v<=120,'daily_limit':0<=v<=100}.get(k,False)
        if not valid: raise SecretaryError('INVALID_SETTING','请检查时间、开关及数值范围')


def apply(user,pref,values):
    from secretary import refresh_meeting_reminders,SecretaryError
    from secretary_preferences import update,WINDOW_DEFAULTS
    from models import db
    if values['enabled'] and not (values['qq_enabled'] or values['email_enabled']) and (pref.qq_enabled or pref.email_enabled):
        raise SecretaryError('INVALID_CHANNEL','启用时请至少保留一个渠道')
    changes={k:v for k,v in values.items() if k in BASE and getattr(pref,k)!=v}
    windows={k:v for k,v in changes.items() if k in WINDOW_DEFAULTS}
    if windows: update(pref,windows)
    for k,v in changes.items(): setattr(pref,k,v)
    pref.updated_at=now_utc()
    db.session.flush()
    if changes.keys() & {'meeting_reminders_enabled','meeting_reminder_minutes','email_enabled','enabled'}:
        refresh_meeting_reminders(user,pref)


def legacy_change(user,pref,body):
    from secretary import SecretaryError
    changes={k:v for k,v in body.items() if k in BASE and getattr(pref,k)!=v}
    if not changes: return
    values,_,locked,own=profile(user,pref)
    if changes.keys() & locked.keys():
        raise SecretaryError('POLICY_LOCKED','部分设置由管理员统一管理，请刷新后重试',403)
    key=f'user:{user.id}'
    person=read(key)
    person.update(own={**own,**changes},mode='自定义')
    save(key,person)


def onboard_reminders(user):
    """Seed only at enrollment. Do not alter legacy preferences on first visit."""
    from models import db, SecretaryPreference
    db.session.flush()
    key=f'user:{user.id}'
    if db.session.get(SecretaryPreference,user.id) or read(key):
        return
    own={event[1]:name=='meeting_reminder' for name,event in EVENTS.items()}
    save(key,{'own':own,'mode':'自定义'})
    pref=SecretaryPreference(user_id=user.id)
    db.session.add(pref)
    db.session.flush()
    initialize(user,pref)


def initialize(user,pref):
    values,_,_,_=profile(user,pref)
    if any(values[k]!=BASE[k] for k in BASE):
        save(f'user:{user.id}',{**read(f'user:{user.id}'),'own':read(f'user:{user.id}').get('own',{})})
    for k in BASE: setattr(pref,k,values[k])


def local_day(now,pref):
    return now.replace(tzinfo=timezone.utc).astimezone(ZoneInfo(pref.timezone))


def slot(event,day):
    return event+'@'+day.isoformat()


def defer(pref,now,event):
    if pref is None or not getattr(pref,'user_id',None):return now
    if not getattr(pref,'enabled',True):return now+timedelta(minutes=10)
    person=read(f'user:{pref.user_id}')
    until=person.get('until')
    if until: return max(now,datetime.fromisoformat(until))
    return now


def daily_at(day,event,values,person,tz):
    from calendar import monthrange
    if event=='weekly' and day.weekday()!=6:return
    if event=='monthly' and day.day!=monthrange(day.year,day.month)[1]:return
    override=person.get('slots',{}).get(slot(event,day))
    if override=='skip':return
    stamp=datetime.combine(day,datetime.strptime(values[EVENTS[event][2]],'%H:%M').time(),tz)
    return stamp+timedelta(minutes=30 if override=='later' else 0)


def delivery_allowed(row,now):
    from models import db,SecretaryPreference,SecretaryMemo
    from secretary import _memo_version
    if row.event not in EVENTS:return True
    pref=db.session.get(SecretaryPreference,row.user_id)
    if not pref:return row.event not in CUSTOM
    values,_,_,_=profile(row.user,pref)
    if not values[EVENTS[row.event][1]]:return False
    if row.event=='weather_brief' and json.loads(row.payload_json).get('weather',{}).get('report',{}).get('update'):
        import os
        if not values['followup_enabled'] and str(row.user_id) not in os.environ.get('SECRETARY_WEATHER_FOLLOWUP_USERS','').split(','):return False
    if row.event=='deadline':
        memo=db.session.get(SecretaryMemo,row.memo_id)
        return bool(memo and memo.user_id==row.user_id and memo.status=='open' and memo.deadline_at and
                    memo.deadline_at>now and _memo_version(memo)==row.source_version and not memo.reminder_suppressed)
    if row.event in ('morning_brief','weather_brief','weekly','monthly','overdue'):
        day=local_day(row.expires_at-timedelta(hours=4),pref).date()
        if day!=local_day(now,pref).date():return False
        return read(f'user:{row.user_id}').get('slots',{}).get(slot(row.event,day))!='skip'
    return True


def notification_email_state(user):
    """Single Source of Truth for a user's personal notification email state."""
    from personal_email_service import resolve_notification_email
    return resolve_notification_email(user)


def notification_recipient(user):
    """Return the active personal notification email address or empty string."""
    state = notification_email_state(user)
    return state['email'] if state['email_enabled'] else ''


def unified_notification_policy(user):
    """Single Source of Truth for the 2-state QQ / Email notification routing policy."""
    from personal_email_service import get_unified_notification_policy
    return get_unified_notification_policy(user)
