"""Bounded rolling task occurrences, stored in the original memo table.

A root stores a fixed local-calendar anchor and next cursor. Generated children
are unique by (root, occurrence), keep independent completion, and never recurse.
"""
import calendar
import json
import uuid
from datetime import date, datetime, timedelta, timezone

from sqlalchemy.exc import IntegrityError

HORIZON_DAYS = 7


def local_utc(value, tz):
    """Reject nonexistent local times; choose first fold deterministically."""
    aware = value.replace(tzinfo=tz, fold=0)
    utc = aware.astimezone(timezone.utc)
    return utc.replace(tzinfo=None) if utc.astimezone(tz).replace(tzinfo=None) == value else None


def next_occurrence(spec, after):
    from secretary import _tz
    tz = _tz(spec['timezone'])
    anchor = datetime.fromisoformat(spec['anchor'])
    local_after = after.replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
    rule = spec['rule']
    if rule == 'monthly':
        step = max(0, (local_after.year-anchor.year)*12 + local_after.month-anchor.month)
        for _ in range(25):
            month_index = anchor.year*12+anchor.month-1+step
            year, month = divmod(month_index, 12);month += 1
            if year > 9999:return None
            candidate = anchor.replace(year=year,month=month,day=min(anchor.day,calendar.monthrange(year,month)[1]))
            utc = local_utc(candidate,tz)
            if utc and utc > after:return utc if not spec.get('until') or candidate.date() <= date.fromisoformat(spec['until']) else None
            step += 1
    else:
        step = 7 if rule == 'weekly' else 1
        gap = max(0, (local_after.date()-anchor.date()).days)
        candidate = anchor+timedelta(days=(gap//step)*step)
        for _ in range(15):
            utc = local_utc(candidate,tz)
            if utc and utc > after and (rule != 'weekdays' or candidate.weekday()<5):
                return utc if not spec.get('until') or candidate.date() <= date.fromisoformat(spec['until']) else None
            candidate += timedelta(days=step)
    return None


def configuration(user, body, due_at, deadline_at, *, now=None, stored=None):
    from secretary import SecretaryError, _tz, _utc_now, get_or_create_preference
    from secretary_tasks import require_enabled
    if 'repeat' not in body:return None
    require_enabled()
    rule = body['repeat']
    if rule in (None, 'none'):return None
    if not isinstance(rule,str) or rule not in {'daily','weekly','weekdays','monthly'}:
        raise SecretaryError('INVALID_REPEAT','重复方式请选择每天、每周、工作日或每月。')
    anchor = due_at or deadline_at
    if stored:
        # Editing a saved rule does not require changing its completed first
        # occurrence or adopting a subsequently changed personal timezone.
        zone=stored['timezone'];local=datetime.fromisoformat(stored['anchor'])
    else:
        if not anchor or anchor <= (now or _utc_now()):
            raise SecretaryError('INVALID_REPEAT','重复任务需要至少一个未来的提醒或截止时间。')
        zone = get_or_create_preference(user).timezone
        local = anchor.replace(tzinfo=timezone.utc).astimezone(_tz(zone)).replace(tzinfo=None)
    if not stored and rule=='weekdays' and local.weekday()>=5:
        raise SecretaryError('INVALID_REPEAT','工作日重复的首次日期请选择周一至周五。')
    until = body.get('repeat_until') or None
    if until is not None:
        try:
            if not isinstance(until,str) or len(until)!=10:raise ValueError()
            if date.fromisoformat(until)<local.date():raise ValueError()
        except ValueError:raise SecretaryError('INVALID_REPEAT','重复结束日期应为首次事项当天或之后的日期。') from None
    return {'rule':rule,'timezone':zone,'anchor':local.isoformat(),'until':until,
        'reminder_offset':stored['reminder_offset'] if stored else (due_at-anchor).total_seconds() if due_at else None,
        'deadline_offset':stored['deadline_offset'] if stored else (deadline_at-anchor).total_seconds() if deadline_at else None}


def configure(row, user, body, due_at, deadline_at, *, template_text=None, template_priority=None, reuse_anchor=False):
    from secretary import SecretaryError,_utc_now,_tz
    if row.repeat_parent_id:
        raise SecretaryError('REPEAT_INSTANCE','这是单次事项；请在原重复任务中修改重复规则。',409)
    previous=json.loads(row.repeat_json) if row.repeat_json else None
    body=dict(body)
    if 'repeat' not in body:
        if not previous:raise SecretaryError('INVALID_REPEAT','这条记录尚未设置重复方式。')
        body['repeat']=previous['rule']
    if previous and 'repeat_until' not in body:body['repeat_until']=previous.get('until')
    spec = configuration(user,body,due_at,deadline_at,stored=previous if reuse_anchor else None)
    if spec:
        spec['text']=template_text if template_text is not None else previous.get('text',row.text) if previous else row.text
        spec['priority']=template_priority if template_priority is not None else previous.get('priority',row.priority) if previous else row.priority
    row.repeat_json = json.dumps(spec,sort_keys=True) if spec else None
    anchor = due_at or deadline_at
    if spec and previous and reuse_anchor:
        anchor=max(_utc_now(),local_utc(datetime.fromisoformat(spec['anchor']),_tz(spec['timezone'])))
    row.repeat_next_at = next_occurrence(spec,anchor) if spec else None


def retire_future(row, now):
    from models import db,SecretaryMemo,SecretaryDelivery
    children=SecretaryMemo.query.filter(SecretaryMemo.user_id==row.user_id,
        SecretaryMemo.repeat_parent_id==row.id,SecretaryMemo.repeat_occurrence_at>now,
        SecretaryMemo.status=='open').order_by(SecretaryMemo.id).with_for_update().all()
    for child in children:
        child.archived_from=child.status;child.status='archived';child.reminder_suppressed=True
        child.updated_at=now;child.revision+=1
        child.repeat_json='{"retired_by_rule":true}'
    ids=[child.id for child in children]
    if ids:SecretaryDelivery.query.filter(SecretaryDelivery.memo_id.in_(ids),
        SecretaryDelivery.status.in_(['pending','retry','email_pending','email_retry'])).update(
            {'status':'superseded','error_code':'REPEAT_CHANGED'},synchronize_session=False)


def materialize(root, now, *, maximum=20):
    from models import db,SecretaryMemo
    from secretary import _tz
    if not root.repeat_json or root.status not in {'open','done'}:return 0
    spec=json.loads(root.repeat_json);next_at=root.repeat_next_at
    if next_at and next_at < now-timedelta(hours=24):
        next_at=next_occurrence(spec,now-timedelta(hours=24))
    added=0
    for _ in range(maximum):
        if not next_at or next_at>now+timedelta(days=HORIZON_DAYS):break
        exists=SecretaryMemo.query.filter_by(repeat_parent_id=root.id,repeat_occurrence_at=next_at).first()
        if exists and exists.status=='archived' and exists.repeat_json=='{"retired_by_rule":true}':
            exists.status='open';exists.archived_from=None;exists.repeat_json=None
            exists.text=spec.get('text',root.text);exists.priority=spec.get('priority',root.priority)
            exists.due_at=next_at+timedelta(seconds=spec['reminder_offset']) if spec['reminder_offset'] is not None else None
            exists.deadline_at=next_at+timedelta(seconds=spec['deadline_offset']) if spec['deadline_offset'] is not None else None
            exists.reminder_suppressed=False;exists.reminder_version=uuid.uuid4().hex
            # Reopening is an edit, even when it comes from a rule rather than
            # a single-task endpoint. Reject pages loaded while it was retired.
            exists.updated_at=now;exists.revision+=1
        if not exists:
            child=SecretaryMemo(user_id=root.user_id,text=spec.get('text',root.text),priority=spec.get('priority',root.priority),
                due_at=next_at+timedelta(seconds=spec['reminder_offset']) if spec['reminder_offset'] is not None else None,
                deadline_at=next_at+timedelta(seconds=spec['deadline_offset']) if spec['deadline_offset'] is not None else None,
                repeat_parent_id=root.id,repeat_occurrence_at=next_at,reminder_version=uuid.uuid4().hex)
            try:
                with db.session.begin_nested():db.session.add(child);db.session.flush()
                added+=1
            except IntegrityError:
                if not SecretaryMemo.query.filter_by(repeat_parent_id=root.id,repeat_occurrence_at=next_at).first():raise
        next_at=next_occurrence(spec,next_at)
    root.repeat_next_at=next_at
    return added


def generate(now=None, limit=50):
    from models import db,SecretaryMemo,User
    from secretary import _utc_now
    from secretary_tasks import enabled
    if not enabled():return 0
    now=now or _utc_now();added=0
    ids=[row[0] for row in db.session.query(SecretaryMemo.id).join(User).filter(User.is_active_flag.is_(True),
        SecretaryMemo.status.in_(['open','done']),SecretaryMemo.repeat_parent_id.is_(None),SecretaryMemo.repeat_json.isnot(None),
        SecretaryMemo.repeat_next_at<=now+timedelta(days=HORIZON_DAYS)).order_by(SecretaryMemo.repeat_next_at,SecretaryMemo.id).limit(limit).all()]
    for id_ in ids:
        root=SecretaryMemo.query.filter_by(id=id_).populate_existing().with_for_update(skip_locked=True).first()
        if root:added+=materialize(root,now)
        db.session.commit()
    return added


def payload(row):
    spec=json.loads(row.repeat_json) if row.repeat_json else {}
    return {'repeat':spec.get('rule','none'),'repeat_until':spec.get('until'),
        'repeat_timezone':spec.get('timezone'),
        'repeat_parent_id':row.repeat_parent_id,'repeat_next_at':row.repeat_next_at.isoformat()+'Z' if row.repeat_next_at else None}
