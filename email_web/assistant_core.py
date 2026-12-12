"""Shared business core for both Web Assistant and QQ OpenClaw Assistant.

This module owns channel-agnostic secretary actions, meeting query/draft/confirm
operations, and unified multi-channel self-service QQ binding/unbinding.
It never depends on flask.request or model-supplied user_id arguments.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from flask import current_app
from sqlalchemy import func, or_
from sqlalchemy.orm import joinedload

ALLOWED_OPERATIONS = frozenset({"create", "update", "cancel"})
ACTION_TTL_SECONDS = 10 * 60
BIND_CODE_TTL_SECONDS = 10 * 60
BIND_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
BIND_CODE_LENGTH = 8
MAX_BIND_ATTEMPTS_PER_MINUTE = 5

_bind_rate_lock = threading.Lock()
_bind_rate_windows: dict[tuple[str, str], tuple[str, int]] = {}


class AssistantCoreError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def _models():
    import models as active_models
    return active_models


def _secretary():
    import secretary as active_secretary
    return active_secretary


def _user_has_permission(user, key: str) -> bool:
    import permissions_catalog as active_perm
    return active_perm.user_has_permission(user, key)


def notify_lane(lane: str) -> None:
    try:
        from pg_notify import notify_lane as _pg_notify_lane
        _pg_notify_lane(lane)
    except Exception:
        pass


def reset_runtime_caches() -> None:
    with _bind_rate_lock:
        _bind_rate_windows.clear()


def _secret() -> str:
    return (os.environ.get("OPENCLAW_MEETING_SHARED_SECRET") or os.environ.get("SECRET_KEY") or "dev-secret-change-me").strip()


# ---------------------------------------------------------------------------
# Secretary / Agenda / Weather (shared by Web and QQ)
# ---------------------------------------------------------------------------

def execute_secretary_action(user, body: dict) -> dict:
    """Execute a personal-secretary action strictly scoped to `user`."""
    m = _models()
    sec = _secretary()
    db = m.db
    action = str(body.get("action") or "").strip().lower()
    if action == "agenda":
        from secretary_agenda import agenda
        return agenda(user, body.get("view", "all"))
    if action == "secretary_status":
        return {
            "preferences": sec.preferences(user, commit=False),
            **sec.memo_list(user),
            "message": "我是小奥同学，你的个人秘书。可以记录备忘、安排提醒、查询天气并管理每日早晚报。",
        }
    if action == "weather_current":
        pref = m.SecretaryPreference.query.filter_by(user_id=user.id).first()
        if pref is not None:
            _ = (pref.latitude, pref.longitude, pref.timezone, pref.location_name)
        user_ref = SimpleNamespace(id=user.id)
        db.session.remove()
        return sec.current_weather(user_ref)
    if action == "secretary_settings":
        if len(body) == 1:
            return {"preferences": sec.preferences(user, commit=False)}
        return {"preferences": sec.update_preferences(user, body, commit=False), "message": "秘书设置已保存。"}
    if action == "memo_batch":
        from secretary_tasks import require_enabled
        require_enabled()
        items = body.get("items")
        allowed = {
            "memo_create",
            "memo_update",
            "memo_done",
            "memo_delete",
            "memo_archive",
            "memo_restore",
            "memo_reopen",
        }
        if (
            not isinstance(items, list)
            or not 1 <= len(items) <= 10
            or any(not isinstance(item, dict) or item.get("action") not in allowed for item in items)
        ):
            raise sec.SecretaryError("INVALID_MEMO_BATCH", "一次请提供1至10个独立备忘事项。")
        try:
            with db.session.begin_nested():
                results = [execute_secretary_action(user, item) for item in items]
        except sec.SecretaryError as exc:
            raise sec.SecretaryError(exc.code, "本条消息的事项均未保存：" + exc.message, exc.status) from None
        return {"results": results, "message": f"已处理{len(results)}个事项。"}
    if action == "memo_create":
        return sec.memo_create(user, body, commit=False)
    if action == "memo_list":
        return sec.memo_list(user, bool(body.get("include_done")), body)
    if action in {"memo_update", "memo_archive", "memo_restore", "memo_reopen"}:
        from secretary_tasks import require_enabled
        require_enabled()
        target_status = {
            "memo_archive": "archived",
            "memo_restore": "restore",
            "memo_reopen": "open",
        }.get(action)
        return sec.memo_change(user, body, target_status, commit=False)
    if action == "memo_done":
        return sec.memo_change(user, body, "done", commit=False)
    if action == "memo_delete":
        return sec.memo_change(user, body, "deleted", commit=False)
    raise AssistantCoreError("INVALID_SECRETARY_ACTION", "不支持的秘书操作")


# ---------------------------------------------------------------------------
# Meeting scope, contacts, query, create/update/cancel (shared by Web and QQ)
# ---------------------------------------------------------------------------

def scope_admin_id(actor):
    from meeting_scope import active_team
    team = active_team(actor)
    if team:
        return team.primary_admin_id
    if actor.is_system_admin:
        return None
    if actor.is_admin:
        owners = actor.managed_owner_ids()
        if len(owners) != 1:
            raise AssistantCoreError("INVALID_SCOPE", "当前账号无法确定通讯录所属团队", status=403)
        return next(iter(owners))
    return actor.parent_admin_id or actor.id


def team_user_query(actor):
    m = _models()
    User = m.User
    from meeting_scope import active_team, team_users
    team = active_team(actor)
    if team:
        return team_users(team).filter(User.is_active_flag.is_(True))
    query = User.query.filter(User.is_active_flag.is_(True))
    if actor.is_admin:
        return actor.managed_user_query().filter(User.is_active_flag.is_(True))
    scope = scope_admin_id(actor)
    if scope is None:
        return query
    return query.filter(or_(User.id == scope, User.parent_admin_id == scope))


def can_manage_booking(actor, booking) -> bool:
    from meeting_scope import active_team, can_manage_team, matches_booking
    if not actor or not matches_booking(actor, booking):
        return False
    if actor.is_system_admin or booking.user_id == actor.id:
        return True
    return can_manage_team(actor, active_team(actor))


def parse_time(value):
    if not isinstance(value, str):
        raise AssistantCoreError("INVALID_TIME", "会议时间必须为带时区的 ISO 时间")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise AssistantCoreError("INVALID_TIME", "会议时间格式无效")
    if parsed.tzinfo is None:
        raise AssistantCoreError("INVALID_TIME", "会议时间必须包含时区")
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def normalise_time_payload(payload: dict, *, booking=None):
    m = _models()
    title = str(payload.get("title", booking.title if booking else "") or "").strip()
    if not title or len(title) > 200 or any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in title):
        raise AssistantCoreError("INVALID_TITLE", "会议主题不能为空且不能超过 200 字")
    start_value = payload.get("start_time")
    if start_value is None and booking is not None:
        start = booking.start_time
    else:
        start = parse_time(start_value)
    try:
        raw_duration = payload.get(
            "duration_minutes",
            int((booking.end_time - booking.start_time).total_seconds() / 60) if booking else 60,
        )
        if isinstance(raw_duration, bool) or (
            not isinstance(raw_duration, int) and not (isinstance(raw_duration, str) and raw_duration.isdigit())
        ):
            raise ValueError()
        duration = int(raw_duration)
    except (TypeError, ValueError):
        raise AssistantCoreError("INVALID_DURATION", "会议时长无效")
    if duration not in {30, 60, 90, 120, 180, 240}:
        raise AssistantCoreError("INVALID_DURATION", "会议时长仅支持 30/60/90/120/180/240 分钟")
    end = start + timedelta(minutes=duration)
    now = datetime.utcnow()
    if start <= now:
        raise AssistantCoreError("PAST_TIME", "会议必须安排在未来")
    settings = current_app.config.get("MEETING_MAX_FUTURE_DAYS")
    if settings is None:
        row = m.db.session.get(m.MeetingSettings, 1)
        settings = row.max_future_days if row else 180
    if start > now + timedelta(days=int(settings)):
        raise AssistantCoreError("TIME_OUT_OF_RANGE", "会议时间超出允许的预约范围")
    return {
        "title": title,
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "duration_minutes": duration,
    }


def contact_candidate(contact) -> dict:
    return {
        "id": contact.id,
        "name": contact.name,
        "email": contact.email,
        "qq_openid": bool(contact.qq_openid),
    }


def contact_fingerprint(contacts) -> str:
    values = [
        [
            c.id,
            c.name,
            c.email,
            c.qq_openid,
            c.account_id,
            c.user_id,
            c.scope_admin_id,
            c.updated_at.isoformat(),
            c.is_active,
        ]
        for c in sorted(contacts, key=lambda c: c.id)
    ]
    return hashlib.sha256(json.dumps(values, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def resolve_contacts(actor, payload: dict, *, corrections=None):
    m = _models()
    MeetingContact = m.MeetingContact
    User = m.User
    scope = scope_admin_id(actor)
    query = MeetingContact.query.filter(MeetingContact.is_active.is_(True))
    if scope is not None:
        query = query.filter_by(scope_admin_id=scope)
    ids = payload.get("contact_ids") or []
    names = payload.get("participant_names") or []
    if not isinstance(ids, list) or not isinstance(names, list):
        raise AssistantCoreError("INVALID_CONTACTS", "参会人参数必须为数组")
    if len(ids) + len(names) > 100:
        raise AssistantCoreError("INVALID_CONTACTS", "参会人不能超过 100 人")
    selected = []
    for raw_id in ids:
        try:
            contact = query.filter_by(id=int(raw_id)).first()
        except (TypeError, ValueError):
            contact = None
        if not contact:
            raise AssistantCoreError("CONTACT_NOT_FOUND", f"找不到通讯录联系人 {raw_id}")
        selected.append(contact)
    for raw_name in names:
        name = str(raw_name or "").strip()
        if not name:
            continue
        matches = query.filter(MeetingContact.name == name).order_by(MeetingContact.id).all()
        if not matches:
            if os.environ.get("QQ_CONTACT_PHONETIC_ENABLED", "true").lower() == "true":
                from contact_names import same_pronunciation, syllables
                if syllables(name):
                    visible = query.filter(
                        func.length(MeetingContact.name) == len(name),
                        or_(
                            MeetingContact.user_id.is_(None),
                            MeetingContact.user_id.in_(team_user_query(actor).with_entities(User.id)),
                        ),
                    )
                    possible = visible.order_by(MeetingContact.id).limit(1001).all()
                    if len(possible) <= 1000:
                        suggested = [c for c in possible if same_pronunciation(name, c.name)][:10]
                        if len(suggested) == 1:
                            matches = suggested
                            if corrections is not None:
                                corrections.append(
                                    {"heard": name, "name": matches[0].name, "contact_id": matches[0].id}
                                )
                        elif suggested:
                            raise AssistantCoreError(
                                "CONTACT_NAME_SUGGESTIONS",
                                f"“{name}”可能是语音同音字，请先确认联系人。",
                                details={
                                    "name": name,
                                    "requires_contact_choice": True,
                                    "candidates": [contact_candidate(c) for c in suggested],
                                },
                            )
            if not matches:
                raise AssistantCoreError(
                    "CONTACT_NOT_FOUND",
                    f"通讯录中没有“{name}”，请让管理员先添加",
                    details={"name": name},
                )
        if len(matches) > 1:
            raise AssistantCoreError(
                "CONTACT_AMBIGUOUS",
                f"“{name}”对应多个联系人，请确认",
                details={
                    "name": name,
                    "candidates": [
                        {
                            "id": c.id,
                            "name": c.name,
                            "email": c.email,
                            "qq_openid": bool(c.qq_openid),
                        }
                        for c in matches
                    ],
                },
            )
        selected.append(matches[0])
    unique = {contact.id: contact for contact in selected}
    for contact in unique.values():
        if contact.user_id and not team_user_query(actor).filter(User.id == contact.user_id).first():
            raise AssistantCoreError("CONTACT_FORBIDDEN", "通讯录联系人不属于当前团队")
    return list(unique.values())


def summary_payload(payload: dict, contacts) -> dict:
    return {
        "title": payload.get("title"),
        "start_time_utc": payload.get("start_time"),
        "end_time_utc": payload.get("end_time"),
        "duration_minutes": payload.get("duration_minutes"),
        "reminder_minutes": 10,
        "participants": [
            {"id": c.id, "name": c.name, "email": c.email, "qq_bound": bool(c.qq_openid)}
            for c in contacts
        ],
        "name_corrections": payload.get("name_corrections", []),
    }


def booking_payload(booking) -> dict:
    participants = [
        {"contact_id": link.contact_id, "name": link.contact.name, "email": link.contact.email}
        for link in booking.contact_links
        if link.contact
    ]
    contact_users = {link.contact.user_id for link in booking.contact_links if link.contact}
    participants.extend(
        {"user_id": item.user_id, "name": item.user.display_name or item.user.username}
        for item in booking.recipients
        if item.user and item.user_id not in contact_users
    )
    return {
        "id": booking.id,
        "title": booking.title,
        "start_time": booking.start_time.isoformat() + "Z",
        "end_time": booking.end_time.isoformat() + "Z",
        "status": booking.status,
        "meeting_id": booking.provider_meeting_id,
        "meeting_code": booking.provider_meeting_code,
        "join_url": booking.provider_join_url,
        "revision": booking.revision,
        "owner_user_id": booking.user_id,
        "reminder_minutes": booking.reminder_minutes,
        "participants": participants,
    }


def query_user_meetings(actor, body: dict, api: dict) -> dict:
    m = _models()
    MeetingBooking = m.MeetingBooking
    MeetingContactLink = m.MeetingContactLink
    MeetingRecipient = m.MeetingRecipient
    User = m.User
    from meeting_scope import active_team, booking_scope, can_manage_team

    query = MeetingBooking.query.filter(MeetingBooking.hidden_at.is_(None))
    if "_cached_credential_and_grant" in api and "_cached_active_team" in api:
        team = api["_cached_active_team"](actor)
        cred, _ = api["_cached_credential_and_grant"](actor, team)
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
        try:
            query = query.filter_by(id=int(body["booking_id"]))
        except (TypeError, ValueError):
            raise AssistantCoreError("INVALID_BOOKING", "会议编号无效")
    elif actor.is_admin and body.get("scope") == "team":
        query = query.filter(MeetingBooking.user_id.in_(team_user_query(actor).with_entities(User.id)))
    else:
        query = query.filter_by(user_id=actor.id)
    if body.get("upcoming", body.get("upcoming_only")) is True:
        query = query.filter(MeetingBooking.end_time > datetime.utcnow(), MeetingBooking.status != "cancelled")
    if body.get("from"):
        query = query.filter(MeetingBooking.start_time >= parse_time(body["from"]))
    if body.get("until"):
        query = query.filter(MeetingBooking.start_time < parse_time(body["until"]))
    can_manage_any = actor.is_system_admin or can_manage_team(actor, team)
    limited_ids_sq = (
        query.with_entities(MeetingBooking.id)
        .order_by(MeetingBooking.start_time.asc())
        .limit(100)
        .subquery()
    )
    rows = (
        MeetingBooking.query.join(limited_ids_sq, MeetingBooking.id == limited_ids_sq.c.id)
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
    return {"bookings": [booking_payload(row) for row in rows]}


def create_booking(actor, payload: dict, contacts, api: dict, *, request_prefix: str = "web-"):
    m = _models()
    db = m.db
    start = datetime.fromisoformat(payload["start_time"])
    end = datetime.fromisoformat(payload["end_time"])
    cred_id = api["_active_meeting_credential_id"](actor)
    conflict = api["meeting_conflict"](start, end, credential_id=cred_id)
    if conflict:
        raise AssistantCoreError(
            "MEETING_CONFLICT",
            "该时间段已有预约",
            status=409,
            details={
                "start_time": conflict.start_time.isoformat() + "Z",
                "end_time": conflict.end_time.isoformat() + "Z",
            },
        )
    risk = api["_meeting_risk_guard"](actor.id)
    if risk:
        try:
            body = risk[0].get_json() if isinstance(risk, tuple) else risk.get_json()
            status = risk[1] if isinstance(risk, tuple) else 429
        except Exception:
            body, status = {"error": "预约保护策略暂时拒绝请求"}, 429
        raise AssistantCoreError(
            "RISK_GUARD",
            body.get("error", "预约保护策略暂时拒绝请求"),
            status=status,
            details=body,
        )
    booking = m.MeetingBooking(
        user_id=actor.id,
        request_id=request_prefix + secrets.token_hex(24)[:56],
        title=payload["title"],
        start_time=start,
        end_time=end,
        status="pending",
        reminder_minutes=10,
        credential_id=cred_id,
    )
    db.session.add(booking)
    db.session.flush()
    for uid in {c.user_id for c in contacts if c.user_id and c.user_id != actor.id}:
        db.session.add(m.MeetingRecipient(booking_id=booking.id, user_id=uid))
    for contact in contacts:
        db.session.add(m.MeetingContactLink(booking_id=booking.id, contact_id=contact.id))
    db.session.flush()
    return booking


def update_booking(actor, booking, payload: dict, contacts, api: dict, *, request_prefix: str = "web-"):
    m = _models()
    db = m.db
    User = m.User
    if not can_manage_booking(actor, booking):
        raise AssistantCoreError("FORBIDDEN", "无权修改该会议", status=403)
    if booking.status not in {"pending", "confirmed"} or booking.cancel_requested:
        raise AssistantCoreError("BOOKING_NOT_EDITABLE", "该会议当前状态不能修改", status=409)
    start = datetime.fromisoformat(payload["start_time"])
    end = datetime.fromisoformat(payload["end_time"])
    if booking.start_time <= datetime.utcnow():
        raise AssistantCoreError("BOOKING_NOT_EDITABLE", "只能修改未来会议", status=409)
    if api["meeting_conflict"](start, end, exclude_id=booking.id, credential_id=booking.credential_id):
        raise AssistantCoreError("MEETING_CONFLICT", "修改后的时间与其他会议冲突", status=409)
    now = datetime.utcnow()
    if booking.status == "confirmed":
        if not booking.provider_meeting_id:
            raise AssistantCoreError("REMOTE_ID_MISSING", "远端会议标识缺失，请管理员先核实", status=409)
        booking.previous_start_time, booking.previous_end_time = booking.start_time, booking.end_time
        booking.status = "update_pending"
    booking.title, booking.start_time, booking.end_time = payload["title"], start, end
    booking.revision += 1
    booking.reminder_minutes = 10
    booking.updated_at = now
    change_payload = {
        "title": payload["title"],
        "start_time": start.isoformat(),
        "duration_minutes": payload["duration_minutes"],
    }
    db.session.add(
        m.MeetingChange(
            request_id=request_prefix + secrets.token_hex(24)[:56],
            booking_id=booking.id,
            user_id=actor.id,
            payload_json=json.dumps(change_payload, sort_keys=True),
            revision=booking.revision,
            status="pending" if booking.status == "update_pending" else "applied",
        )
    )
    from qq_notifications import supersede
    supersede(booking.id, commit=False)
    m.MeetingRecipient.query.filter_by(booking_id=booking.id).delete(synchronize_session=False)
    m.MeetingContactLink.query.filter_by(booking_id=booking.id).delete(synchronize_session=False)
    db.session.flush()
    db.session.expire(booking, ["recipients", "contact_links"])
    recipient_ids = {c.user_id for c in contacts if c.user_id and c.user_id != booking.user_id}
    recipient_ids.update(payload.get("preserved_recipient_user_ids", []))
    for uid in recipient_ids:
        if not team_user_query(actor).filter(User.id == uid).first():
            raise AssistantCoreError("CONTACT_FORBIDDEN", "原参会人员已离开当前团队，请重新确认参会人", status=409)
        db.session.add(m.MeetingRecipient(booking_id=booking.id, user_id=uid))
    for contact in contacts:
        db.session.add(m.MeetingContactLink(booking_id=booking.id, contact_id=contact.id))
    m.MeetingNotification.query.filter(
        m.MeetingNotification.booking_id == booking.id,
        m.MeetingNotification.event.in_(["meeting_reminder", "series_reminder"]),
        m.MeetingNotification.status.in_(["pending", "retry"]),
    ).update({"status": "superseded"}, synchronize_session=False)
    db.session.flush()
    return booking


def cancel_booking(actor, booking):
    m = _models()
    db = m.db
    if not can_manage_booking(actor, booking):
        raise AssistantCoreError("FORBIDDEN", "无权取消该会议", status=403)
    if booking.status in {"cancelled", "cancel_pending", "cancelling"}:
        return booking
    if booking.status in {"remote_unknown", "reconciling", "update_pending", "updating", "update_failed"}:
        raise AssistantCoreError("BOOKING_NOT_CANCELLABLE", "远端状态待核实，需管理员先检查", status=409)
    if booking.status == "cancel_failed" and booking.error_code in {
        "TIMEOUT",
        "CLI_ERROR",
        "CANCEL_REMOTE_UNKNOWN",
    }:
        raise AssistantCoreError("CANCEL_REMOTE_UNKNOWN", "上次取消结果待核实，不能自动重复取消", status=409)
    booking.cancel_requested = True
    if booking.status in {"pending", "failed"} and not booking.invocation_started_at:
        booking.status = "cancelled"
        booking.cancelled_at = datetime.utcnow()
    elif booking.status == "creating" and booking.invocation_started_at is None:
        booking.status = "cancelled"
        booking.cancelled_at = datetime.utcnow()
        booking.claim_token = None
    elif booking.status == "creating":
        pass
    else:
        booking.status = "cancel_pending"
    booking.updated_at = datetime.utcnow()
    m.MeetingNotification.query.filter(
        m.MeetingNotification.booking_id == booking.id,
        m.MeetingNotification.event.in_(["meeting_reminder", "series_reminder"]),
        m.MeetingNotification.status.in_(["pending", "retry"]),
    ).update({"status": "superseded"}, synchronize_session=False)
    from qq_notifications import supersede
    supersede(booking.id, commit=False)
    if booking.status == "cancelled":
        from qq_notifications import enqueue as enqueue_qq
        enqueue_qq(booking, "booking_cancelled", commit=False)
    db.session.flush()
    return booking


# ---------------------------------------------------------------------------
# Web Assistant meeting draft / confirm envelope
# ---------------------------------------------------------------------------

def _assert_web_meeting_allowed(actor, api: dict) -> None:
    if not api["meeting_enabled"]():
        raise AssistantCoreError("MEETING_DISABLED", "腾讯会议预约功能暂未启用", status=503)
    if not api["meeting_access_allowed"](actor):
        raise AssistantCoreError("MEETING_ACCESS_REVOKED", "当前账号未开通腾讯会议预约权限", status=403)


def serialize_action_request(row) -> dict:
    payload = json.loads(row.payload_json or "{}")
    return {
        "action_id": row.id,
        "operation": row.operation,
        "status": row.status,
        "expires_at": row.expires_at.isoformat() + "Z",
        "booking_id": row.booking_id,
        "summary": payload.get("_summary") or {
            "title": payload.get("title"),
            "start_time_utc": payload.get("start_time"),
            "end_time_utc": payload.get("end_time"),
            "duration_minutes": payload.get("duration_minutes"),
        },
    }


def prepare_web_meeting_action(
    actor,
    conversation,
    body: dict,
    api: dict,
    *,
    client_request_id: str | None = None,
) -> dict:
    _assert_web_meeting_allowed(actor, api)
    m = _models()
    db = m.db
    operation = str(body.get("operation") or "").strip().lower()
    if operation not in ALLOWED_OPERATIONS:
        raise AssistantCoreError("INVALID_OPERATION", "不支持的会议操作")

    booking = None
    corrections = []
    if operation == "create":
        payload = normalise_time_payload(body)
        payload["credential_id"] = api["_active_meeting_credential_id"](actor)
        contacts = resolve_contacts(actor, body, corrections=corrections)
        if corrections:
            payload["name_corrections"] = corrections
        payload["contact_ids"] = [c.id for c in contacts]
        payload["contact_fingerprint"] = contact_fingerprint(contacts)
        summary = summary_payload(payload, contacts)
    elif operation == "update":
        raw_bid = body.get("booking_id")
        booking = db.session.get(m.MeetingBooking, int(raw_bid)) if str(raw_bid or "").isdigit() else None
        if not booking or not can_manage_booking(actor, booking):
            raise AssistantCoreError("FORBIDDEN", "无权修改该会议", status=403)
        payload = normalise_time_payload(body, booking=booking)
        if "contact_ids" in body or "participant_names" in body:
            contacts = resolve_contacts(actor, body, corrections=corrections)
        else:
            contacts = [link.contact for link in booking.contact_links if link.contact]
            payload["preserved_recipient_user_ids"] = [r.user_id for r in booking.recipients]
        if corrections:
            payload["name_corrections"] = corrections
        payload["contact_ids"] = [c.id for c in contacts]
        payload["contact_fingerprint"] = contact_fingerprint(contacts)
        summary = {
            **summary_payload(payload, contacts),
            "booking": booking_payload(booking),
            "preserved_participants": [
                {"user_id": r.user_id, "name": r.user.display_name or r.user.username}
                for r in booking.recipients
            ]
            if "preserved_recipient_user_ids" in payload
            else [],
        }
    else:  # cancel
        raw_bid = body.get("booking_id")
        booking = db.session.get(m.MeetingBooking, int(raw_bid)) if str(raw_bid or "").isdigit() else None
        if not booking or not can_manage_booking(actor, booking):
            raise AssistantCoreError("FORBIDDEN", "无权取消该会议", status=403)
        payload = {"booking_id": booking.id}
        summary = {"booking": booking_payload(booking), "action": "cancel", "title": booking.title}

    payload_for_store = {**payload, "_summary": summary}
    m.AssistantActionRequest.query.filter_by(
        user_id=actor.id,
        conversation_id=conversation.id,
        status="pending",
    ).update({"status": "superseded"}, synchronize_session=False)

    nonce_source = json.dumps(
        [actor.id, conversation.id, operation, client_request_id or secrets.token_hex(8), payload],
        ensure_ascii=False,
        sort_keys=True,
    )
    raw_token = hmac.new(_secret().encode("utf-8"), nonce_source.encode("utf-8"), hashlib.sha256).hexdigest()[:16].upper()
    row = m.AssistantActionRequest(
        token_hash=hashlib.sha256((raw_token + ":" + secrets.token_hex(6)).encode("utf-8")).hexdigest(),
        user_id=actor.id,
        conversation_id=conversation.id,
        channel_type="web",
        client_request_id=client_request_id,
        expected_revision=booking.revision if booking else None,
        operation=operation,
        payload_json=json.dumps(payload_for_store, ensure_ascii=False, sort_keys=True),
        booking_id=booking.id if booking else None,
        expires_at=datetime.utcnow() + timedelta(seconds=ACTION_TTL_SECONDS),
    )
    db.session.add(row)
    db.session.flush()
    return {
        "requires_confirmation": True,
        "action_id": row.id,
        "operation": operation,
        "expires_at": row.expires_at.isoformat() + "Z",
        "summary": summary,
        "confirmation_instruction": "请核对以上内容后点击「确认执行」或「放弃」。",
    }


def confirm_web_meeting_action(actor, conversation, action_id: int, confirmed: bool, api: dict) -> dict:
    _assert_web_meeting_allowed(actor, api)
    m = _models()
    db = m.db
    api["_lock_meeting_schedule"]()

    row = (
        m.AssistantActionRequest.query.filter_by(id=action_id)
        .with_for_update()
        .first()
    )
    if not row or row.user_id != actor.id or (conversation is not None and row.conversation_id != conversation.id):
        raise AssistantCoreError("INVALID_CONFIRMATION", "确认草稿不存在或不属于当前账号", status=403)
    if row.status == "rejected":
        return {"confirmed": False, "cancelled": True, "idempotent": True, "action_id": row.id}
    if row.status == "executed":
        booking = db.session.get(m.MeetingBooking, row.booking_id) if row.booking_id else None
        if booking and not can_manage_booking(actor, booking):
            raise AssistantCoreError("FORBIDDEN", "该预约不属于当前会议账号", status=403)
        return {
            "confirmed": True,
            "idempotent": True,
            "action_id": row.id,
            "operation": row.operation,
            "booking": booking_payload(booking) if booking else None,
        }
    if row.status != "pending" or row.expires_at <= datetime.utcnow():
        if row.status == "pending":
            row.status = "expired"
            db.session.commit()
        raise AssistantCoreError("CONFIRMATION_EXPIRED", "确认草稿已过期或已失效，请重新发起。", status=409)

    if not confirmed:
        row.status = "rejected"
        row.confirmed_at = datetime.utcnow()
        db.session.commit()
        return {"confirmed": False, "cancelled": True, "action_id": row.id, "message": "已撤回本次会议草稿。"}

    payload = json.loads(row.payload_json or "{}")
    contacts = []
    if row.operation == "create" and payload.get("credential_id") != api["_active_meeting_credential_id"](actor):
        raise AssistantCoreError("STALE_CONFIRMATION", "会议账号已变更，请重新发起预约", status=409)
    if row.booking_id:
        booking = (
            m.MeetingBooking.query.filter_by(id=row.booking_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        if not booking or not can_manage_booking(actor, booking):
            raise AssistantCoreError("FORBIDDEN", "无权操作该会议", status=403)
        if booking.revision != row.expected_revision:
            raise AssistantCoreError("STALE_CONFIRMATION", "会议已发生变更，请重新查看并确认", status=409)
    if row.operation in {"create", "update"}:
        normalise_time_payload({**payload, "start_time": payload["start_time"] + "Z"})
        contacts = resolve_contacts(actor, {"contact_ids": payload.get("contact_ids", [])})
        if contact_fingerprint(contacts) != payload.get("contact_fingerprint"):
            raise AssistantCoreError("CONTACT_CHANGED", "通讯录信息已变更，请重新查看并确认邀请信息", status=409)

    if row.operation == "create":
        booking = create_booking(actor, payload, contacts, api, request_prefix="web-")
    elif row.operation == "update":
        booking = update_booking(actor, db.session.get(m.MeetingBooking, row.booking_id), payload, contacts, api, request_prefix="web-")
    else:
        booking = cancel_booking(actor, db.session.get(m.MeetingBooking, row.booking_id))

    row.status = "executed"
    row.booking_id = booking.id
    row.confirmed_at = datetime.utcnow()
    db.session.commit()
    notify_lane("meeting")
    api["_kick_inline_meeting_worker"](booking.id)
    return {
        "confirmed": True,
        "action_id": row.id,
        "operation": row.operation,
        "booking": booking_payload(booking),
        "message": "已提交会议请求，后台处理完成后会通知你。",
    }


# ---------------------------------------------------------------------------
# Unified Identity Center: self-service QQ binding code & unbinding
# ---------------------------------------------------------------------------

def mask_openid(openid: str | None) -> str:
    value = str(openid or "").strip()
    if not value:
        return ""
    if len(value) <= 8:
        return value[:2] + "…" + value[-2:] if len(value) > 4 else value[:1] + "…"
    return value[:4] + "…" + value[-4:]


def hash_binding_code(raw_code: str) -> str:
    normalized = str(raw_code or "").strip().upper()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def sync_channel_binding_from_qq(qq_binding, *, bind_source: str = "admin") -> None:
    """Dual-write ChannelBinding when QQUserBinding is created, updated, or revoked."""
    m = _models()
    db = m.db
    existing = m.ChannelBinding.query.filter_by(
        channel_type="qqbot",
        bot_id=qq_binding.account_id or "default",
        external_user_id=qq_binding.qq_openid,
    ).first()
    now = datetime.utcnow()
    if existing is None:
        existing = m.ChannelBinding(
            user_id=qq_binding.user_id,
            channel_type="qqbot",
            bot_id=qq_binding.account_id or "default",
            external_user_id=qq_binding.qq_openid,
            status=qq_binding.status,
            bind_source=bind_source,
            bound_at=qq_binding.approved_at or now,
            revoked_at=now if qq_binding.status == "revoked" else None,
            last_seen_at=qq_binding.last_seen_at,
        )
        db.session.add(existing)
    else:
        existing.user_id = qq_binding.user_id
        existing.status = qq_binding.status
        existing.bind_source = bind_source or existing.bind_source
        existing.revoked_at = now if qq_binding.status == "revoked" else None
        if qq_binding.status == "active" and not existing.bound_at:
            existing.bound_at = now
        existing.last_seen_at = qq_binding.last_seen_at or existing.last_seen_at
        existing.updated_at = now


def get_user_binding_status(user, *, bot_id: str = "default") -> dict:
    m = _models()
    now = datetime.utcnow()
    active_qq = (
        m.QQUserBinding.query.filter_by(user_id=user.id, status="active")
        .order_by(m.QQUserBinding.id.desc())
        .all()
    )
    active_channel = (
        m.ChannelBinding.query.filter_by(user_id=user.id, channel_type="qqbot", status="active")
        .order_by(m.ChannelBinding.id.desc())
        .all()
    )
    pending_code = (
        m.ChannelBindingCode.query.filter(
            m.ChannelBindingCode.user_id == user.id,
            m.ChannelBindingCode.channel_type == "qqbot",
            m.ChannelBindingCode.bot_id == bot_id,
            m.ChannelBindingCode.status == "pending",
            m.ChannelBindingCode.expires_at > now,
        )
        .order_by(m.ChannelBindingCode.id.desc())
        .first()
    )
    bindings_list = []
    seen = set()
    for b in active_qq:
        key = (b.account_id, b.qq_openid)
        seen.add(key)
        bindings_list.append(
            {
                "id": b.id,
                "bot_id": b.account_id,
                "masked_openid": mask_openid(b.qq_openid),
                "status": b.status,
                "last_seen_at": b.last_seen_at.isoformat() + "Z" if b.last_seen_at else None,
            }
        )
    for cb in active_channel:
        key = (cb.bot_id, cb.external_user_id)
        if key in seen:
            continue
        bindings_list.append(
            {
                "id": cb.id,
                "bot_id": cb.bot_id,
                "masked_openid": mask_openid(cb.external_user_id),
                "status": cb.status,
                "last_seen_at": cb.last_seen_at.isoformat() + "Z" if cb.last_seen_at else None,
            }
        )
    return {
        "qq_assistant_enabled": bool(current_app.config.get("QQ_ASSISTANT_ENABLED", False)),
        "self_bind_enabled": bool(current_app.config.get("QQ_SELF_BIND_ENABLED", True)),
        "qq_permission_allowed": bool(_user_has_permission(user, "qq.assistant.use")),
        "bound": len(bindings_list) > 0,
        "bindings": bindings_list,
        "pending_code_expires_at": pending_code.expires_at.isoformat() + "Z" if pending_code else None,
    }


def issue_qq_binding_code(user, *, bot_id: str = "default", ttl_seconds: int = BIND_CODE_TTL_SECONDS) -> dict:
    if not current_app.config.get("QQ_SELF_BIND_ENABLED", True):
        raise AssistantCoreError("QQ_SELF_BIND_DISABLED", "自助绑定功能当前已关闭", status=403)
    if not user or not user.is_active:
        raise AssistantCoreError("ACCOUNT_INACTIVE", "当前账号不可用", status=403)
    if not _user_has_permission(user, "qq.assistant.use"):
        raise AssistantCoreError("QQ_PERMISSION_DENIED", "当前账号未开通 QQ 小奥同学使用权限，请联系管理员。", status=403)

    m = _models()
    db = m.db
    now = datetime.utcnow()
    clean_bot = (bot_id or "default").strip()[:80] or "default"

    m.ChannelBindingCode.query.filter_by(
        user_id=user.id,
        channel_type="qqbot",
        bot_id=clean_bot,
        status="pending",
    ).update({"status": "revoked"}, synchronize_session=False)

    raw_code = "".join(secrets.choice(BIND_CODE_ALPHABET) for _ in range(BIND_CODE_LENGTH))
    expires_at = now + timedelta(seconds=max(60, min(int(ttl_seconds), 3600)))
    code_row = m.ChannelBindingCode(
        user_id=user.id,
        channel_type="qqbot",
        bot_id=clean_bot,
        code_hash=hash_binding_code(raw_code),
        status="pending",
        expires_at=expires_at,
    )
    db.session.add(code_row)
    m.LogManager.add_log(
        user,
        action="qq_bind_code_issued",
        status="success",
        message=f"生成 QQ 自助绑定码（bot={clean_bot}）",
        module="qq_assistant",
        target_object="QQ 绑定码",
        visible_to_admin=True,
        commit=False,
    )
    db.session.commit()
    return {
        "code": raw_code,
        "command": f"绑定 {raw_code}",
        "bot_id": clean_bot,
        "expires_at": expires_at.isoformat() + "Z",
        "ttl_seconds": int((expires_at - now).total_seconds()),
    }


def _check_bind_rate_limit(account_id: str, qq_openid: str) -> None:
    minute = datetime.utcnow().strftime("%Y%m%d%H%M")
    key = (account_id, qq_openid)
    with _bind_rate_lock:
        prev_min, prev_count = _bind_rate_windows.get(key, ("", 0))
        count = prev_count if prev_min == minute else 0
        if count >= MAX_BIND_ATTEMPTS_PER_MINUTE:
            raise AssistantCoreError("RATE_LIMIT", "绑定尝试过于频繁，请 1 分钟后再试。", status=429)
        if len(_bind_rate_windows) >= 2048 and key not in _bind_rate_windows:
            _bind_rate_windows.clear()
        _bind_rate_windows[key] = (minute, count + 1)


def redeem_qq_binding_code(*, account_id: str, qq_openid: str, raw_code: str, lock_schedule=None) -> dict:
    if not current_app.config.get("QQ_SELF_BIND_ENABLED", True):
        raise AssistantCoreError("QQ_SELF_BIND_DISABLED", "自助绑定功能当前已关闭", status=403)
    clean_account = str(account_id or "default").strip()[:80] or "default"
    clean_openid = str(qq_openid or "").strip()
    clean_code = str(raw_code or "").strip().upper()
    if not clean_openid or len(clean_openid) > 255 or any(ord(ch) < 32 for ch in clean_account + clean_openid):
        raise AssistantCoreError("INVALID_QQ_IDENTITY", "QQ 身份标识无效", status=400)
    _check_bind_rate_limit(clean_account, clean_openid)
    if not clean_code or not clean_code.isalnum() or not (6 <= len(clean_code) <= 16):
        raise AssistantCoreError("INVALID_BIND_CODE", "绑定码格式无效，请在网站个人中心或「小奥同学」页面生成绑定码。", status=400)

    m = _models()
    db = m.db
    if lock_schedule is not None:
        lock_schedule()

    now = datetime.utcnow()
    code_hash = hash_binding_code(clean_code)
    code_row = m.ChannelBindingCode.query.filter_by(code_hash=code_hash).with_for_update().first()
    if not code_row or code_row.channel_type != "qqbot" or code_row.bot_id != clean_account:
        raise AssistantCoreError("INVALID_BIND_CODE", "绑定码无效，请核对后重试或重新生成。", status=404)
    if code_row.status == "used":
        raise AssistantCoreError("BIND_CODE_USED", "该绑定码已被使用，请在网站重新生成。", status=409)
    if code_row.status != "pending":
        raise AssistantCoreError("BIND_CODE_REVOKED", "该绑定码已作废，请在网站重新生成。", status=409)
    if code_row.expires_at <= now:
        code_row.status = "expired"
        db.session.commit()
        raise AssistantCoreError("BIND_CODE_EXPIRED", "绑定码已过期，请在网站重新生成。", status=410)

    target = db.session.get(m.User, code_row.user_id)
    if not target or not target.is_active:
        raise AssistantCoreError("ACCOUNT_INACTIVE", "关联的网站账号已停用，无法绑定。", status=403)
    if not _user_has_permission(target, "qq.assistant.use"):
        raise AssistantCoreError("QQ_PERMISSION_DENIED", "该网站账号暂未开通 QQ 小奥同学权限。", status=403)

    existing_qq = m.QQUserBinding.query.filter_by(account_id=clean_account, qq_openid=clean_openid).with_for_update().first()
    if existing_qq and existing_qq.user_id != target.id and existing_qq.status == "active":
        raise AssistantCoreError("QQ_BINDING_CONFLICT", "当前 QQ 已绑定其他网站账号，请先解绑后再试。", status=409)
    existing_ch = m.ChannelBinding.query.filter_by(
        channel_type="qqbot", bot_id=clean_account, external_user_id=clean_openid
    ).with_for_update().first()
    if existing_ch and existing_ch.user_id != target.id and existing_ch.status == "active":
        raise AssistantCoreError("QQ_BINDING_CONFLICT", "当前 QQ 已绑定其他网站账号，请先解绑后再试。", status=409)

    if existing_qq is None:
        existing_qq = m.QQUserBinding(
            user_id=target.id,
            account_id=clean_account,
            qq_openid=clean_openid,
            status="active",
            requested_at=now,
            approved_at=now,
            last_seen_at=now,
        )
        db.session.add(existing_qq)
    else:
        existing_qq.user_id = target.id
        existing_qq.status = "active"
        existing_qq.approved_at = now
        existing_qq.last_seen_at = now
        existing_qq.updated_at = now

    sync_channel_binding_from_qq(existing_qq, bind_source="self_code")

    # Best-effort contact sync within the member's scope without blocking binding on ambiguity.
    contact_sync_note = _best_effort_sync_contact(target, clean_account, clean_openid)

    code_row.status = "used"
    code_row.used_by_external_id = clean_openid
    code_row.used_at = now

    m.LogManager.add_log(
        target,
        action="qq_self_bind_succeeded",
        status="success",
        message=f"用户通过自助绑定码完成 QQ 绑定（bot={clean_account}，通讯录={contact_sync_note}）",
        module="qq_assistant",
        target_object="QQ 绑定",
        visible_to_admin=True,
        commit=False,
    )
    db.session.commit()
    name = target.display_name or target.username
    return {
        "bound": True,
        "user_id": target.id,
        "username": name,
        "account_id": clean_account,
        "qq_openid": clean_openid,
        "contact_sync": contact_sync_note,
        "message": f"绑定成功！已关联网站账号「{name}」，并继承个人权限与秘书设置。现在可以直接对我说话了。",
    }


def _best_effort_sync_contact(target, account_id: str, openid: str) -> str:
    m = _models()
    scope = (target.primary_owner_id or target.id) if target.is_admin else (target.parent_admin_id or target.id)
    rows = m.MeetingContact.query.filter_by(scope_admin_id=scope, user_id=target.id).all()
    if len(rows) > 1:
        return "skipped_ambiguous"
    row = rows[0] if rows else None
    collision = m.MeetingContact.query.filter_by(scope_admin_id=scope, account_id=account_id, qq_openid=openid).all()
    if any(c.user_id != target.id for c in collision):
        return "skipped_conflict"
    if row and row.qq_openid and (row.qq_openid != openid or row.account_id != account_id):
        # Allow switching own QQ contact identity cleanly on self-bind.
        pass
    now = datetime.utcnow()
    created = row is None
    if created:
        row = m.MeetingContact(
            scope_admin_id=scope,
            user_id=target.id,
            name=target.display_name or target.username,
            is_active=True,
        )
        m.db.session.add(row)
    if not row.email:
        row.email = target.alert_email or target.bound_email or None
    row.account_id = account_id
    row.qq_openid = openid
    row.updated_at = now
    return "created" if created else "updated"


def unbind_qq_channel(user, *, account_id: str | None = None, qq_openid: str | None = None, actor=None) -> dict:
    m = _models()
    db = m.db
    now = datetime.utcnow()

    qq_query = m.QQUserBinding.query.filter_by(user_id=user.id, status="active")
    ch_query = m.ChannelBinding.query.filter_by(user_id=user.id, channel_type="qqbot", status="active")
    if account_id:
        qq_query = qq_query.filter_by(account_id=account_id)
        ch_query = ch_query.filter_by(bot_id=account_id)
    if qq_openid:
        qq_query = qq_query.filter_by(qq_openid=qq_openid)
        ch_query = ch_query.filter_by(external_user_id=qq_openid)

    qq_rows = qq_query.with_for_update().all()
    ch_rows = ch_query.with_for_update().all()
    if not qq_rows and not ch_rows:
        return {"unbound": False, "revoked_count": 0, "message": "当前账号尚未绑定 QQ。"}

    revoked_binding_ids = []
    for row in qq_rows:
        row.status = "revoked"
        row.updated_at = now
        revoked_binding_ids.append(row.id)
        sync_channel_binding_from_qq(row, bind_source="self_unbind")
    for ch in ch_rows:
        if ch.status != "revoked":
            ch.status = "revoked"
            ch.revoked_at = now
            ch.updated_at = now

    if revoked_binding_ids:
        m.QQActionRequest.query.filter(
            m.QQActionRequest.binding_id.in_(revoked_binding_ids),
            m.QQActionRequest.status == "pending",
        ).update({"status": "superseded"}, synchronize_session=False)

    log_actor = actor or user
    m.LogManager.add_log(
        log_actor,
        action="qq_self_unbind",
        status="success",
        message=f"解除网站用户 {user.id} 的 QQ 绑定（保留历史业务数据）",
        module="qq_assistant",
        target_object="QQ 解绑",
        visible_to_admin=True,
        commit=False,
    )
    db.session.commit()
    count = max(len(qq_rows), len(ch_rows))
    return {
        "unbound": True,
        "revoked_count": count,
        "message": "已解绑 QQ 账号。你的网站会议、备忘录和对话历史已完整保留，后续可随时重新绑定。",
    }


# ---------------------------------------------------------------------------
# Cross-channel unified conversation context & daily usage aggregation
# ---------------------------------------------------------------------------

CROSS_CHANNEL_TEXT_LIMIT = 2000
_SENSITIVE_KEY_TOKENS = (
    "secret",
    "password",
    "token",
    "api_key",
    "apikey",
    "private_key",
    "credential",
    "encrypted_",
    "p256dh",
    "auth",
    "code_hash",
    "confirmation_code",
)


def _truncate_channel_text(value: str | None, limit: int = CROSS_CHANNEL_TEXT_LIMIT) -> str:
    text = str(value or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit]


def _is_sensitive_key(key: str) -> bool:
    lower = str(key or "").strip().lower()
    return any(tok in lower for tok in _SENSITIVE_KEY_TOKENS)


def _sanitize_tool_payload(value, *, depth: int = 0):
    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, dict):
        cleaned = {}
        for k, v in list(value.items())[:40]:
            ks = str(k)
            if _is_sensitive_key(ks):
                continue
            cleaned[ks] = _sanitize_tool_payload(v, depth=depth + 1)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_sanitize_tool_payload(item, depth=depth + 1) for item in list(value)[:30]]
    return str(value)[:500]


def get_or_create_unified_conversation(
    user_id: int,
    *,
    channel_type: str = "web",
    conversation_id: int | None = None,
):
    """Return the user's shared AssistantConversation across Web and IM channels."""
    m = _models()
    uid = int(user_id)
    ch = str(channel_type or "web").strip()[:32] or "web"
    if conversation_id:
        conv = m.AssistantConversation.query.filter_by(id=int(conversation_id), user_id=uid).first()
        if conv is not None:
            return conv
    conv = (
        m.AssistantConversation.query.filter_by(user_id=uid)
        .order_by(m.AssistantConversation.last_active_at.desc(), m.AssistantConversation.id.desc())
        .first()
    )
    if conv is None:
        now = datetime.utcnow()
        conv = m.AssistantConversation(
            user_id=uid,
            title="小奥同学对话",
            active_channel=ch,
            state_json="{}",
            last_active_at=now,
            created_at=now,
            updated_at=now,
        )
        m.db.session.add(conv)
        m.db.session.flush()
    return conv


