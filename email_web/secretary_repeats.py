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
    rule=spec.get('rule','none')
    is_recurring=bool(row.repeat_parent_id or (rule and rule!='none'))
    return {'repeat':rule,'repeat_until':spec.get('until'),
        'repeat_timezone':spec.get('timezone'),
        'repeat_parent_id':row.repeat_parent_id,
        'repeat_occurrence_at':row.repeat_occurrence_at.isoformat()+'Z' if row.repeat_occurrence_at else None,
        'is_recurring':is_recurring,
        'repeat_next_at':row.repeat_next_at.isoformat()+'Z' if row.repeat_next_at else None}


def _supersede_deliveries(user_id, memo_ids, code='MEMO_CHANGED'):
    from models import SecretaryDelivery
    if not memo_ids:
        return
    SecretaryDelivery.query.filter(
        SecretaryDelivery.user_id == user_id,
        SecretaryDelivery.memo_id.in_(list(memo_ids)),
        SecretaryDelivery.status.in_(['pending', 'retry', 'email_pending', 'email_retry']),
    ).update({'status': 'superseded', 'error_code': code}, synchronize_session=False)


def _promote_next_child_as_root(root, now):
    """When deleting/archiving only the root occurrence, promote the next open child to keep the series alive."""
    from models import db, SecretaryMemo
    if not root.repeat_json:
        return None
    materialize(root, now)
    db.session.flush()
    future_children = (
        SecretaryMemo.query.filter(
            SecretaryMemo.user_id == root.user_id,
            SecretaryMemo.repeat_parent_id == root.id,
            SecretaryMemo.status == 'open',
        )
        .order_by(SecretaryMemo.repeat_occurrence_at.asc(), SecretaryMemo.id.asc())
        .with_for_update()
        .all()
    )
    if not future_children:
        return None
    new_root = future_children[0]
    new_root.repeat_parent_id = None
    new_root.repeat_occurrence_at = None
    new_root.repeat_json = root.repeat_json
    new_root.repeat_next_at = root.repeat_next_at
    new_root.updated_at = now
    new_root.revision += 1
    for sibling in future_children[1:]:
        sibling.repeat_parent_id = new_root.id
        sibling.updated_at = now
    return new_root


def _apply_row_fields(row, updates, target, now):
    from secretary import _memo_version
    old_version = _memo_version(row)
    row.reminder_version = old_version
    was_closed = row.status != 'open'
    was_automatically_done = row.status == 'done' and row.completion_source == 'automatic'
    next_due = updates.get('due_at', row.due_at)
    reminder_changed = (
        'due_at' in updates
        or ('text' in updates and row.due_at and row.due_at > now)
        or (target == 'open' and was_closed and next_due and next_due > now)
    )
    if reminder_changed:
        row.reminder_version = uuid.uuid4().hex
    for key, value in updates.items():
        setattr(row, key, value)
    if target in {'archived', 'deleted'} and row.status in {'open', 'done'}:
        row.archived_from = row.status
    row.status = target
    row.completed_at = (row.completed_at or now) if target == 'done' else None
    if target == 'done':
        row.completion_source = row.completion_source or 'manual'
    elif target == 'open':
        row.completion_source = None
    if target != 'open':
        row.reminder_suppressed = True
    elif reminder_changed or (was_closed and not was_automatically_done):
        row.reminder_suppressed = not bool(row.due_at and row.due_at > now)
    row.updated_at = now
    row.revision += 1
    return reminder_changed


