"""QQ OpenClaw meeting assistant integration.

The QQ plugin remains the chat and speech transport.  This module is the
server-side authority: it authenticates the sender supplied by OpenClaw's
trusted tool context, resolves that sender to an approved site user, and only
then performs meeting operations.  The model never supplies a user id that is
used for authorization.

Durable receipts prevent a model retry or duplicate QQ event executing twice.
The optional server policy accepts clear, sender-authored booking requests
directly; previews, changes and cancellations retain the confirmation envelope.
The model never supplies approval, identity or the automatic-execution policy.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from functools import wraps
from types import SimpleNamespace

from flask import abort, current_app, has_request_context, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import exists, or_
from sqlalchemy.exc import IntegrityError, OperationalError, TimeoutError as DatabaseTimeoutError
from sqlalchemy.orm import joinedload

from models import (
    MeetingBooking,
    MeetingChange,
    MeetingContact,
    MeetingContactLink,
    MeetingNotification,
    MeetingRecipient,
    QQActionRequest,
    SecretaryRequest,
    QQAssistantSession,
    QQUserBinding,
    User,
    db,
)
from secretary import (
    SecretaryError,
    get_or_create_preference,
    memo_change,
    memo_create,
    memo_list,
    preferences,
    update_preferences,
)


ALLOWED_OPERATIONS = {"create", "update", "cancel"}
ACTION_TTL_SECONDS = 10 * 60
READ_ONLY_ACTIONS = frozenset({
    "query",
    "agenda",
    "memo_list",
    "weather_current",
    "secretary_status",
    "binding_status",
})
_read_rate_lock = threading.Lock()
_read_rate_windows: dict[int, tuple[str, int]] = {}
_session_last_memo_id: dict[tuple[int, str], int | None] = {}
_session_last_memo_ts: dict[tuple[int, str], float] = {}
_session_owners: dict[str, int] = {}
_API_SENTINEL = object()
_api = {}


def _set_session_last_memo(binding_id: int, session_key: str, memo_id: int | None) -> None:
    with _read_rate_lock:
        _session_last_memo_id[(binding_id, session_key)] = memo_id
        _session_last_memo_ts[(binding_id, session_key)] = time.time()


def _summarize_qq_result(action: str, result: dict) -> str:
    if isinstance(result, dict):
        msg = str(result.get("message") or "").strip()
        if msg:
            return msg
        memo = result.get("memo")
        if isinstance(memo, dict):
            return f"已处理备忘 #{memo.get('id', '')}：{memo.get('text', '')}".strip()
        booking = result.get("booking")
        if isinstance(booking, dict):
            return f"已处理会议：{booking.get('title', '')}".strip()
        summary = result.get("summary")
        if action == "prepare" and isinstance(summary, dict):
            title = summary.get("title") or (summary.get("booking") or {}).get("title") or ""
            return f"已生成会议草稿：{title}".strip()
    return f"已执行 {action}"


def _check_read_rate_limit(binding_id: int) -> None:
    minute = datetime.utcnow().strftime("%Y%m%d%H%M")
    with _read_rate_lock:
        prev_min, prev_count = _read_rate_windows.get(binding_id, ("", 0))
        count = prev_count if prev_min == minute else 0
        if count >= 90:
            raise QQAssistantError("RATE_LIMIT", "请求过于频繁，请稍后再试", status=429)
        if len(_read_rate_windows) >= 2048 and binding_id not in _read_rate_windows:
            _read_rate_windows.clear()
        _read_rate_windows[binding_id] = (minute, count + 1)


def _notify_lane(lane: str) -> None:
    try:
        from pg_notify import notify_lane
        notify_lane(lane)
    except ImportError:
        pass
    except Exception:
        pass


class QQAssistantError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def _enabled() -> bool:
    return bool(current_app.config.get("QQ_ASSISTANT_ENABLED"))


def _secret() -> str:
    return (os.environ.get("OPENCLAW_MEETING_SHARED_SECRET") or "").strip()


def _canonical(timestamp: str, account_id: str, sender_id: str, session_key: str, body: dict) -> bytes:
    envelope = {
        "timestamp": timestamp,
        "account_id": account_id,
        "sender_id": sender_id,
        "session_key": session_key,
        "body": body,
    }
    return json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def verify_gateway_signature(body: dict, *, timestamp: str, account_id: str, sender_id: str,
                            session_key: str, signature: str, now=None) -> None:
    secret = _secret()
    if len(secret) < 32:
        raise QQAssistantError("QQ_ASSISTANT_NOT_CONFIGURED", "OpenClaw 共享密钥尚未配置", status=503)
    if not all(isinstance(value, str) and value.strip() for value in (timestamp, account_id, sender_id, session_key, signature)):
        raise QQAssistantError("INVALID_GATEWAY_AUTH", "缺少 OpenClaw 身份签名", status=401)
    try:
        issued = datetime.fromtimestamp(int(timestamp), tz=timezone.utc)
    except (TypeError, ValueError, OverflowError):
        raise QQAssistantError("INVALID_GATEWAY_AUTH", "OpenClaw 签名时间无效", status=401)
    now = now or datetime.now(timezone.utc)
    if abs((now - issued).total_seconds()) > 300:
        raise QQAssistantError("STALE_GATEWAY_AUTH", "OpenClaw 请求已过期", status=401)
    expected = hmac.new(secret.encode("utf-8"), _canonical(timestamp, account_id, sender_id, session_key, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature.strip().lower()):
        raise QQAssistantError("INVALID_GATEWAY_AUTH", "OpenClaw 身份签名无效", status=401)


def _request_identity(body: dict):
    account_id = str(request.headers.get("X-OpenClaw-Account-Id") or "").strip()
    sender_id = str(request.headers.get("X-OpenClaw-Sender-Id") or "").strip()
    session_key = str(request.headers.get("X-OpenClaw-Session-Key") or "").strip()
    timestamp = str(request.headers.get("X-OpenClaw-Timestamp") or "").strip()
    signature = str(request.headers.get("X-OpenClaw-Signature") or "").strip()
    verify_gateway_signature(body, timestamp=timestamp, account_id=account_id, sender_id=sender_id,
                             session_key=session_key, signature=signature)
    if len(account_id) > 80 or len(sender_id) > 255 or len(session_key) > 255:
        raise QQAssistantError("INVALID_GATEWAY_AUTH", "OpenClaw 身份字段过长", status=401)
    return account_id, sender_id, session_key


def _scope_admin_id(actor: User):
    from meeting_scope import active_team
    team = active_team(actor)
    if team:
        return team.primary_admin_id
    if actor.is_system_admin:
        return None
    if actor.is_admin:
        owners = actor.managed_owner_ids()
        if len(owners) != 1:
            raise QQAssistantError('INVALID_SCOPE', '当前账号无法确定通讯录所属团队', status=403)
        return next(iter(owners))
    return actor.parent_admin_id or actor.id


def _team_user_query(actor):
    from meeting_scope import active_team, team_users
    team = active_team(actor)
    if team:
        return team_users(team).filter(User.is_active_flag.is_(True))
    query = User.query.filter(User.is_active_flag.is_(True))
    if actor.is_admin:
        return actor.managed_user_query().filter(User.is_active_flag.is_(True))
    scope = _scope_admin_id(actor)
    if scope is None:
        return query
    return query.filter(or_(User.id == scope, User.parent_admin_id == scope))


def _can_manage_booking(actor: User, booking: MeetingBooking) -> bool:
    from meeting_scope import matches_booking
    if not actor or not matches_booking(actor, booking):
        return False
    if actor.is_system_admin or booking.user_id == actor.id:
        return True
    from meeting_scope import active_team, can_manage_team
    return can_manage_team(actor, active_team(actor))


def _binding(account_id: str, sender_id: str, *, require_meeting=True, read_only=False, session_key: str | None = None) -> QQUserBinding:
    if read_only:
        query = db.session.query(QQUserBinding)
        mismatch_expr = (
            exists().where(
                QQAssistantSession.session_key == session_key,
                QQAssistantSession.binding_id != QQUserBinding.id,
            )
            if session_key
            else None
        )
        if mismatch_expr is not None:
            row_pair = (
                db.session.query(QQUserBinding, mismatch_expr)
                .options(
                    joinedload(QQUserBinding.user).joinedload(User.team),
                    joinedload(QQUserBinding.user).joinedload(User.meeting_access),
                )
                .filter(
                    QQUserBinding.account_id == account_id,
                    QQUserBinding.qq_openid == sender_id,
                    QQUserBinding.status == "active",
                )
                .first()
            )
            row = row_pair[0] if row_pair else None
            if row_pair and row_pair[1]:
                raise QQAssistantError("SESSION_IDENTITY_MISMATCH", "会话身份不匹配", status=403)
            if row and session_key:
                with _read_rate_lock:
                    owner = _session_owners.get(session_key)
                    if owner is not None and owner != row.id:
                        raise QQAssistantError("SESSION_IDENTITY_MISMATCH", "会话身份不匹配", status=403)
                    if len(_session_owners) >= 4096 and session_key not in _session_owners:
                        _session_owners.clear()
                    _session_owners[session_key] = row.id
        else:
            row = (
                query.options(
                    joinedload(QQUserBinding.user).joinedload(User.team),
                    joinedload(QQUserBinding.user).joinedload(User.meeting_access),
                )
                .filter_by(account_id=account_id, qq_openid=sender_id, status="active")
                .first()
            )
    else:
        row = QQUserBinding.query.filter_by(account_id=account_id, qq_openid=sender_id, status="active").with_for_update().first()
    if not row or not row.user or not row.user.is_active:
        raise QQAssistantError("QQ_BINDING_REQUIRED", "此 QQ 尚未获得管理员授权，请先绑定网站用户", status=403,
                               details={"account_id": account_id, "qq_openid": sender_id})
    if require_meeting and not _api['meeting_access_allowed'](row.user):
        raise QQAssistantError("MEETING_ACCESS_REVOKED", "网站会议预约权限已关闭", status=403)
    if not read_only:
        row.last_seen_at = datetime.utcnow()
        row.updated_at = datetime.utcnow()
    return row


def _session(binding: QQUserBinding, session_key: str, message_id: str | None = None):
    row = QQAssistantSession.query.filter_by(session_key=session_key).first()
    if row and row.binding_id != binding.id:
        raise QQAssistantError("SESSION_IDENTITY_MISMATCH", "会话身份不匹配", status=403)
    with _read_rate_lock:
        if len(_session_owners) >= 4096 and session_key not in _session_owners:
            _session_owners.clear()
        _session_owners[session_key] = binding.id
    if not row:
        row = QQAssistantSession(binding_id=binding.id, session_key=session_key, state_json="{}")
        db.session.add(row)
    row.last_seen_at = datetime.utcnow()
    if message_id:
        row.last_message_id = message_id[:255]
    return row


def _parse_time(value):
    if not isinstance(value, str):
        raise QQAssistantError("INVALID_TIME", "会议时间必须为带时区的 ISO 时间")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise QQAssistantError("INVALID_TIME", "会议时间格式无效")
    if parsed.tzinfo is None:
        raise QQAssistantError("INVALID_TIME", "会议时间必须包含时区")
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def _normalise_time_payload(payload: dict, *, booking=None):
    title = str(payload.get("title", booking.title if booking else "") or "").strip()
    if not title or len(title) > 200 or any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in title):
        raise QQAssistantError("INVALID_TITLE", "会议主题不能为空且不能超过 200 字")
    start_value = payload.get("start_time")
    if start_value is None and booking is not None:
        start = booking.start_time
    else:
        start = _parse_time(start_value)
    try:
        raw_duration = payload.get("duration_minutes", int((booking.end_time-booking.start_time).total_seconds()/60) if booking else 60)
        if isinstance(raw_duration, bool) or (not isinstance(raw_duration, int) and not (isinstance(raw_duration,str) and raw_duration.isdigit())): raise ValueError()
        duration = int(raw_duration)
    except (TypeError, ValueError):
        raise QQAssistantError("INVALID_DURATION", "会议时长无效")
    if duration not in {30, 60, 90, 120, 180, 240}:
        raise QQAssistantError("INVALID_DURATION", "会议时长仅支持 30/60/90/120/180/240 分钟")
    end = start + timedelta(minutes=duration)
    now = datetime.utcnow()
    if start <= now:
        raise QQAssistantError("PAST_TIME", "会议必须安排在未来")
    settings = current_app.config.get("MEETING_MAX_FUTURE_DAYS")
    if settings is None:
        from models import MeetingSettings
        settings = (db.session.get(MeetingSettings, 1).max_future_days if db.session.get(MeetingSettings, 1) else 180)
    if start > now + timedelta(days=int(settings)):
        raise QQAssistantError("TIME_OUT_OF_RANGE", "会议时间超出允许的预约范围")
    return {"title": title, "start_time": start.isoformat(), "end_time": end.isoformat(), "duration_minutes": duration}


def _resolve_contacts(actor: User, payload: dict, *, corrections=None):
    scope = _scope_admin_id(actor)
    query = MeetingContact.query.filter(MeetingContact.is_active.is_(True))
    if scope is not None:
        query = query.filter_by(scope_admin_id=scope)
    ids = payload.get("contact_ids") or []
    names = payload.get("participant_names") or []
    if not isinstance(ids, list) or not isinstance(names, list):
        raise QQAssistantError("INVALID_CONTACTS", "参会人参数必须为数组")
    if len(ids) + len(names) > 100:
        raise QQAssistantError("INVALID_CONTACTS", "参会人不能超过 100 人")
    selected = []
    for raw_id in ids:
        try:
            contact = query.filter_by(id=int(raw_id)).first()
        except (TypeError, ValueError):
            contact = None
        if not contact:
            raise QQAssistantError("CONTACT_NOT_FOUND", f"找不到通讯录联系人 {raw_id}")
        selected.append(contact)
    for raw_name in names:
        name = str(raw_name or "").strip()
        if not name:
            continue
        matches = query.filter(MeetingContact.name == name).order_by(MeetingContact.id).all()
        if not matches:
            if os.environ.get('QQ_CONTACT_PHONETIC_ENABLED','true').lower() == 'true':
                from contact_names import syllables, same_pronunciation
                from sqlalchemy import func
                if syllables(name):
                    visible = query.filter(func.length(MeetingContact.name) == len(name), or_(
                        MeetingContact.user_id.is_(None),
                        MeetingContact.user_id.in_(_team_user_query(actor).with_entities(User.id))))
                    possible = visible.order_by(MeetingContact.id).limit(1001).all()
                    if len(possible) <= 1000:
                        suggested = [c for c in possible if same_pronunciation(name,c.name)][:10]
                        if len(suggested) == 1:
                            matches = suggested
                            if corrections is not None:
                                corrections.append({'heard':name,'name':matches[0].name,'contact_id':matches[0].id})
                        elif suggested:
                            raise QQAssistantError('CONTACT_NAME_SUGGESTIONS',
                                f'“{name}”可能是语音同音字，请先确认联系人。', details={
                                    'name':name,'requires_contact_choice':True,
                                    'candidates':[_contact_candidate(c) for c in suggested]})
            if not matches:
                raise QQAssistantError("CONTACT_NOT_FOUND", f"通讯录中没有“{name}”，请让管理员先添加", details={"name": name})
        if len(matches) > 1:
            raise QQAssistantError("CONTACT_AMBIGUOUS", f"“{name}”对应多个联系人，请确认", details={
                "name": name,
                "candidates": [{"id": c.id, "name": c.name, "email": c.email, "qq_openid": bool(c.qq_openid)} for c in matches],
            })
        selected.append(matches[0])
    unique = {contact.id: contact for contact in selected}
    for contact in unique.values():
        if contact.user_id and not _team_user_query(actor).filter(User.id == contact.user_id).first():
            raise QQAssistantError("CONTACT_FORBIDDEN", "通讯录联系人不属于当前团队")
    return list(unique.values())


def _contact_candidate(contact):
    return {'id':contact.id,'name':contact.name,'email':contact.email,'qq_openid':bool(contact.qq_openid)}


def _resolve_for_event(binding, session, body, event):
    """Persist the ambiguity in this QQ session, so a model retry cannot choose."""
    corrections=[]
    try:
        contacts = _resolve_contacts(binding.user, body, corrections=corrections)
    except QQAssistantError as exc:
        if exc.code in {'CONTACT_AMBIGUOUS','CONTACT_NAME_SUGGESTIONS'}:
            state=json.loads(session.state_json or '{}')
            state['contact_choice']={'message_id':event['message_id'],
                'expires_at':datetime.now(timezone.utc).timestamp()+600,
                'candidates':exc.details['candidates'][:10]}
            if body.get('action')=='prepare' and body.get('operation')=='create' and _auto_create_requested(event):
                try:state['contact_choice']['booking_payload']=_normalise_time_payload(body)
                except QQAssistantError:pass
            session.state_json=json.dumps(state,ensure_ascii=False)
            # Resolution runs before any booking/confirmation mutation. Retain
            # only the sender-scoped challenge and rate state across the error.
            db.session.commit()
        raise
    state=json.loads(session.state_json or '{}');pending=state.get('contact_choice')
    cached=state.get('name_corrections',{})
    if corrections:
        state['name_corrections']={'message_id':event['message_id'],'values':corrections}
    elif cached.get('message_id')==event['message_id']:
        ids={c.id for c in contacts}
        corrections=[c for c in cached.get('values',[]) if c.get('contact_id') in ids]
    if pending:
        if pending['expires_at'] <= datetime.now(timezone.utc).timestamp():
            state.pop('contact_choice',None)
        else:
            candidates=pending['candidates'];ids={c['id'] for c in candidates}
            selected={c.id for c in contacts} & ids
            if selected:
                from contact_names import chosen_candidate
                choice=chosen_candidate(event['text'],candidates)
                if event['message_id']==pending['message_id'] or selected!={choice}:
                    raise QQAssistantError('CONTACT_CHOICE_REQUIRED',
                        '请先确认参会人，可回复正确姓名、邮箱或候选序号；只有一个候选时也可回复“是的”。',
                        details={'requires_contact_choice':True,'candidates':candidates})
                if pending.get('booking_payload'):
                    state['contact_booking_context']={'message_id':event['message_id'],
                        'payload':pending['booking_payload'],'expires_at':pending['expires_at']}
                state.pop('contact_choice',None)
    session.state_json=json.dumps(state,ensure_ascii=False)
    return contacts, corrections


def _summary(payload: dict, contacts):
    return {
        "title": payload.get("title"),
        "start_time_utc": payload.get("start_time"),
        "end_time_utc": payload.get("end_time"),
        "duration_minutes": payload.get("duration_minutes"),
        "reminder_minutes": 10,
        "participants": [{"id": c.id, "name": c.name, "email": c.email, "qq_bound": bool(c.qq_openid)} for c in contacts],
        'name_corrections':payload.get('name_corrections',[]),
    }


def _contact_fingerprint(contacts):
    values = [[c.id, c.name, c.email, c.qq_openid, c.account_id, c.user_id, c.scope_admin_id, c.updated_at.isoformat(), c.is_active]
              for c in sorted(contacts, key=lambda c:c.id)]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def _new_confirmation(binding, session_key, operation, payload, *, booking=None, event):
    source = json.dumps([binding.id, session_key, operation, event['message_id'], payload], ensure_ascii=False, sort_keys=True)
    raw = hmac.new(_secret().encode(), source.encode(), hashlib.sha256).hexdigest()[:10].upper()
    previous = QQActionRequest.query.filter_by(token_hash=hashlib.sha256(raw.encode()).hexdigest()).first()
    if previous:
        return raw, previous
    # A newly proposed action replaces an earlier unconfirmed proposal in the
    # same private session. A code never silently changes its stored payload.
    QQActionRequest.query.filter_by(binding_id=binding.id, session_key=session_key, status='pending').update({'status': 'superseded'}, synchronize_session=False)
    row = QQActionRequest(token_hash=hashlib.sha256(raw.encode()).hexdigest(), binding_id=binding.id,
                          user_id=binding.user_id, session_key=session_key, operation=operation,
                          payload_json=json.dumps(payload, ensure_ascii=False, sort_keys=True), booking_id=booking.id if booking else None,
                          expected_revision=booking.revision if booking else None, prepare_message_id=event['message_id'],
                          expires_at=datetime.utcnow() + timedelta(seconds=ACTION_TTL_SECONDS))
    db.session.add(row)
    db.session.flush()
    return raw, row


def _load_confirmation(binding, session_key, raw_token):
    if not isinstance(raw_token, str) or len(raw_token) > 200:
        raise QQAssistantError("INVALID_CONFIRMATION", "确认令牌无效")
    token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
    row = QQActionRequest.query.filter_by(token_hash=token_hash).with_for_update().first()
    if not row or row.binding_id != binding.id or row.session_key != session_key:
        raise QQAssistantError("INVALID_CONFIRMATION", "确认令牌无效或不属于当前 QQ 会话", status=403)
    if row.status == "executed":
        return row
    if row.status != "pending" or row.expires_at <= datetime.utcnow():
        row.status = "expired" if row.status == "pending" else row.status
        db.session.commit()
        raise QQAssistantError("CONFIRMATION_EXPIRED", "确认信息已过期，请重新发起操作")
    return row


def _conflict(start, end, exclude_id=None, credential_id=None):
    return _api['meeting_conflict'](start, end, exclude_id=exclude_id, credential_id=credential_id)


def _create_booking(actor: User, payload: dict, contacts):
    start = datetime.fromisoformat(payload["start_time"])
    end = datetime.fromisoformat(payload["end_time"])
    cred_id = _api["_active_meeting_credential_id"](actor)
    conflict = _conflict(start, end, credential_id=cred_id)
    if conflict:
        raise QQAssistantError("MEETING_CONFLICT", "该时间段已有预约", status=409,
                               details={"start_time": conflict.start_time.isoformat()+'Z', "end_time": conflict.end_time.isoformat()+'Z'})
    risk = _api['_meeting_risk_guard'](actor.id)
    if risk:
        try:
            body = risk[0].get_json() if isinstance(risk, tuple) else risk.get_json()
            status = risk[1] if isinstance(risk, tuple) else 429
        except Exception:
            body, status = {"error": "预约保护策略暂时拒绝请求"}, 429
        raise QQAssistantError("RISK_GUARD", body.get("error", "预约保护策略暂时拒绝请求"), status=status, details=body)
    booking = MeetingBooking(user_id=actor.id, request_id="qq-" + secrets.token_hex(24)[:60],
                             title=payload["title"], start_time=start, end_time=end, status="pending",
                             reminder_minutes=10, credential_id=cred_id)
    db.session.add(booking)
    db.session.flush()
    for uid in {c.user_id for c in contacts if c.user_id and c.user_id != actor.id}:
        db.session.add(MeetingRecipient(booking_id=booking.id, user_id=uid))
    for contact in contacts:
        db.session.add(MeetingContactLink(booking_id=booking.id, contact_id=contact.id))
    db.session.flush()
    return booking


def _update_booking(actor: User, booking: MeetingBooking, payload: dict, contacts):
    if not _can_manage_booking(actor, booking):
        raise QQAssistantError("FORBIDDEN", "无权修改该会议", status=403)
    if booking.status not in {"pending", "confirmed"} or booking.cancel_requested:
        raise QQAssistantError("BOOKING_NOT_EDITABLE", "该会议当前状态不能修改", status=409)
    start = datetime.fromisoformat(payload["start_time"]); end = datetime.fromisoformat(payload["end_time"])
    if booking.start_time <= datetime.utcnow():
        raise QQAssistantError("BOOKING_NOT_EDITABLE", "只能修改未来会议", status=409)
    if _conflict(start, end, exclude_id=booking.id, credential_id=booking.credential_id):
        raise QQAssistantError("MEETING_CONFLICT", "修改后的时间与其他会议冲突", status=409)
    now = datetime.utcnow()
    if booking.status == "confirmed":
        if not booking.provider_meeting_id:
            raise QQAssistantError("REMOTE_ID_MISSING", "远端会议标识缺失，请管理员先核实", status=409)
        booking.previous_start_time, booking.previous_end_time = booking.start_time, booking.end_time
        booking.status = "update_pending"
    booking.title, booking.start_time, booking.end_time = payload["title"], start, end
    booking.revision += 1
    booking.reminder_minutes = 10
    booking.updated_at = now
    MeetingChange_payload = {"title": payload["title"], "start_time": start.isoformat(), "duration_minutes": payload["duration_minutes"]}
    db.session.add(MeetingChange(request_id="qq-" + secrets.token_hex(24)[:60], booking_id=booking.id,
                                 user_id=actor.id, payload_json=json.dumps(MeetingChange_payload, sort_keys=True),
                                 revision=booking.revision, status="pending" if booking.status == "update_pending" else "applied"))
    from qq_notifications import supersede
    supersede(booking.id, commit=False)
    MeetingRecipient.query.filter_by(booking_id=booking.id).delete(synchronize_session=False)
    MeetingContactLink.query.filter_by(booking_id=booking.id).delete(synchronize_session=False)
    db.session.flush()
    db.session.expire(booking, ['recipients', 'contact_links'])
    recipient_ids = {c.user_id for c in contacts if c.user_id and c.user_id != booking.user_id}
    recipient_ids.update(payload.get('preserved_recipient_user_ids', []))
    for uid in recipient_ids:
        if not _team_user_query(actor).filter(User.id == uid).first():
            raise QQAssistantError('CONTACT_FORBIDDEN', '原参会人员已离开当前团队，请重新确认参会人', status=409)
        db.session.add(MeetingRecipient(booking_id=booking.id, user_id=uid))
    for contact in contacts:
        db.session.add(MeetingContactLink(booking_id=booking.id, contact_id=contact.id))
    MeetingNotification.query.filter(MeetingNotification.booking_id == booking.id,
                                     MeetingNotification.event.in_(["meeting_reminder", "series_reminder"]),
                                     MeetingNotification.status.in_(["pending", "retry"])).update({"status": "superseded"}, synchronize_session=False)
    db.session.flush()
    return booking


def _cancel_booking(actor: User, booking: MeetingBooking):
    if not _can_manage_booking(actor, booking):
        raise QQAssistantError("FORBIDDEN", "无权取消该会议", status=403)
    if booking.status in {"cancelled", "cancel_pending", "cancelling"}:
        return booking
    if booking.status in {"remote_unknown", "reconciling", "update_pending", "updating", "update_failed"}:
        raise QQAssistantError("BOOKING_NOT_CANCELLABLE", "远端状态待核实，需管理员先检查", status=409)
    if booking.status == 'cancel_failed' and booking.error_code in {'TIMEOUT', 'CLI_ERROR', 'CANCEL_REMOTE_UNKNOWN'}:
        raise QQAssistantError('CANCEL_REMOTE_UNKNOWN', '上次取消结果待核实，不能自动重复取消', status=409)
    booking.cancel_requested = True
    if booking.status in {"pending", "failed"} and not booking.invocation_started_at:
        booking.status = "cancelled"; booking.cancelled_at = datetime.utcnow()
    elif booking.status == "creating" and booking.invocation_started_at is None:
        booking.status = "cancelled"; booking.cancelled_at = datetime.utcnow(); booking.claim_token = None
    elif booking.status == 'creating':
        # Keep the in-flight worker's fenced claim; its completion observes
        # cancel_requested and queues one remote cancellation afterwards.
        pass
    else:
        booking.status = "cancel_pending"
    booking.updated_at = datetime.utcnow()
    MeetingNotification.query.filter(MeetingNotification.booking_id == booking.id,
                                     MeetingNotification.event.in_(["meeting_reminder", "series_reminder"]),
                                     MeetingNotification.status.in_(["pending", "retry"])).update({"status": "superseded"}, synchronize_session=False)
    from qq_notifications import supersede
    supersede(booking.id, commit=False)
    if booking.status == "cancelled":
        from qq_notifications import enqueue as enqueue_qq
        enqueue_qq(booking, "booking_cancelled", commit=False)
    db.session.flush()
    return booking


def _payload(booking):
    participants = [{'contact_id': link.contact_id, 'name': link.contact.name, 'email': link.contact.email}
                    for link in booking.contact_links if link.contact]
    contact_users = {link.contact.user_id for link in booking.contact_links if link.contact}
    participants.extend({'user_id': item.user_id, 'name': item.user.display_name or item.user.username}
                        for item in booking.recipients if item.user and item.user_id not in contact_users)
    return {"id": booking.id, "title": booking.title, "start_time": booking.start_time.isoformat()+'Z',
            "end_time": booking.end_time.isoformat()+'Z', "status": booking.status,
            "meeting_id": booking.provider_meeting_id, "meeting_code": booking.provider_meeting_code,
            "join_url": booking.provider_join_url, "revision": booking.revision, "owner_user_id": booking.user_id,
            'reminder_minutes': booking.reminder_minutes, 'participants': participants}


def _confirmation_result(raw, row, summary):
    return {'requires_confirmation': True, 'confirmation_code': raw,
            'operation': row.operation,
            'expires_at': row.expires_at.isoformat()+'Z', 'summary': summary,
            'confirmation_instruction': '请核对以上内容。回复“确认”执行，回复“放弃”撤回；10 分钟内有效。'}


def _prepare(binding, session_key, operation, body, event, resolved_contacts=None, name_corrections=None):
    actor = binding.user
    if operation == "create":
        payload = _normalise_time_payload(body)
        payload["credential_id"] = _api["_active_meeting_credential_id"](actor)
        if name_corrections:payload['name_corrections']=name_corrections
        contacts = resolved_contacts if resolved_contacts is not None else _resolve_contacts(actor, body)
        payload["contact_ids"] = [c.id for c in contacts]
        payload['contact_fingerprint'] = _contact_fingerprint(contacts)
        summary = _summary(payload, contacts)
        raw, row = _new_confirmation(binding, session_key, operation, payload, event=event)
        return _confirmation_result(raw, row, summary)
    if operation == "update":
        booking = db.session.get(MeetingBooking, int(body.get("booking_id"))) if str(body.get("booking_id", "")).isdigit() else None
        if not booking or not _can_manage_booking(actor, booking):
            raise QQAssistantError("FORBIDDEN", "无权修改该会议", status=403)
        payload = _normalise_time_payload(body, booking=booking)
        if name_corrections:payload['name_corrections']=name_corrections
        contacts = (resolved_contacts if resolved_contacts is not None else _resolve_contacts(actor, body)) if ("contact_ids" in body or "participant_names" in body) else [link.contact for link in booking.contact_links]
        payload["contact_ids"] = [c.id for c in contacts]
        payload['contact_fingerprint'] = _contact_fingerprint(contacts)
        if 'contact_ids' not in body and 'participant_names' not in body:
            payload['preserved_recipient_user_ids'] = [r.user_id for r in booking.recipients]
        raw, row = _new_confirmation(binding, session_key, operation, payload, booking=booking, event=event)
        return _confirmation_result(raw, row, {**_summary(payload, contacts), 'booking': _payload(booking),
            'preserved_participants': [{'user_id': r.user_id, 'name': r.user.display_name or r.user.username} for r in booking.recipients]
            if 'preserved_recipient_user_ids' in payload else []})
    if operation == "cancel":
        booking = db.session.get(MeetingBooking, int(body.get("booking_id"))) if str(body.get("booking_id", "")).isdigit() else None
        if not booking or not _can_manage_booking(actor, booking):
            raise QQAssistantError("FORBIDDEN", "无权取消该会议", status=403)
        payload = {"booking_id": booking.id}
        raw, row = _new_confirmation(binding, session_key, operation, payload, booking=booking, event=event)
        return _confirmation_result(raw, row, {'booking': _payload(booking), 'action': 'cancel'})
    raise QQAssistantError("INVALID_OPERATION", "不支持的会议操作")


def _auto_create_requested(event):
    if os.environ.get('QQ_AUTO_CREATE_ENABLED','false').lower() != 'true':return False
    text=event.get('text','')
    text=re.sub(r'(?:不要|别|不用|无需|不需要)(?:再)?(?:问我确认|询问确认|二次确认|确认码|确认)', '', text)
    if re.search(r'不要|别|暂不|先不|不想(?:再)?(?:预约|创建|开会)|不(?:需要|用)(?:再)?(?:预约|创建)|不创建|草稿|预览|先确认|确认后|等我|是否|能否|能不能|可以吗|有没有空|有空吗|怎么|如何|提醒我参加|(?:^|\s)(?:提醒|备忘|记一下|转发)|已预约的会议|现有会议',text):return False
    intent=re.search(r'预约|预订|创建|新建|安排.*会|开.*会|发布.*会',text)
    stated_time=re.search(r'今天|明天|后天|周[一二三四五六日天末]|星期|[0-9一二三四五六七八九十]{1,3}(?:点|时|[:：])|[0-9]{1,2}[月/.-][0-9]',text)
    return bool(intent and stated_time)


def _continued_auto_create(session,body,event):
    context=json.loads(session.state_json or '{}').get('contact_booking_context',{})
    return (os.environ.get('QQ_AUTO_CREATE_ENABLED','false').lower()=='true'
        and context.get('message_id')==event['message_id']
        and context.get('expires_at',0)>datetime.now(timezone.utc).timestamp()
        and context.get('payload')==_normalise_time_payload(body))


def _auto_create(binding, session_key, body, event, contacts, corrections):
    # The existing account schedule lock serializes lookup + creation. The
    # trusted message id fences model retries even if it extracts new parameters.
    previous=QQActionRequest.query.filter_by(binding_id=binding.id,prepare_message_id=event['message_id'],
        operation='create').order_by(QQActionRequest.id).with_for_update().first()
    if previous:
        if previous.status=='executed':
            if not _can_manage_booking(binding.user, previous.booking):raise QQAssistantError('BOOKING_UNAVAILABLE','这条预约已处理，记录当前不可用，请查询会议列表。',status=409)
            return {'auto_executed':True,'idempotent':True,'operation':'create',
                'booking':_payload(previous.booking),
                'name_corrections':json.loads(previous.payload_json).get('name_corrections',[]),
                'message':'这条预约已提交，请以当前会议状态为准。'}
        raise QQAssistantError('REQUEST_ALREADY_PREPARED','该消息已有会议草稿，请沿用已有草稿。',status=409)
    payload=_normalise_time_payload(body)
    payload['contact_ids']=[c.id for c in contacts];payload['contact_fingerprint']=_contact_fingerprint(contacts)
    payload['execution_mode']='automatic_create';payload['name_corrections']=corrections
    _,receipt=_new_confirmation(binding,session_key,'create',payload,event=event)
    booking=_create_booking(binding.user,payload,contacts)
    # No synthetic presentation or confirmation timestamp: execution authority
    # is the enabled server policy plus the actual sender's booking request.
    receipt.status='executed';receipt.booking_id=booking.id;db.session.flush()
    return {'auto_executed':True,'operation':'create','booking':_payload(booking),
        'name_corrections':corrections,'message':'预约已提交，完成后会返回会议号和链接；需要调整可直接告诉我。'}


def _confirmation_intent(message):
    # Only sender-authored whole messages confer authority. The model can
    # interpret arbitrary meeting requests, but cannot approve its own draft.
    value = str(message or '').strip().rstrip('。！!').strip()
    value = re.sub(r'^好的[，,]\s*', '', value)
    choices = {
        '确认': (True, None), '确定': (True, None), '确认执行': (True, None),
        '确认无误': (True, None), '按这个安排': (True, None),
        '确认预约': (True, 'create'), '确认创建': (True, 'create'),
        '预约吧': (True, 'create'), '就这样预约': (True, 'create'),
        '就这样安排吧': (True, 'create'),
        '直接发布这个会议': (True, 'create'), '直接预约': (True, 'create'),
        '发布吧': (True, 'create'), '就按这个创建': (True, 'create'),
        '确认修改': (True, 'update'), '就这样修改': (True, 'update'),
        '确认取消': (True, 'cancel'), '确认取消会议': (True, 'cancel'),
        '放弃': (False, None), '放弃操作': (False, None),
        '撤回草稿': (False, None), '不用了': (False, None), '算了': (False, None),
    }
    return choices.get(value)


def _confirm_current(binding, session_key, session, event):
    intent = _confirmation_intent(event.get('text'))
    if intent is None or event.get('source') != 'before_dispatch':
        raise QQAssistantError('EXPLICIT_CONFIRMATION_REQUIRED', '请核对摘要后回复“确认”执行，或回复“放弃”撤回。', status=403)
    confirmed, operation = intent
    state = json.loads(session.state_json or '{}')
    receipts = state.get('confirmation_receipts', {})
    key = hashlib.sha256(event['message_id'].encode()).hexdigest()
    text_hash = hashlib.sha256(event['text'].encode()).hexdigest()
    receipt = receipts.get(key)
    if receipt:
        if receipt['text_hash'] != text_hash:
            raise QQAssistantError('CONFIRMATION_MESSAGE_MISMATCH', '该消息已处理，请重新发送。', status=409)
        row = QQActionRequest.query.filter_by(id=receipt['action_id'], binding_id=binding.id,
            session_key=session_key).with_for_update().first()
        if row and row.status in {'executed', 'rejected'}:
            return _completed_confirmation(row)
        raise QQAssistantError('CONFIRMATION_EXPIRED', '原操作已不可用，请重新发起。', status=409)
    row = QQActionRequest.query.filter_by(binding_id=binding.id, session_key=session_key).order_by(
        QQActionRequest.id.desc()).with_for_update().first()
    if not row:
        raise QQAssistantError('NO_PENDING_ACTION', '当前没有待确认的操作。请先告诉我会议安排。', status=409)
    if row.status not in {'pending', 'executed', 'rejected'} or row.expires_at <= datetime.utcnow():
        raise QQAssistantError('CONFIRMATION_EXPIRED', '该摘要已过期或被替换，请重新告诉我会议安排。', status=409)
    if operation and row.operation != operation:
        raise QQAssistantError('CONFIRMATION_OPERATION_MISMATCH', '回复的操作与当前摘要不同，请核对后回复“确认”或“放弃”。', status=409)
    # A delayed/replayed confirmation must never approve a newer proposal.
    # The small durable receipt map survives a restart; even evicted messages
    # fail this chronological gate against the replacement's presentation.
    try:
        received = datetime.fromisoformat(event.get('received_at', '').replace('Z', '+00:00'))
        if received.tzinfo is None: raise ValueError()
        received = received.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, TypeError):
        raise QQAssistantError('TRUSTED_EVENT_REQUIRED', '缺少可信消息时间，请重新回复“确认”。', status=403)
    if row.presented_at and received < row.presented_at:
        raise QQAssistantError('STALE_CONFIRMATION', '这条回复早于当前摘要，请核对最新摘要后重新确认。', status=409)
    result = _execute_confirmation(binding, row, confirmed, event)
    receipts[key] = {'action_id': row.id, 'text_hash': text_hash}
    state['confirmation_receipts'] = dict(list(receipts.items())[-128:])
    session.state_json = json.dumps(state)
    return result


def _completed_confirmation(row):
    if row.status == 'rejected':
        return {'confirmed': False, 'cancelled': True, 'idempotent': True}
    booking = db.session.get(MeetingBooking, row.booking_id) if row.booking_id else None
    if booking and not _can_manage_booking(row.binding.user, booking):
        raise QQAssistantError("FORBIDDEN", "该预约不属于当前会议账号", status=403)
    return {'confirmed': True, 'idempotent': True, 'operation': row.operation,
            'booking': _payload(booking) if booking else None}


def _confirm(binding, session_key, raw_token, confirmed, event):
    if not isinstance(raw_token, str) or not re.fullmatch(r'[A-F0-9]{10}', raw_token):
        raise QQAssistantError('INVALID_CONFIRMATION', '确认码格式无效')
    expected_text = ('确认 ' if confirmed else '取消 ') + raw_token
    if event.get('text', '').strip() != expected_text or event.get('source') != 'before_dispatch':
        raise QQAssistantError('EXPLICIT_CONFIRMATION_REQUIRED', '请核对摘要后另发“确认”，或回复“放弃”撤回。', status=403)
    row = _load_confirmation(binding, session_key, raw_token)
    return _execute_confirmation(binding, row, confirmed, event)


def _execute_confirmation(binding, row, confirmed, event):
    if row.status == 'executed' and json.loads(row.payload_json).get('execution_mode') == 'automatic_create':
        return _completed_confirmation(row)
    if not row.presented_at:
        raise QQAssistantError('SUMMARY_NOT_PRESENTED', '机器人尚未成功展示会议摘要，请重新发起操作', status=409)
    if row.prepare_message_id == event['message_id']:
        raise QQAssistantError('SECOND_MESSAGE_REQUIRED', '必须在查看摘要后另发一条确认消息', status=403)
    if row.status in {'executed', 'rejected'}:
        return _completed_confirmation(row)
    if not confirmed:
        row.status = "rejected"
        return {"confirmed": False, "cancelled": True}
    payload = json.loads(row.payload_json)
    contacts = []
    actor = binding.user
    if row.operation == "create" and payload.get("credential_id") != _api["_active_meeting_credential_id"](actor):
        raise QQAssistantError("STALE_CONFIRMATION", "会议账号已变更，请重新发起预约", status=409)
    if row.booking_id:
        booking = MeetingBooking.query.filter_by(id=row.booking_id).populate_existing().with_for_update().first()
        if not booking or not _can_manage_booking(actor, booking):
            raise QQAssistantError('FORBIDDEN', '无权操作该会议', status=403)
        if booking.revision != row.expected_revision:
            raise QQAssistantError('STALE_CONFIRMATION', '会议已发生变更，请重新查看并确认', status=409)
    if row.operation in {"create", "update"}:
        _normalise_time_payload({**payload, 'start_time': payload['start_time']+'Z'})
        contacts = _resolve_contacts(actor, {"contact_ids": payload.get("contact_ids", [])})
        if _contact_fingerprint(contacts) != payload.get('contact_fingerprint'):
            raise QQAssistantError('CONTACT_CHANGED', '通讯录信息已变更，请重新查看并确认邀请信息', status=409)
    if row.operation == "create":
        booking = _create_booking(actor, payload, contacts)
    elif row.operation == "update":
        booking = _update_booking(actor, db.session.get(MeetingBooking, row.booking_id), payload, contacts)
    else:
        booking = _cancel_booking(actor, db.session.get(MeetingBooking, row.booking_id))
    row.status = "executed"; row.booking_id = booking.id; row.confirmed_at = datetime.utcnow()
    db.session.flush()
    return {"confirmed": True, 'operation': row.operation, "booking": _payload(booking), "message": "已提交，处理完成后会通知你。"}


def _query(binding, body):
    actor = binding.user
    from meeting_scope import active_team, booking_scope, can_manage_team
    query = MeetingBooking.query.filter(MeetingBooking.hidden_at.is_(None))
    if "_cached_credential_and_grant" in _api and "_cached_active_team" in _api:
        team = _api["_cached_active_team"](actor)
        cred, _ = _api["_cached_credential_and_grant"](actor, team)
        if cred:
            query = query.filter(MeetingBooking.credential_id == cred.id)
        elif team or actor.is_independent_user:
            return {"bookings": []}
        elif actor.is_system_admin:
            query = query.filter(MeetingBooking.credential_id.is_(None))
        else:
            query = query.filter(MeetingBooking.credential_id.is_(None), MeetingBooking.user_id == actor.id)
    else:
        team = active_team(actor)
        query = booking_scope(query, actor)
    if body.get("booking_id") is not None:
        try: query = query.filter_by(id=int(body["booking_id"]))
        except (TypeError, ValueError): raise QQAssistantError("INVALID_BOOKING", "会议编号无效")
    elif actor.is_admin and body.get('scope') == 'team':
        query = query.filter(MeetingBooking.user_id.in_(_team_user_query(actor).with_entities(User.id)))
    else:
        query = query.filter_by(user_id=actor.id)
    if body.get('upcoming', body.get('upcoming_only')) is True:
        query = query.filter(MeetingBooking.end_time > datetime.utcnow(), MeetingBooking.status != 'cancelled')
    if body.get('from'):
        query = query.filter(MeetingBooking.start_time >= _parse_time(body['from']))
    if body.get('until'):
        query = query.filter(MeetingBooking.start_time < _parse_time(body['until']))
    can_manage_any = actor.is_system_admin or can_manage_team(actor, team)
    limited_ids_sq = (
        query.with_entities(MeetingBooking.id)
        .order_by(MeetingBooking.start_time.asc())
        .limit(100)
        .subquery()
    )
    rows = (
        MeetingBooking.query
        .join(limited_ids_sq, MeetingBooking.id == limited_ids_sq.c.id)
        .options(
            joinedload(MeetingBooking.contact_links).joinedload(MeetingContactLink.contact),
            joinedload(MeetingBooking.recipients).joinedload(MeetingRecipient.user),
        )
        .order_by(MeetingBooking.start_time.asc())
        .all()
    )
    seen_ids = set()
    unique_rows = []
    for row in rows:
        if row.id not in seen_ids:
            seen_ids.add(row.id)
            unique_rows.append(row)
    rows = [row for row in unique_rows if can_manage_any or row.user_id == actor.id]
    return {"bookings": [_payload(row) for row in rows]}


def _secretary_action(binding, body, session=None):
    """Handle personal-secretary data using the trusted QQ binding identity."""
    from assistant_core import AssistantCoreError, execute_secretary_action
    try:
        return execute_secretary_action(binding.user, body)
    except AssistantCoreError as exc:
        raise QQAssistantError(exc.code, exc.message, status=exc.status, details=exc.details) from None


def handle_tool_request(body: dict, *, account_id: str, sender_id: str, session_key: str, message_id=None):
    started = time.monotonic()
    if not isinstance(body, dict):
        raise QQAssistantError("INVALID_REQUEST", "请求必须是 JSON 对象")
    requested_action = str(body.get("tool", {}).get("action") or "").strip().lower() if isinstance(body.get("tool"), dict) else ""
    secretary_action = requested_action in {"agenda", "secretary_status", "secretary_settings", "weather_current", "memo_create", "memo_list", "memo_done", "memo_delete", "memo_update", "memo_archive", "memo_restore", "memo_reopen", "memo_batch"}
    bind_action = requested_action in {"bind_code", "unbind_self", "member_greeting"}
    if not current_app.config.get('QQ_ASSISTANT_ENABLED') or (not _api['meeting_enabled']() and not secretary_action and not bind_action):
        raise QQAssistantError('QQ_ASSISTANT_DISABLED', 'QQ 助手或腾讯会议功能未启用', status=503)
    if requested_action != "member_greeting" and not current_app.testing and db.engine.dialect.name != 'postgresql':
        raise QQAssistantError('POSTGRESQL_REQUIRED', 'QQ 助手的生产运行需要 PostgreSQL 持久化任务', status=503)
    event = body.get('event')
    body = body.get('tool')
    if not isinstance(event, dict) or not isinstance(body, dict):
        raise QQAssistantError('TRUSTED_EVENT_REQUIRED', '需要网关提供可信消息事件', status=401)
    if event.get('channel') != 'qqbot' or event.get('chat_type') != 'direct':
        raise QQAssistantError('CHAT_NOT_ALLOWED', '当前仅开放隔离的 QQ 私聊；群权限需实测后接入', status=403)
    if event.get('source') != 'before_dispatch':
        raise QQAssistantError('TRUSTED_EVENT_REQUIRED', '仅接收固定网关版本的可信分派事件', status=401)
    if not isinstance(event.get('message_id'), str) or not 1 <= len(event['message_id']) <= 255:
        raise QQAssistantError('TRUSTED_EVENT_REQUIRED', '缺少真实消息编号', status=401)
    if not isinstance(event.get('text'), str) or len(event['text']) > 16000:
        raise QQAssistantError('INVALID_EVENT', '消息文本无效', status=400)
    action = str(body.get("action") or "").strip().lower()
    if action == "member_greeting":
        if event["text"].strip() != "你好":
            raise QQAssistantError("INVALID_GREETING", "仅处理本人私聊发送的「你好」。", status=400)
        from qq_member_invites import activate_greeting
        message = activate_greeting(account_id, sender_id)
        return {"handled": message is not None, "message": message}
    if action == "bind_code":
        from assistant_core import AssistantCoreError, redeem_qq_binding_code
        try:
            return redeem_qq_binding_code(
                account_id=account_id,
                qq_openid=sender_id,
                raw_code=body.get("code"),
                lock_schedule=_api.get("_lock_meeting_schedule"),
            )
        except AssistantCoreError as exc:
            raise QQAssistantError(exc.code, exc.message, status=exc.status, details=exc.details) from None
    if action == "unbind_self":
        if not current_app.config.get("QQ_SELF_BIND_ENABLED", True):
            raise QQAssistantError("QQ_SELF_BIND_DISABLED", "自助解绑功能当前已关闭", status=403)
        binding = _binding(account_id, sender_id, require_meeting=False, read_only=False, session_key=session_key)
        from assistant_core import AssistantCoreError, unbind_qq_channel
        try:
            return unbind_qq_channel(binding.user, account_id=account_id, qq_openid=sender_id)
        except AssistantCoreError as exc:
            raise QQAssistantError(exc.code, exc.message, status=exc.status, details=exc.details) from None
    is_read_only = (action in READ_ONLY_ACTIONS) or (action == "secretary_settings" and len(body) == 1)
    if is_read_only and has_request_context():
        request._qq_read_only = True
    # All web and bot writes share the existing account-wide schedule lock.
    # Retain it through the single atomic confirmation + booking commit.
    if not secretary_action and not is_read_only:
        _api['_lock_meeting_schedule']()
    binding = _binding(account_id, sender_id, require_meeting=not secretary_action, read_only=is_read_only, session_key=session_key)
    if is_read_only:
        _check_read_rate_limit(binding.id)
        session = None
    else:
        session = _session(binding, session_key, event['message_id'])
        minute = datetime.utcnow().strftime('%Y%m%d%H%M')
        state = json.loads(session.state_json or '{}')
        rate = state.get('rate', {})
        count = rate.get('count', 0) if rate.get('minute') == minute else 0
        if count >= 90:
            raise QQAssistantError('RATE_LIMIT', '请求过于频繁，请稍后再试', status=429)
        state['rate'] = {'minute':minute,'count':count+1}
        session.state_json = json.dumps(state)
    if action in {"agenda", "secretary_status", "secretary_settings", "weather_current", "memo_create", "memo_list", "memo_done", "memo_delete", "memo_update", "memo_archive", "memo_restore", "memo_reopen", "memo_batch"}:
        if is_read_only:
            try:
                result = _secretary_action(binding, body, None)
            except SecretaryError as exc:
                raise QQAssistantError(exc.code, exc.message, status=exc.status) from None
            if action == 'agenda':
                _set_session_last_memo(binding.id, session_key, None)
            elif isinstance(result.get('memos'), list):
                _set_session_last_memo(
                    binding.id,
                    session_key,
                    result['memos'][0]['id'] if len(result['memos']) == 1 else None,
                )
        else:
            payload_hash = hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            receipt = SecretaryRequest.query.filter_by(binding_id=binding.id, user_id=binding.user_id, message_id=event['message_id'], action=action).first()
            if receipt:
                if receipt.payload_hash != payload_hash:
                    raise QQAssistantError("EVENT_REPLAY_MISMATCH", "该消息已处理，请重新发送新消息", status=409)
                result = json.loads(receipt.result_json)
            else:
                try:
                    effective = dict(body)
                    if action in {'memo_update','memo_done','memo_delete','memo_archive','memo_restore','memo_reopen'} and not body.get('memo_id') and body.get('memo_query') in {'这条','这件事','刚才那条','上一条'}:
                        with _read_rate_lock:
                            cached_ref = _session_last_memo_id.get((binding.id, session_key), _API_SENTINEL)
                            cached_ts = _session_last_memo_ts.get((binding.id, session_key), 0.0)
                        from assistant_core import get_shared_conversation_state
                        shared_state = get_shared_conversation_state(binding.user_id)
                        shared_memo_id = shared_state.get('last_memo_id')
                        shared_source = shared_state.get('last_memo_source')
                        shared_ts = float(shared_state.get('last_memo_updated_at') or 0.0)
                        if cached_ref is not _API_SENTINEL:
                            if shared_memo_id and shared_source != 'qqbot' and shared_ts > cached_ts:
                                reference = shared_memo_id
                            else:
                                reference = cached_ref
                        else:
                            reference = json.loads(session.state_json or '{}').get('last_memo_id')
                            if not reference and shared_memo_id:
                                reference = shared_memo_id
                            elif shared_memo_id and shared_source != 'qqbot' and shared_ts > cached_ts:
                                reference = shared_memo_id
                        if reference:
                            effective['memo_id'] = reference
                    result = _secretary_action(binding, effective, session)
                    context=json.loads(session.state_json or '{}')
                    shared_memo_update = _API_SENTINEL
                    if action in {'memo_batch','agenda'}:
                        context.pop('last_memo_id',None)
                        _set_session_last_memo(binding.id, session_key, None)
                        shared_memo_update = None
                    if isinstance(result.get('memo'),dict):
                        context['last_memo_id']=result['memo']['id']
                        _set_session_last_memo(binding.id, session_key, result['memo']['id'])
                        shared_memo_update = result['memo']['id']
                    elif isinstance(result.get('memos'),list):
                        context.pop('last_memo_id',None)
                        single_id = result['memos'][0]['id'] if len(result['memos']) == 1 else None
                        if single_id is not None:
                            context['last_memo_id'] = single_id
                        _set_session_last_memo(binding.id, session_key, single_id)
                        shared_memo_update = single_id
                    session.state_json=json.dumps(context,ensure_ascii=False)
                    if shared_memo_update is not _API_SENTINEL:
                        from assistant_core import update_shared_conversation_state
                        update_shared_conversation_state(
                            binding.user_id,
                            {
                                'last_memo_id': shared_memo_update,
                                'last_memo_source': 'qqbot',
                                'last_memo_updated_at': time.time(),
                            },
                            channel_type='qqbot',
                        )
                except SecretaryError as exc:
                    raise QQAssistantError(exc.code, exc.message, status=exc.status) from None
                db.session.add(SecretaryRequest(binding_id=binding.id, user_id=binding.user_id, message_id=event['message_id'], action=action,
                    payload_hash=payload_hash, result_json=json.dumps(result, ensure_ascii=False)))
    elif action == "query": result = _query(binding, body)
    elif action == "prepare":
        operation = str(body.get('operation') or '').lower()
        resolved,corrections = (_resolve_for_event(binding,session,body,event)
            if operation in {'create','update'} and ('contact_ids' in body or 'participant_names' in body) else (None,[]))
        if operation=='create' and (_auto_create_requested(event) or _continued_auto_create(session,body,event)):
            result=_auto_create(binding,session_key,body,event,resolved or [],corrections)
        else:
            result = _prepare(binding, session_key, operation, body, event,
                resolved_contacts=resolved,name_corrections=corrections)
    elif action == "confirm":
        result = (_confirm(binding, session_key, body.get('confirmation_code'), body.get('confirmed') is True, event)
                  if body.get('confirmation_code') else _confirm_current(binding, session_key, session, event))
    elif action == 'mark_presented':
        row = _load_confirmation(binding, session_key, body.get('confirmation_code'))
        if row.prepare_message_id != event['message_id'] or row.status != 'pending':
            raise QQAssistantError('PRESENTATION_MISMATCH', '摘要与原提议消息不匹配', status=409)
        row.presented_at = datetime.utcnow()
        result = {'presented': True}
    elif action == "binding_status": result = {"user_id": binding.user_id, "username": binding.user.username, "account_id": account_id, "qq_openid": sender_id, "status": binding.status}
    elif action == "resolve_contacts":
        contacts,corrections = _resolve_for_event(binding,session,body,event)
        result = {"contacts": [{"id": c.id, "name": c.name, "email": c.email, "qq_bound": bool(c.qq_openid)} for c in contacts],
                  'name_corrections':corrections}
    else: raise QQAssistantError("INVALID_OPERATION", "不支持的助手操作")
    if not is_read_only:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        from assistant_core import record_assistant_usage, record_channel_turn, update_shared_conversation_state
        if (action == 'confirm' or result.get('auto_executed')) and isinstance(result.get('booking'), dict):
            update_shared_conversation_state(
                binding.user_id,
                {'last_booking_id': result['booking'].get('id')},
                channel_type='qqbot',
            )
        if action != 'mark_presented':
            record_channel_turn(
                binding.user_id,
                channel_type='qqbot',
                external_message_id=event.get('message_id'),
                user_text=event.get('text') or '',
                assistant_text=_summarize_qq_result(action, result),
                tool_name=action,
                tool_payload=result,
                latency_ms=elapsed_ms,
            )
            record_assistant_usage(
                binding.user_id,
                'qqbot',
                latency_ms=elapsed_ms,
            )
        db.session.commit()
        if (action == 'confirm' or result.get('auto_executed')) and result.get('booking'):
            # A wakeup is only an optimization. The durable pending booking will
            # still be claimed by the independent worker if this process stops.
            _notify_lane("meeting")
            _api['_kick_inline_meeting_worker'](result['booking']['id'])
        elif action in {"memo_create", "memo_update", "memo_batch", "memo_reopen", "memo_restore", "secretary_settings"}:
            _notify_lane("secretary")
    return result


def _json_error(exc: QQAssistantError):
    payload = {"ok": False, "error": exc.code, "message": exc.message}
    payload.update(exc.details)
    return jsonify(payload), exc.status


def _admin_data():
    data = request.get_json(silent=True) if request.is_json else request.form
    if not hasattr(data, 'get'):
        raise QQAssistantError('INVALID_REQUEST', '请求必须是 JSON 对象')
    return data


def _contact_fields(actor, data, row=None):
    scope = _scope_admin_id(actor)
    if actor.is_system_admin:
        raw = data.get('scope_admin_id', row.scope_admin_id if row else None)
        scope_user = db.session.get(User, int(raw)) if str(raw or '').isdigit() else None
        if not scope_user or not scope_user.is_admin:
            raise QQAssistantError('INVALID_SCOPE', '请选择联系人所属的管理员团队')
        scope = scope_user.id
    fields = {}
    for name, length in [('name', 120), ('email', 255), ('qq_openid', 255), ('tmeet_openid', 255), ('account_id', 80)]:
        value = str(data.get(name, getattr(row, name, '') if row else '') or '').strip()
        if len(value) > length or any(ord(ch) < 32 for ch in value):
            raise QQAssistantError('INVALID_CONTACT', '联系人字段长度或字符无效')
        fields[name] = value or ('default' if name == 'account_id' else None)
    if not fields['name']:
        raise QQAssistantError('INVALID_CONTACT', '请填写联系人姓名')
    if fields['email'] and not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', fields['email']):
        raise QQAssistantError('INVALID_EMAIL', '邮箱格式无效')
    raw_uid = data.get('user_id', row.user_id if row else None)
    uid = int(raw_uid) if str(raw_uid or '').isdigit() else None
    if uid:
        user = db.session.get(User, uid)
        user_owners = user.managed_owner_ids() if (user and user.is_admin) else set()
        in_team = user and (user.id == scope or user.parent_admin_id == scope or scope in user_owners or (user.team and user.team.primary_admin_id == scope))
        if not user or not user.is_active or not in_team:
            raise QQAssistantError('CONTACT_FORBIDDEN', '联系人用户不在指定团队', status=403)
    fields.update(scope_admin_id=scope, user_id=uid)
    return fields


def _sync_binding_contact(actor, target, account_id, openid):
    scope = ((target.primary_owner_id or target.id) if target.is_admin else target.parent_admin_id or target.id) if actor.is_system_admin else _scope_admin_id(actor)
    rows = MeetingContact.query.filter_by(scope_admin_id=scope, user_id=target.id).all()
    if len(rows) > 1:
        raise QQAssistantError('CONTACT_AMBIGUOUS', '该用户有多条联系人记录，请先在通讯录合并后再同步', status=409)
    row = rows[0] if rows else None
    collision = MeetingContact.query.filter_by(scope_admin_id=scope, account_id=account_id, qq_openid=openid).all()
    if any(c.user_id != target.id for c in collision) or (row and row.qq_openid and
            (row.qq_openid != openid or row.account_id != account_id)):
        raise QQAssistantError('CONTACT_IDENTITY_CONFLICT', '联系人已关联其他 QQ 身份，请先核对通讯录；本次绑定未保存', status=409)
    created = row is None
    if created:
        row = MeetingContact(scope_admin_id=scope, user_id=target.id,
                             name=target.display_name or target.username, is_active=True)
        db.session.add(row)
    # Preserve hand-maintained labels, mailboxes and disabled state.
    if not row.email: row.email = target.alert_email or target.bound_email or None
    row.account_id, row.qq_openid, row.updated_at = account_id, openid, datetime.utcnow()
    return 'kept_inactive' if not row.is_active else ('created' if created else 'updated')


def register(app, api):
    global _api
    _api = api
    with _read_rate_lock:
        _read_rate_windows.clear()
        _session_last_memo_id.clear()
        _session_last_memo_ts.clear()
        _session_owners.clear()
    from assistant_core import AssistantCoreError, reset_runtime_caches, sync_channel_binding_from_qq
    reset_runtime_caches()
    # The project's tests recreate the app/model registry in one process.
    # Bind to its active registry rather than retaining an older SQLAlchemy.
    import models as active_models
    for name in ('MeetingBooking','MeetingChange','MeetingContact','MeetingContactLink','MeetingNotification',
                 'MeetingRecipient','QQActionRequest','SecretaryRequest','QQAssistantSession','QQUserBinding','SecretaryMemo',
                 'SecretaryPreference','SecretaryDelivery','User','db'):
        globals()[name] = getattr(active_models, name)
    @app.errorhandler(QQAssistantError)
    def assistant_error(exc):
        db.session.rollback()
        return _json_error(exc)
    @app.post("/api/qqbot/assistant")
    def qqbot_assistant_api():
        if not app.config.get("QQ_ASSISTANT_ENABLED"):
            return jsonify(ok=False, error="QQ_ASSISTANT_DISABLED", message="QQ 助手未启用"), 404
        body = request.get_json(silent=True)
        try:
            if not isinstance(body, dict) or request.content_length and request.content_length > 65536:
                raise QQAssistantError('INVALID_REQUEST', '请求内容无效或过大')
            account_id, sender_id, session_key = _request_identity(body)
            result = handle_tool_request(body, account_id=account_id, sender_id=sender_id, session_key=session_key,
                                         message_id=request.headers.get("X-OpenClaw-Message-Id"))
            return jsonify(ok=True, **result)
        except QQAssistantError as exc:
            db.session.rollback()
            return _json_error(exc)
        except AssistantCoreError as exc:
            db.session.rollback()
            return _json_error(QQAssistantError(exc.code, exc.message, status=exc.status, details=exc.details))
        except (OperationalError, DatabaseTimeoutError):
            db.session.rollback()
            app.logger.warning('qq_assistant_database_busy')
            return jsonify(ok=False, error='DATABASE_BUSY', message='服务暂时繁忙，请稍后查询会议状态再重试。'), 503
        except Exception:
            db.session.rollback()
            app.logger.exception("qq_assistant_request_failed")
            return jsonify(ok=False, error="INTERNAL_ERROR", message="QQ 助手暂时无法完成请求"), 500

    @app.post("/api/qqbot/events")
    def qqbot_event_api():
        """Optional signed gateway event hook used for binding/health evidence."""
        if not app.config.get("QQ_ASSISTANT_ENABLED"):
            return jsonify(ok=False, error="QQ_ASSISTANT_DISABLED"), 404
        body = request.get_json(silent=True)
        try:
            if not isinstance(body, dict) or (request.content_length or 0) > 65536:
                raise QQAssistantError("INVALID_REQUEST", "请求内容无效或过大")
            account_id, sender_id, session_key = _request_identity(body)
            if body.get("event_type") == "FRIEND_ADD":
                from qq_member_invites import claim_friend_invitation
                accepted = claim_friend_invitation(account_id, sender_id, body.get("callback_data"))
                return jsonify(ok=True, accepted=accepted)
            binding = _binding(account_id, sender_id)
            _session(binding, session_key, body.get("message_id"))
            db.session.commit()
            return jsonify(ok=True, accepted=True)
        except QQAssistantError as exc:
            db.session.rollback(); return _json_error(exc)

    @app.get("/admin/qq-assistant/bindings")
    @login_required
    def qq_bindings_api():
        if not current_user.is_system_admin: abort(403)
        query = QQUserBinding.query.join(User, QQUserBinding.user_id == User.id)
        if not current_user.is_system_admin:
            query = query.filter(User.id.in_(current_user.managed_user_query().with_entities(User.id)))
        return jsonify({"bindings": [{"id": b.id, "user_id": b.user_id, "username": b.user.display_name or b.user.username,
            "account_id": b.account_id, "qq_openid": b.qq_openid, "status": b.status, "last_seen_at": b.last_seen_at.isoformat() if b.last_seen_at else None} for b in query.order_by(QQUserBinding.id).all()]})

    @app.get('/admin/qq-assistant/health')
    @login_required
    def qq_worker_health_api():
        if not current_user.is_system_admin: abort(403)
        from worker_health import public_status
        return jsonify(worker=public_status())

    @app.get("/admin/qq-assistant")
    @login_required
    def qq_assistant_admin_page():
        if not current_user.is_system_admin: abort(403)
        users = _team_user_query(current_user).order_by(User.username).all()
        return render_template("qq_assistant.html", users=users, qq_assistant_enabled=app.config.get("QQ_ASSISTANT_ENABLED", False))

    @app.post("/admin/qq-assistant/bindings")
    @login_required
    def qq_bindings_create_api():
        if not current_user.is_system_admin: abort(403)
        data = _admin_data()
        target = db.session.get(User, int(data.get("user_id"))) if str(data.get("user_id", "")).isdigit() else None
        account_id, openid = str(data.get("account_id") or "default").strip(), str(data.get("qq_openid") or "").strip()
        if not target or not target.is_active or (not current_user.is_system_admin and target.id not in {current_user.id, *[u.id for u in current_user.get_managed_users()]}):
            return jsonify(error="用户不在当前管理范围"), 403
        if not openid or len(openid) > 255 or len(account_id) > 80: return jsonify(error="QQ OpenID 或账号无效"), 400
        if any(ord(ch) < 32 for ch in account_id + openid):
            return jsonify(error='QQ 身份包含无效字符'), 400
        if data.get('status', 'active') not in {'active','pending','revoked'}:
            return jsonify(error='绑定状态无效'), 400
        # Serialize this short transaction with contact/meeting writes. No
        # external I/O occurs while the identity and address book are updated.
        _api['_lock_meeting_schedule']()
        row = QQUserBinding.query.filter_by(account_id=account_id, qq_openid=openid).first()
        if row and row.user_id != target.id: return jsonify(error="该 QQ 已绑定其他用户"), 409
        if not row: row = QQUserBinding(account_id=account_id, qq_openid=openid, user_id=target.id); db.session.add(row)
        row.status = data.get('status', 'active')
        row.approved_by_id, row.approved_at, row.updated_at = current_user.id, datetime.utcnow(), datetime.utcnow()
        sync_channel_binding_from_qq(row, bind_source="admin")
        contact_sync = None
        if data.get('sync_contact') is True and row.status == 'active':
            contact_sync = _sync_binding_contact(current_user, target, account_id, openid)
        from models import LogManager
        LogManager.add_log(current_user, action='qq_binding_saved', status='success',
            message=f'网站用户 {target.id} QQ 授权状态 {row.status}；通讯录同步 {contact_sync or "未请求"}', commit=False)
        db.session.commit()
        return jsonify(contact_sync=contact_sync, binding={"id": row.id, "user_id": row.user_id, "account_id": row.account_id, "qq_openid": row.qq_openid, "status": row.status})

    @app.post("/admin/qq-assistant/bindings/<int:binding_id>/revoke")
    @login_required
    def qq_bindings_revoke_api(binding_id):
        if not current_user.is_system_admin: abort(403)
        row = db.session.get(QQUserBinding, binding_id)
        if not row or (not current_user.is_system_admin and not current_user.managed_user_query().filter_by(id=row.user_id).first()): abort(403)
        row.status, row.updated_at = "revoked", datetime.utcnow()
        sync_channel_binding_from_qq(row, bind_source="admin")
        from models import LogManager
        LogManager.add_log(current_user, action='qq_binding_revoked', status='success',
                           message=f'撤销网站用户 {row.user_id} QQ 授权', commit=False)
        db.session.commit()
        return jsonify(ok=True, status=row.status)

    @app.get("/admin/qq-assistant/contacts")
    @login_required
    def qq_contacts_list_api():
        if not current_user.is_system_admin: abort(403)
        scope = _scope_admin_id(current_user)
        query = MeetingContact.query.order_by(MeetingContact.name, MeetingContact.id)
        if scope is not None: query = query.filter_by(scope_admin_id=scope)
        return jsonify({"contacts": [{"id": c.id, "name": c.name, "email": c.email, "qq_openid": c.qq_openid, "tmeet_openid": c.tmeet_openid, "user_id": c.user_id, "is_active": c.is_active, 'scope_admin_id': c.scope_admin_id, 'account_id': c.account_id} for c in query.all()]})

    @app.post("/admin/qq-assistant/contacts")
    @login_required
    def qq_contacts_create_api():
        if not current_user.is_system_admin: abort(403)
        _api['_lock_meeting_schedule']()
        data = _admin_data()
        row = MeetingContact(**_contact_fields(current_user, data))
        row.is_active = str(data.get('is_active', 'true')).lower() in {'true','1','yes','on'}
        db.session.add(row); db.session.commit()
        return jsonify(contact={"id": row.id, "name": row.name, "email": row.email, "qq_openid": row.qq_openid, "user_id": row.user_id})

    @app.post('/admin/qq-assistant/contacts/<int:contact_id>')
    @login_required
    def qq_contacts_update_api(contact_id):
        if not current_user.is_system_admin: abort(403)
        _api['_lock_meeting_schedule']()
        row = db.session.get(MeetingContact, contact_id)
        if not row or (not current_user.is_system_admin and row.scope_admin_id != _scope_admin_id(current_user)): abort(403)
        data = _admin_data()
        for name, value in _contact_fields(current_user, data, row).items(): setattr(row, name, value)
        if 'is_active' in data:
            row.is_active = str(data.get('is_active')).lower() in {'true','1','yes','on'}
        row.updated_at = datetime.utcnow()
        db.session.commit()
        return jsonify(ok=True, contact={'id': row.id, 'is_active': row.is_active})

    @app.get('/admin/qq-assistant/notifications')
    @login_required
    def qq_notifications_api():
        if not current_user.is_system_admin: abort(403)
        from models import QQNotificationDelivery
        query = QQNotificationDelivery.query.join(MeetingBooking, QQNotificationDelivery.booking_id == MeetingBooking.id)
        if not current_user.is_system_admin:
            query = query.filter(MeetingBooking.user_id.in_(current_user.managed_user_query().with_entities(User.id)))
        rows = query.order_by(QQNotificationDelivery.id.desc()).limit(200).all()
        return jsonify(deliveries=[dict(id=r.id, booking_id=r.booking_id, title=r.booking.title, event=r.event,
            revision=r.revision,status=r.status,scheduled_at=r.scheduled_at.isoformat()+'Z',attempts=r.attempts,
            error_code=r.error_code,fallback_queued_at=r.fallback_queued_at.isoformat()+'Z' if r.fallback_queued_at else None,
            target=(r.target_openid[:4]+'…' if r.target_openid else '邮件'),label=r.contact.name if r.contact else (r.user.display_name or r.user.username if r.user else '联系人')) for r in rows])

    # OpenClaw is an authenticated service-to-service caller.  It cannot
    # carry the website's browser CSRF token, so only these two endpoints are
    # exempted; all admin browser mutations remain CSRF protected.
    api['csrf'].exempt(qqbot_assistant_api)
    api['csrf'].exempt(qqbot_event_api)
    # The gateway shares one source IP for every QQ member. Its authenticated
    # service traffic uses the persistent per-binding rate above, so it does
    # not consume the website's browser/IP budget for the whole team.
    api['limiter'].exempt(qqbot_assistant_api)
    api['limiter'].exempt(qqbot_event_api)


__all__ = ["register", "handle_tool_request", "verify_gateway_signature", "QQAssistantError"]