def get_shared_conversation_state(user_id: int) -> dict:
    """Read cross-channel reference state (e.g. last_memo_id, last_booking_id) without creating rows."""
    m = _models()
    conv = (
        m.AssistantConversation.query.filter_by(user_id=int(user_id))
        .order_by(m.AssistantConversation.last_active_at.desc(), m.AssistantConversation.id.desc())
        .first()
    )
    if conv is None or not conv.state_json:
        return {}
    try:
        parsed = json.loads(conv.state_json)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def update_shared_conversation_state(
    user_id: int,
    updates: dict,
    *,
    channel_type: str | None = None,
    commit: bool = False,
) -> dict:
    """Merge cross-channel reference state into the user's unified conversation."""
    m = _models()
    conv = get_or_create_unified_conversation(user_id, channel_type=channel_type or "web")
    try:
        state = json.loads(conv.state_json or "{}")
        if not isinstance(state, dict):
            state = {}
    except Exception:
        state = {}
    for key, val in (updates or {}).items():
        ks = str(key)
        if _is_sensitive_key(ks):
            continue
        if val is None:
            state.pop(ks, None)
        else:
            state[ks] = val
    now = datetime.utcnow()
    conv.state_json = json.dumps(state, ensure_ascii=False, sort_keys=True)
    conv.updated_at = now
    if channel_type:
        conv.active_channel = str(channel_type).strip()[:32] or conv.active_channel
    m.db.session.flush()
    if commit:
        m.db.session.commit()
    return state