def scoped_change(user, body, status=None, edit_scope='this', *, commit=True):
    """Apply recurring-aware edit/delete with edit_scope: 'this' | 'this_and_future' | 'all'."""
    from models import db, SecretaryMemo
    from secretary import SecretaryError, _memo_payload, _utc_now, _parse_due, _tz, MAX_MEMO_LENGTH
    from secretary_tasks import TASK_FIELDS, REPEAT_FIELDS, fields, require_enabled, select_memo

    if edit_scope not in {'this', 'this_and_future', 'all'}:
        raise SecretaryError('INVALID_EDIT_SCOPE', '重复事项修改范围请选择仅本次、本次及之后或全部重复。')
    if status is not None and status not in {'open', 'done', 'deleted', 'archived', 'restore'}:
        raise SecretaryError('INVALID_MEMO', '无效的备忘录状态')
    require_enabled()

    row = select_memo(user, body, status)
    if 'expected_revision' in body and (type(body['expected_revision']) is not int or body['expected_revision'] != row.revision):
        raise SecretaryError('MEMO_CHANGED', '这条记录已更新，请刷新后再修改。', 409)

    target = row.archived_from or 'open' if status == 'restore' else status or row.status
    if status == 'restore' and row.status not in {'archived', 'deleted'}:
        return {'memo': _memo_payload(row), 'scope': edit_scope, 'affected_count': 0, 'message': '这条记录已恢复，无需重复操作。'}
    if row.status in {'deleted', 'archived'} and status not in {'restore', 'deleted', 'archived'}:
        raise SecretaryError('MEMO_ARCHIVED', '请先恢复这条记录再修改。', 409)

    now = _utc_now()
    updates = {}
    if 'text' in body:
        value = body['text']
        if not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_MEMO_LENGTH or any(ord(ch) < 32 and ch not in '\n\t' for ch in value):
            raise SecretaryError('INVALID_MEMO', '备忘内容应为1到1000字。')
        updates['text'] = value.strip()
    if 'due_at' in body:
        updates['due_at'] = _parse_due(body['due_at'], user)
    parsed = fields({key: body[key] for key in TASK_FIELDS if key in body})
    updates.update({key: parsed[key] for key in TASK_FIELDS if key in body})
    updates = {key: value for key, value in updates.items() if getattr(row, key) != value}

    has_repeat_fields = bool(REPEAT_FIELDS.intersection(body))
    is_child = bool(row.repeat_parent_id)
    root = (
        SecretaryMemo.query.filter_by(id=row.repeat_parent_id, user_id=user.id).with_for_update().first()
        if is_child
        else row
    )
    if root is None:
        root = row
        is_child = False

    old_spec = json.loads(root.repeat_json) if root.repeat_json else None
    affected_ids = {row.id}

    # --- SCOPE: THIS ---
    if edit_scope == 'this':
        if target in {'deleted', 'archived'} and not is_child and root.repeat_json:
            _promote_next_child_as_root(root, now)
            root.repeat_json = None
            root.repeat_next_at = None
        reminder_changed = _apply_row_fields(row, updates, target, now)
        if reminder_changed or target != 'open' or 'text' in updates:
            _supersede_deliveries(user.id, affected_ids, 'MEMO_CHANGED')
        db.session.flush()
        if commit:
            db.session.commit()
        msg = {'done': '已完成本次事项。', 'archived': '已归档本次事项。', 'deleted': '已删除本次事项。'}.get(status, '已更新本次事项。')
        return {'memo': _memo_payload(row), 'scope': 'this', 'affected_count': len(affected_ids), 'message': msg}

    # --- SCOPE: THIS_AND_FUTURE ---
    if edit_scope == 'this_and_future':
        pivot_at = row.repeat_occurrence_at or row.due_at or row.deadline_at or now
        if target in {'deleted', 'archived'}:
            if is_child:
                # Truncate old root series before this occurrence
                if old_spec:
                    tz = _tz(old_spec['timezone'])
                    pivot_local_date = pivot_at.replace(tzinfo=timezone.utc).astimezone(tz).date()
                    prev_day = pivot_local_date - timedelta(days=1)
                    anchor_date = datetime.fromisoformat(old_spec['anchor']).date()
                    if prev_day < anchor_date:
                        root.repeat_json = None
                        root.repeat_next_at = None
                    else:
                        old_spec['until'] = prev_day.isoformat()
                        root.repeat_json = json.dumps(old_spec, sort_keys=True)
                        root.repeat_next_at = next_occurrence(old_spec, now)
                    root.updated_at = now
                    root.revision += 1
                # Retire future open children after pivot_at
                future_children = (
                    SecretaryMemo.query.filter(
                        SecretaryMemo.user_id == user.id,
                        SecretaryMemo.repeat_parent_id == root.id,
                        SecretaryMemo.repeat_occurrence_at > pivot_at,
                        SecretaryMemo.status == 'open',
                    )
                    .order_by(SecretaryMemo.id)
                    .with_for_update()
                    .all()
                )
                for child in future_children:
                    child.archived_from = child.status
                    child.status = target
                    child.reminder_suppressed = True
                    child.updated_at = now
                    child.revision += 1
                    child.repeat_json = '{"retired_by_rule":true}' if target == 'archived' else None
                    affected_ids.add(child.id)
                _apply_row_fields(row, updates, target, now)
                _supersede_deliveries(user.id, affected_ids, 'REPEAT_CHANGED')
            else:
                retire_future(root, now)
                future_children = (
                    SecretaryMemo.query.filter(
                        SecretaryMemo.user_id == user.id,
                        SecretaryMemo.repeat_parent_id == root.id,
                        SecretaryMemo.status == 'open',
                    )
                    .with_for_update()
                    .all()
                )
                for child in future_children:
                    child.archived_from = child.status
                    child.status = target
                    child.reminder_suppressed = True
                    child.updated_at = now
                    child.revision += 1
                    affected_ids.add(child.id)
                root.repeat_json = None
                root.repeat_next_at = None
                _apply_row_fields(root, updates, target, now)
                _supersede_deliveries(user.id, affected_ids, 'REPEAT_CHANGED')
            db.session.flush()
            if commit:
                db.session.commit()
            return {'memo': _memo_payload(row), 'scope': 'this_and_future', 'affected_count': len(affected_ids), 'message': '已取消本次及之后的重复事项。'}

        # Update this_and_future
        if is_child:
            original_rule = old_spec.get('rule') if old_spec else 'none'
            original_until = old_spec.get('until') if old_spec else None
            # 1. Truncate old root before pivot_at
            if old_spec:
                tz = _tz(old_spec['timezone'])
                pivot_local_date = pivot_at.replace(tzinfo=timezone.utc).astimezone(tz).date()
                prev_day = pivot_local_date - timedelta(days=1)
                anchor_date = datetime.fromisoformat(old_spec['anchor']).date()
                if prev_day < anchor_date:
                    root.repeat_json = None
                    root.repeat_next_at = None
                else:
                    old_spec['until'] = prev_day.isoformat()
                    root.repeat_json = json.dumps(old_spec, sort_keys=True)
                    root.repeat_next_at = next_occurrence(old_spec, now)
                root.updated_at = now
                root.revision += 1
            # 2. Retire future open children of old root after pivot_at
            future_children = (
                SecretaryMemo.query.filter(
                    SecretaryMemo.user_id == user.id,
                    SecretaryMemo.repeat_parent_id == root.id,
                    SecretaryMemo.repeat_occurrence_at > pivot_at,
                    SecretaryMemo.status == 'open',
                )
                .order_by(SecretaryMemo.id)
                .with_for_update()
                .all()
            )
            retired_ids = []
            for child in future_children:
                child.archived_from = child.status
                child.status = 'archived'
                child.reminder_suppressed = True
                child.updated_at = now
                child.revision += 1
                child.repeat_json = '{"retired_by_rule":true}'
                retired_ids.append(child.id)
                affected_ids.add(child.id)
            _supersede_deliveries(user.id, retired_ids, 'REPEAT_CHANGED')
            # 3. Promote row into a new series root
            row.repeat_parent_id = None
            row.repeat_occurrence_at = None
            _apply_row_fields(row, updates, target, now)
            new_rule = body.get('repeat', original_rule)
            new_until = body['repeat_until'] if 'repeat_until' in body else original_until
            if new_rule and new_rule != 'none':
                anchor = row.due_at or row.deadline_at or pivot_at
                cfg_now = min(now, anchor - timedelta(seconds=1))
                spec = configuration(
                    user,
                    {'repeat': new_rule, 'repeat_until': new_until},
                    row.due_at,
                    row.deadline_at,
                    now=cfg_now,
                )
                if spec:
                    spec['text'] = row.text
                    spec['priority'] = row.priority
                    row.repeat_json = json.dumps(spec, sort_keys=True)
                    row.repeat_next_at = next_occurrence(spec, anchor)
                    db.session.flush()
                    materialize(row, now)
            else:
                row.repeat_json = None
                row.repeat_next_at = None
            _supersede_deliveries(user.id, [row.id], 'MEMO_CHANGED')
        else:
            # Root this_and_future update
            _apply_row_fields(root, updates, target, now)
            new_body = dict(body)
            if not has_repeat_fields and old_spec:
                new_body['repeat'] = old_spec['rule']
                new_body['repeat_until'] = old_spec.get('until')
            if new_body.get('repeat') not in (None, 'none'):
                configure(
                    root,
                    user,
                    new_body,
                    root.due_at,
                    root.deadline_at,
                    template_text=root.text,
                    template_priority=root.priority,
                    reuse_anchor=not {'due_at', 'deadline_at'}.intersection(updates),
                )
            else:
                root.repeat_json = None
                root.repeat_next_at = None
            retire_future(root, now)
            _supersede_deliveries(user.id, [root.id], 'REPEAT_CHANGED')
            db.session.flush()
            if root.repeat_json:
                materialize(root, now)
        db.session.flush()
        if commit:
            db.session.commit()
        return {'memo': _memo_payload(row), 'scope': 'this_and_future', 'affected_count': len(affected_ids), 'message': '已更新本次及之后的重复事项。'}

    # --- SCOPE: ALL ---
    if target in {'deleted', 'archived'}:
        all_children = (
            SecretaryMemo.query.filter(
                SecretaryMemo.user_id == user.id,
                SecretaryMemo.repeat_parent_id == root.id,
                SecretaryMemo.status == 'open',
            )
            .with_for_update()
            .all()
        )
        for child in all_children:
            _apply_row_fields(child, {}, target, now)
            affected_ids.add(child.id)
        if root.status == 'open' or root.id == row.id:
            _apply_row_fields(root, updates if root.id == row.id else {}, target, now)
            affected_ids.add(root.id)
        if row.id != root.id and row.status != target:
            _apply_row_fields(row, {}, target, now)
            affected_ids.add(row.id)
        root.repeat_next_at = None
        if target == 'deleted':
            root.repeat_json = None
        _supersede_deliveries(user.id, affected_ids, 'REPEAT_CHANGED')
        db.session.flush()
        if commit:
            db.session.commit()
        return {'memo': _memo_payload(row), 'scope': 'all', 'affected_count': len(affected_ids), 'message': '已删除全部重复事项。' if target == 'deleted' else '已归档全部重复事项。'}

    # Update all occurrences in the series
    due_delta = (updates['due_at'] - row.due_at) if ('due_at' in updates and updates['due_at'] and row.due_at) else None
    deadline_delta = (updates['deadline_at'] - row.deadline_at) if ('deadline_at' in updates and updates['deadline_at'] and row.deadline_at) else None

    root_updates = {}
    if 'text' in updates:
        root_updates['text'] = updates['text']
    if 'priority' in updates:
        root_updates['priority'] = updates['priority']
    if row.id == root.id:
        if 'due_at' in updates:
            root_updates['due_at'] = updates['due_at']
        if 'deadline_at' in updates:
            root_updates['deadline_at'] = updates['deadline_at']
    else:
        if due_delta and root.due_at and root.status == 'open':
            root_updates['due_at'] = root.due_at + due_delta
        if deadline_delta and root.deadline_at and root.status == 'open':
            root_updates['deadline_at'] = root.deadline_at + deadline_delta

    if root_updates or (row.id == root.id and target != root.status):
        _apply_row_fields(root, root_updates, target if row.id == root.id else root.status, now)
        affected_ids.add(root.id)

    if has_repeat_fields:
        new_body = dict(body)
        if new_body.get('repeat') in (None, 'none'):
            root.repeat_json = None
            root.repeat_next_at = None
            retire_future(root, now)
            if row.id != root.id:
                _apply_row_fields(row, updates, target, now)
        else:
            configure(
                root,
                user,
                new_body,
                root.due_at,
                root.deadline_at,
                template_text=updates.get('text', root.text),
                template_priority=updates.get('priority', root.priority),
                reuse_anchor=not {'due_at', 'deadline_at'}.intersection(root_updates),
            )
            retire_future(root, now)
            if row.id != root.id and row.status == 'open':
                _apply_row_fields(row, updates, target, now)
            db.session.flush()
            materialize(root, now)
    else:
        if old_spec:
            if 'text' in updates:
                old_spec['text'] = updates['text']
            if 'priority' in updates:
                old_spec['priority'] = updates['priority']
            if due_delta:
                tz = _tz(old_spec['timezone'])
                old_anchor_utc = local_utc(datetime.fromisoformat(old_spec['anchor']), tz)
                if old_anchor_utc:
                    new_anchor_local = (old_anchor_utc + due_delta).replace(tzinfo=timezone.utc).astimezone(tz).replace(tzinfo=None)
                    old_spec['anchor'] = new_anchor_local.isoformat()
            root.repeat_json = json.dumps(old_spec, sort_keys=True)
            if due_delta:
                root.repeat_next_at = next_occurrence(old_spec, now)
        open_children = (
            SecretaryMemo.query.filter(
                SecretaryMemo.user_id == user.id,
                SecretaryMemo.repeat_parent_id == root.id,
                SecretaryMemo.status == 'open',
            )
            .with_for_update()
            .all()
        )
        for child in open_children:
            child_updates = {}
            if 'text' in updates:
                child_updates['text'] = updates['text']
            if 'priority' in updates:
                child_updates['priority'] = updates['priority']
            if child.id == row.id:
                if 'due_at' in updates:
                    child_updates['due_at'] = updates['due_at']
                if 'deadline_at' in updates:
                    child_updates['deadline_at'] = updates['deadline_at']
            else:
                if due_delta and child.due_at:
                    child_updates['due_at'] = child.due_at + due_delta
                if deadline_delta and child.deadline_at:
                    child_updates['deadline_at'] = child.deadline_at + deadline_delta
            if child_updates or (child.id == row.id and target != child.status):
                _apply_row_fields(child, child_updates, target if child.id == row.id else child.status, now)
                affected_ids.add(child.id)

    _supersede_deliveries(user.id, affected_ids, 'REPEAT_CHANGED')
    db.session.flush()
    if commit:
        db.session.commit()
    return {'memo': _memo_payload(row), 'scope': 'all', 'affected_count': len(affected_ids), 'message': '已更新全部重复事项。'}
