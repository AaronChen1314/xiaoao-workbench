"""Incremental task editing on the original SecretaryMemo, shared by web/QQ.

Model imports are local because tests and deployment checks create isolated
application registries. No user identity comes from task parameters.
"""
import re
import uuid
from datetime import datetime, timedelta, timezone

from flask import current_app
from sqlalchemy import and_, case, func, or_

TASK_FIELDS = {'priority', 'deadline_at'}
REPEAT_FIELDS = {'repeat', 'repeat_until'}


def enabled():
    return current_app.config.get('SECRETARY_TASKS_ENABLED', True)


def require_enabled():
    if not enabled():
        from secretary import SecretaryError
        raise SecretaryError('TASK_FEATURES_DISABLED', '待办扩展暂未启用，原有备忘功能仍可使用。', 503)


def timestamp(value, *, future=False, label='截止时间'):
    from secretary import SecretaryError, _utc_now
    if value in (None, ''):
        return None
    try:
        if not isinstance(value, str):
            raise ValueError()
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError()
        result = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        if future and result <= _utc_now():
            raise ValueError()
    except (ValueError, OverflowError):
        raise SecretaryError('INVALID_TASK_TIME', f'{label}无效，请使用带时区的时间' + ('，且必须在未来' if future else '')) from None
    return result


def fields(body):
    from secretary import SecretaryError
    if TASK_FIELDS.intersection(body):
        require_enabled()
    priority = body.get('priority', 'normal')
    if not isinstance(priority, str) or priority not in {'low', 'normal', 'high'}:
        raise SecretaryError('INVALID_PRIORITY', '优先级请选择普通、重要或较低。')
    return {'priority': priority, 'deadline_at': timestamp(body.get('deadline_at'))}


def period(user, view, now=None):
    from secretary import SecretaryError, _tz, _utc_now, get_or_create_preference
    if view not in {'all', 'today', 'tomorrow', 'week', 'overdue'}:
        raise SecretaryError('INVALID_VIEW', '请选择全部、今天、明天、本周或逾期。')
    tz = _tz(get_or_create_preference(user).timezone)
    now = now or _utc_now()
    today = now.replace(tzinfo=timezone.utc).astimezone(tz).date()
    first = today + timedelta(days=1 if view == 'tomorrow' else -today.weekday() if view == 'week' else 0)
    after = first + timedelta(days=7 if view == 'week' else 1)
    return (datetime.combine(first, datetime.min.time(), tz).astimezone(timezone.utc).replace(tzinfo=None),
            datetime.combine(after, datetime.min.time(), tz).astimezone(timezone.utc).replace(tzinfo=None), now)


def focus_scope(user):
    """Capture one server-owned local day for both selection and explanation."""
    from secretary import _tz, _utc_now, get_or_create_preference
    require_enabled()
    preference = get_or_create_preference(user)
    tz = _tz(preference.timezone)
    now = _utc_now()
    start, end, _ = period(user, 'today', now)
    return {'start': start, 'end': end, 'now': now, 'timezone': tz.key,
        'date': now.replace(tzinfo=timezone.utc).astimezone(tz).date().isoformat(),
        'selection_rule': '含已逾期、今天截止或提醒、未定时间的重要待办；先按已设优先级，同级按截止或提醒时间。'}


def focus_reasons(row, scope):
    reasons = []
    if row.deadline_at and row.deadline_at < scope['now']:
        reasons.append('overdue')
    elif row.deadline_at and scope['start'] <= row.deadline_at < scope['end']:
        reasons.append('deadline_today')
    if row.due_at and scope['start'] <= row.due_at < scope['end']:
        reasons.append('reminder_today')
    if row.deadline_at is None and row.due_at is None and row.priority == 'high':
        reasons.append('important_unscheduled')
    return reasons