def record_channel_turn(
    user_id: int,
    *,
    channel_type: str,
    external_message_id: str | None = None,
    user_text: str = "",
    assistant_text: str = "",
    tool_name: str | None = None,
    tool_payload=None,
    latency_ms: int | None = None,
    commit: bool = False,
) -> dict:
    """Record a cross-channel (e.g. QQ) turn into the user's unified AssistantConversation.

    Idempotently deduplicates by (user_id, channel_type, external_message_id),
    truncates long texts to 2000 chars, and strips sensitive fields from payloads.
    """
    m = _models()
    uid = int(user_id)
    ch = str(channel_type or "qqbot").strip()[:32] or "qqbot"
    ext_id = str(external_message_id or "").strip()[:128] or None
    if ext_id:
        existing = m.AssistantMessage.query.filter_by(
            user_id=uid,
            channel_type=ch,
            external_message_id=ext_id,
        ).first()
        if existing is not None:
            return {"deduplicated": True, "conversation_id": existing.conversation_id}

    clean_user = _truncate_channel_text(user_text, CROSS_CHANNEL_TEXT_LIMIT)
    clean_assistant = _truncate_channel_text(assistant_text, CROSS_CHANNEL_TEXT_LIMIT)
    if not clean_user and not clean_assistant and not tool_name:
        return {"deduplicated": False, "skipped": True}

    conv = get_or_create_unified_conversation(uid, channel_type=ch)
    now = datetime.utcnow()
    conv.active_channel = ch
    conv.last_active_at = now
    conv.updated_at = now

    if clean_user:
        m.db.session.add(
            m.AssistantMessage(
                conversation_id=conv.id,
                user_id=uid,
                channel_type=ch,
                external_message_id=ext_id,
                role="user",
                content=clean_user,
                created_at=now,
            )
        )
    if clean_assistant or tool_name:
        payload_json = None
        if tool_payload is not None:
            sanitized = _sanitize_tool_payload(tool_payload)
            try:
                raw_json = json.dumps(sanitized, ensure_ascii=False, sort_keys=True)
                payload_json = raw_json[:4000]
            except Exception:
                payload_json = None
        m.db.session.add(
            m.AssistantMessage(
                conversation_id=conv.id,
                user_id=uid,
                channel_type=ch,
                external_message_id=ext_id if not clean_user else None,
                role="assistant",
                content=clean_assistant,
                tool_name=str(tool_name).strip()[:64] if tool_name else None,
                tool_payload_json=payload_json,
                latency_ms=max(0, int(latency_ms)) if latency_ms is not None else None,
                created_at=now,
            )
        )
    m.db.session.flush()
    if commit:
        m.db.session.commit()
    return {"deduplicated": False, "conversation_id": conv.id}


