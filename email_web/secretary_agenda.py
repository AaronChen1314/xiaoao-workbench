"""One bounded, owner-scoped agenda shared by web and trusted QQ reads.

Reminder and deadline are separate calendar events, never delivery receipts.
No meeting execution, provider call, notification or schedule mutation occurs.
"""
from datetime import timedelta, timezone
import json
from urllib.parse import urlsplit

from flask import current_app

EVENT_LIMIT = 60
EXTRA_LIMIT = 10
VIEWS = {'all', 'today', 'tomorrow', 'week', 'overdue'}


def stamp(value):
    return value.isoformat(timespec='microseconds')+'Z' if value else None


def join_url(value):
    if not isinstance(value, str) or len(value)>500:
        return None
    try:
        parsed=urlsplit(value)
        return value if parsed.scheme=='https' and parsed.hostname and not parsed.username and not parsed.password else None
    except ValueError:
        return None


def agenda(user, view='today', *, now=None):
    from models import MeetingBooking, SecretaryMemo
    from sqlalchemy import or_
    from secretary import SecretaryError, _utc_now, _memo_payload
    from secretary_tasks import period, query_memos
    if not current_app.config.get('SECRETARY_AGENDA_ENABLED', True):
        raise SecretaryError('AGENDA_DISABLED', '统一日程暂未启用，仍可分别查询会议与备忘。', 503)
    if not isinstance(view, str) or view not in VIEWS:
        raise SecretaryError('INVALID_VIEW', '请选择近期、今天、明天、本周或逾期。')
    now=now or _utc_now()
    start,end,_=period(user,view,now)
    from secretary import _tz, get_or_create_preference
    tz=_tz(get_or_create_preference(user,commit=False).timezone)
    if view=='all':start,end=now,now+timedelta(days=180)
    events={};overflow=False
    if view!='overdue':
        # An owner's personal agenda does not silently become a team/admin read.
        from meeting_scope import booking_scope
        meeting_query = MeetingBooking.query.filter(MeetingBooking.user_id == user.id,
            MeetingBooking.status == 'confirmed', MeetingBooking.hidden_at.is_(None),
            MeetingBooking.end_time > start, MeetingBooking.start_time < end)
        meetings = booking_scope(meeting_query, user).order_by(
            MeetingBooking.start_time, MeetingBooking.id).limit(EVENT_LIMIT + 1).all()
        overflow=len(meetings)>EVENT_LIMIT
        for row in meetings[:EVENT_LIMIT]:
            key=f'meeting:{row.id}'
            events[key]={'key':key,'kind':'meeting','types':['meeting'],'id':row.id,'title':row.title,
                'at':stamp(row.start_time),'end_time':stamp(row.end_time),'priority':'normal',
                'meeting_code':row.provider_meeting_code,'join_url':join_url(row.provider_join_url)}
        for name,label in [('due_at','reminder'),('deadline_at','deadline')]:
            column=getattr(SecretaryMemo,name)
            rows=SecretaryMemo.query.filter(SecretaryMemo.user_id==user.id,SecretaryMemo.status=='open',
                column>=start,column<end).order_by(column,SecretaryMemo.id).limit(EVENT_LIMIT+1).all()
            overflow=overflow or len(rows)>EVENT_LIMIT
            for row in rows[:EVENT_LIMIT]:
                at=stamp(getattr(row,name));key=f'memo:{row.id}:{at}'
                types=[kind for field,kind in [('due_at','reminder'),('deadline_at','deadline')] if getattr(row,field)==getattr(row,name)]
                if key not in events:events[key]={'key':key,'kind':'memo','types':types,'id':row.id,'title':row.text,
                    'at':at,'end_time':None,'priority':row.priority,'due_at':stamp(row.due_at),
                    'deadline_at':stamp(row.deadline_at),'revision':row.revision}
    events=sorted(events.values(),key=lambda item:(item['at'],0 if item['kind']=='meeting' else 1,
        {'high':0,'normal':1,'low':2}.get(item['priority'],1),item['key']))
    overflow=overflow or len(events)>EVENT_LIMIT
    # Current overdue work is labelled separately from the selected calendar.
    # A past reminder by itself never means that a task is overdue.
    base=query_memos(user)
    overdue=base.filter(SecretaryMemo.deadline_at<now).limit(EXTRA_LIMIT+1).all() if view in {'all','today','week','overdue'} else []
    unscheduled=base.filter(SecretaryMemo.deadline_at.is_(None),SecretaryMemo.due_at.is_(None)).limit(EXTRA_LIMIT+1).all() if view in {'all','today','week'} else []
    past_reminders=base.filter(SecretaryMemo.due_at<start,or_(SecretaryMemo.deadline_at.is_(None),
        SecretaryMemo.deadline_at>=now)).limit(EXTRA_LIMIT+1).all() if view in {'all','today','week'} else []
    result={'view':view,'timezone':tz.key,'start':stamp(start),'end':stamp(end),'generated_at':stamp(now),
        'events':events[:EVENT_LIMIT],'overdue':[_memo_payload(row) for row in overdue[:EXTRA_LIMIT]],
        'unscheduled':[_memo_payload(row) for row in unscheduled[:EXTRA_LIMIT]],
        'past_reminders':[_memo_payload(row) for row in past_reminders[:EXTRA_LIMIT]],
        'has_more':{'events':overflow,'overdue':len(overdue)>EXTRA_LIMIT,'unscheduled':len(unscheduled)>EXTRA_LIMIT,'past_reminders':len(past_reminders)>EXTRA_LIMIT}}
    result['message']=render(result)
    # QQ's existing bridge rejects responses above 256KiB. Preserve whole
    # records and mark truncation in has_more even when notes contain 1000 emoji;
    # the web list/search remains available for the rest of the records.
    while len(json.dumps(result,ensure_ascii=True).encode())>180*1024:
        group=max(['events','overdue','unscheduled','past_reminders'],key=lambda name:len(result[name]))
        if not result[group]:break
        result[group].pop();result['has_more'][group]=True
        result['message']=render(result)
    return result


def render(value):
    from zoneinfo import ZoneInfo
    from datetime import datetime
    tz=ZoneInfo(value['timezone'])
    def when(at):return datetime.fromisoformat(at.replace('Z','+00:00')).astimezone(tz).strftime('%m-%d %H:%M')
    def text(raw):return ' '.join(str(raw or '').split())[:160]
    names={'all':'近期日程（未来180天）','today':'今天的日程','tomorrow':'明天的日程','week':'本周日程','overdue':'当前逾期事项'}
    labels={'meeting':'会议','reminder':'提醒时间','deadline':'截止时间'}
    lines=[names[value['view']]+' · '+value['timezone']]
    for event in value['events'][:8]:
        label=' / '.join(labels[kind] for kind in event['types'])
        lines.append(f"• {when(event['at'])}｜{label}｜{text(event['title'])}")
    if not value['events'] and value['view']!='overdue':lines.append('所选时间没有已记录的会议、提醒或截止事项。')
    if value['overdue']:
        if value['view']!='overdue':lines.append('当前逾期（尚未完成）：')
        lines.extend(f"• {text(row['text'])}｜截止 {when(row['deadline_at'])}" for row in value['overdue'][:3])
    elif value['view']=='overdue':lines.append('目前没有超过截止时间的未完成事项。')
    if value['unscheduled']:
        lines.append('尚未定时间：')
        lines.extend('• '+text(row['text']) for row in value['unscheduled'][:3])
    return '\n'.join(lines)