def query_memos(user, include_done=False, filters=None, *, focus_context=None):
    from models import SecretaryMemo as Memo
    from secretary import SecretaryError
    filters = filters or {}
    view = filters.get('view') or 'all'
    status = filters.get('status_filter') or ('all' if include_done else 'open')
    if status not in {'open', 'done', 'archived', 'deleted', 'all'}:
        raise SecretaryError('INVALID_MEMO', '备忘状态无效。')
    if view == 'focus':
        status = 'open'
    query = Memo.query.filter_by(user_id=user.id)
    if status != 'all':
        query = query.filter_by(status=status)
    search = filters.get('q') or ''
    if not isinstance(search, str) or len(search) > 120:
        raise SecretaryError('INVALID_SEARCH', '搜索内容不能超过120字。')
    if search.strip():
        # Literal search: user % and _ are text, not wildcard permissions.
        query = query.filter(Memo.text.contains(search.strip(), autoescape=True))
    if view == 'focus':
        require_enabled()
        scope = focus_context or focus_scope(user)
        query = query.filter(or_(Memo.deadline_at < scope['end'],
            and_(Memo.due_at >= scope['start'], Memo.due_at < scope['end']),
            and_(Memo.deadline_at.is_(None), Memo.due_at.is_(None), Memo.priority == 'high')))
    elif view != 'all':
        require_enabled()
        start, end, now = period(user, view)
        date = func.coalesce(Memo.deadline_at, Memo.due_at)
        query = query.filter(Memo.deadline_at < now, Memo.status == 'open') if view == 'overdue' else query.filter(date >= start, date < end)
    return query.order_by(case((Memo.priority == 'high', 0), (Memo.priority == 'normal', 1), else_=2),
        func.coalesce(Memo.deadline_at, Memo.due_at).is_(None), func.coalesce(Memo.deadline_at, Memo.due_at), Memo.id)


def select_memo(user, body, status):
    from models import SecretaryMemo as Memo
    from secretary import SecretaryError
    raw = body.get('memo_id')
    query = Memo.query.filter_by(user_id=user.id)
    if raw is not None:
        if isinstance(raw, bool) or not re.fullmatch(r'[0-9]{1,19}', str(raw)) or not 0 < int(raw) <= 2**63-1:
            raise SecretaryError('INVALID_MEMO', '请提供有效的备忘记录。')
        query = query.filter_by(id=int(raw))
    else:
        require_enabled()
        # A rule edit targets the original task, not each generated occurrence.
        # This removes deterministic duplicates without guessing between roots.
        if REPEAT_FIELDS.intersection(body):
            query=query.filter(Memo.repeat_parent_id.is_(None))
        value = body.get('memo_query')
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            raise SecretaryError('MEMO_REFERENCE_REQUIRED', '你想调整哪件事？请说一下内容。')
        query = query.filter(Memo.status.in_(['archived', 'deleted'] if status == 'restore' else ['open', 'done']))
        exact = query.filter(Memo.text == value.strip()).limit(2).all()
        if len(exact) == 1:
            query = query.filter_by(id=exact[0].id)
        else:
            candidates = query.filter(Memo.text.contains(value.strip(), autoescape=True)).order_by(Memo.id).limit(6).all()
            if len(candidates) > 1:
                choices = '；'.join(row.text[:50] for row in candidates[:5])
                raise SecretaryError('MEMO_AMBIGUOUS', '有多条匹配，请说明具体是哪一条：' + choices)
            if not candidates:
                raise SecretaryError('MEMO_NOT_FOUND', '找不到这条备忘录', 404)
            query = query.filter_by(id=candidates[0].id)
    row = query.populate_existing().with_for_update().first()
    if not row:
        raise SecretaryError('MEMO_NOT_FOUND', '找不到这条备忘录', 404)
    return row


def complete_due_memos(now=None, limit=100):
    """Complete at most one bounded batch, leaving the reminder outbox alone."""
    from models import db, SecretaryMemo as Memo
    from secretary import _memo_version, _utc_now
    if not enabled():
        return 0
    now = now or _utc_now()
    rows = (Memo.query.filter(
        Memo.status == 'open', Memo.auto_completed_at.is_(None),
        Memo.due_at < now,
    ).order_by(Memo.due_at, Memo.id).limit(limit).with_for_update(skip_locked=True).all())
    for row in rows:
        row.reminder_version = _memo_version(row)
        row.status = 'done'
        row.completion_source = 'automatic'
        row.completed_at = row.auto_completed_at = row.updated_at = now
        row.revision += 1
    db.session.commit()
    return len(rows)