def record_assistant_usage(
    user_id: int,
    channel_type: str,
    *,
    llm_calls: int = 0,
    stt_calls: int = 0,
    error: bool = False,
    rate_limited: bool = False,
    latency_ms: int = 0,
    commit: bool = False,
) -> None:
    """Safely upsert/increment daily assistant usage metrics (UTC+8 date)."""
    m = _models()
    db = m.db
    uid = int(user_id)
    ch = str(channel_type or "web").strip()[:32] or "web"
    stat_date = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime("%Y-%m-%d")
    now = datetime.utcnow()
    tbl = m.AssistantUsageDaily.__table__

    from sqlalchemy.dialects.postgresql import insert as pg_insert
    from sqlalchemy.dialects.sqlite import insert as sqlite_insert

    insert_fn = pg_insert if db.engine.dialect.name == "postgresql" else sqlite_insert
    stmt = insert_fn(tbl).values(
        stat_date=stat_date,
        user_id=uid,
        channel_type=ch,
        request_count=1,
        llm_calls=max(0, int(llm_calls or 0)),
        stt_calls=max(0, int(stt_calls or 0)),
        error_count=1 if error else 0,
        rate_limited_count=1 if rate_limited else 0,
        total_latency_ms=max(0, int(latency_ms or 0)),
        updated_at=now,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=["stat_date", "user_id", "channel_type"],
        set_={
            "request_count": tbl.c.request_count + stmt.excluded.request_count,
            "llm_calls": tbl.c.llm_calls + stmt.excluded.llm_calls,
            "stt_calls": tbl.c.stt_calls + stmt.excluded.stt_calls,
            "error_count": tbl.c.error_count + stmt.excluded.error_count,
            "rate_limited_count": tbl.c.rate_limited_count + stmt.excluded.rate_limited_count,
            "total_latency_ms": tbl.c.total_latency_ms + stmt.excluded.total_latency_ms,
            "updated_at": now,
        },
    )
    db.session.execute(stmt)
    if commit:
        db.session.commit()