def change(user, body, status=None, *, commit=True):
    from models import db, SecretaryDelivery
    from secretary import SecretaryError, _memo_payload, _memo_version, _utc_now, _parse_due, MAX_MEMO_LENGTH
    if status in {'archived', 'restore'} or REPEAT_FIELDS.intersection(body) or TASK_FIELDS.intersection(body) or 'memo_query' in body:
        require_enabled()
    if status is not None and status not in {'open', 'done', 'deleted', 'archived', 'restore'}:
        raise SecretaryError('INVALID_MEMO', '无效的备忘录状态')
    row = select_memo(user, body, status)
    if 'expected_revision' in body and (type(body['expected_revision']) is not int or body['expected_revision'] != row.revision):
        raise SecretaryError('MEMO_CHANGED', '这条记录已更新，请刷新后再修改。', 409)
    target = row.archived_from or 'open' if status == 'restore' else status or row.status
    if status == 'restore' and row.status not in {'archived', 'deleted'}:
        return {'memo': _memo_payload(row), 'message': '这条记录已恢复，无需重复操作。'}
    if row.status in {'deleted', 'archived'} and status not in {'restore', 'deleted', 'archived'}:
        raise SecretaryError('MEMO_ARCHIVED', '请先恢复这条记录再修改。', 409)
    updates = {}
    if 'text' in body:
        value = body['text']
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_MEMO_LENGTH or any(ord(ch)<32 and ch not in '\n\t' for ch in value):
            raise SecretaryError('INVALID_MEMO', '备忘内容应为1到1000字。')
        updates['text'] = value.strip()
    if 'due_at' in body:
        updates['due_at'] = _parse_due(body['due_at'], user)
    parsed = fields({key: body[key] for key in TASK_FIELDS if key in body})
    updates.update({key: parsed[key] for key in TASK_FIELDS if key in body})
    updates = {key: value for key, value in updates.items() if getattr(row, key) != value}
    if not updates and row.status == target and not REPEAT_FIELDS.intersection(body):
        return {'memo': _memo_payload(row), 'message': '记录已是当前状态，无需重复修改。'}
    from secretary_repeats import configure,retire_future,materialize
    if REPEAT_FIELDS.intersection(body):
        previous_rule,previous_next=row.repeat_json,row.repeat_next_at
        configure(row,user,body,updates.get('due_at',row.due_at),updates.get('deadline_at',row.deadline_at),
            template_text=updates.get('text'),template_priority=updates.get('priority'),
            reuse_anchor=not {'due_at','deadline_at'}.intersection(updates))
        if previous_rule==row.repeat_json and not updates and row.status==target:
            row.repeat_next_at=previous_next
            return {'memo': _memo_payload(row), 'message': '记录已是当前状态，无需重复修改。'}
        retire_future(row,_utc_now())
    elif row.repeat_json and not row.repeat_parent_id and target in {'archived','deleted'}:
        retire_future(row,_utc_now())
    old_version = _memo_version(row)
    # Freeze the legacy hash before changing updated_at. Metadata edits and
    # closing/reopening a task must not silently re-arm an old reminder.
    row.reminder_version = old_version
    was_closed = row.status != 'open'
    was_automatically_done = row.status == 'done' and row.completion_source == 'automatic'
    next_due = updates.get('due_at', row.due_at)
    reminder_changed = ('due_at' in updates or ('text' in updates and row.due_at and row.due_at > _utc_now())
        or (target == 'open' and was_closed and next_due and next_due > _utc_now()))
    if reminder_changed:
        row.reminder_version = uuid.uuid4().hex
    for key, value in updates.items():
        setattr(row, key, value)
    if target in {'archived', 'deleted'} and row.status in {'open', 'done'}:
        row.archived_from = row.status
    row.status = target
    row.completed_at = (row.completed_at or _utc_now()) if target == 'done' else None
    if target == 'done':
        row.completion_source = row.completion_source or 'manual'
    elif target == 'open':
        row.completion_source = None
    if target != 'open':
        row.reminder_suppressed = True
    elif reminder_changed or (was_closed and not was_automatically_done):
        row.reminder_suppressed = not bool(row.due_at and row.due_at > _utc_now())
    row.updated_at = _utc_now(); row.revision += 1
    if status=='restore' and row.repeat_json and not row.repeat_parent_id:
        from secretary_repeats import next_occurrence
        import json
        row.repeat_next_at=next_occurrence(json.loads(row.repeat_json),_utc_now())
    if reminder_changed or target != 'open' or 'text' in updates:
        SecretaryDelivery.query.filter(SecretaryDelivery.user_id == user.id, SecretaryDelivery.memo_id == row.id,
            SecretaryDelivery.status.in_(['pending', 'retry', 'email_pending', 'email_retry'])).update(
                {'status': 'superseded', 'error_code': 'MEMO_CHANGED'}, synchronize_session=False)
    db.session.flush()
    if row.repeat_json and not row.repeat_parent_id:materialize(row,_utc_now())
    if commit:
        db.session.commit()
    return {'memo': _memo_payload(row), 'message': {'done':'已完成。','archived':'已归档，可随时恢复。',
        'deleted':'已移入回收站，可恢复。','restore':'已恢复；过去的提醒不会重新发送。'}.get(status, '已更新备忘录。')}
