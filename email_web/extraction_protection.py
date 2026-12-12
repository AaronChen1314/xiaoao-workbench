"""Shared policy for both verification code endpoints."""
from __future__ import annotations

import hashlib
import json
import secrets
from calendar import monthrange
from contextlib import contextmanager
from datetime import datetime, time, timedelta, timezone
from math import ceil
from zoneinfo import ZoneInfo

from flask import current_app, g, jsonify, request
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import func, select, text, union_all

LIMIT = 30
COOKIE = "extraction_device"
COOKIE_AGE = 90 * 86400
POLICY = (
    "为保护共享账号，每个网站账号、每个浏览器设备在滚动 1 个月内各最多尝试提取 30 次。"
    "同一浏览器中开启了限额的账号共用浏览器名额。每次计入限额的尝试在一个自然月后释放名额。"
)
PROTECTION_NOTICE = "由于近期验证码提取次数较多，为了保护共享账号，验证码提取受到限制。"
PROTECTION_BLOCKED = "由于近期验证码提取次数较多，为了保护共享账号，当前暂时无法提取验证码。"
PROTECTION_STATUSES = frozenset({"extraction_disabled", "extraction_rate_limited", "chatgpt_email_selection_required"})
BEIJING = ZoneInfo("Asia/Shanghai")


def extraction_disabled(user, now=None):
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return user.extraction_disabled_until is not None and user.extraction_disabled_until > now


def restriction_expiry(now=None):
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None) + timedelta(days=14)


def _shift_month(value, offset):
    year, month = divmod(value.year * 12 + value.month - 1 + offset, 12)
    month += 1
    return value.replace(year=year, month=month, day=min(value.day, monthrange(year, month)[1]))


def _attempt_expiry(timestamp):
    local = datetime.fromtimestamp(timestamp, BEIJING)
    return _shift_month(local, 1).timestamp()


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="extraction-device-v1")


def device_key():
    token = request.cookies.get(COOKIE)
    if token:
        try:
            identity = _serializer().loads(token, max_age=COOKIE_AGE)
            if isinstance(identity, str) and len(identity) == 32:
                return f"device:{identity}"
        except BadSignature:
            pass
    if not hasattr(g, "new_extraction_device"):
        g.new_extraction_device = secrets.token_hex(16)
    return f"device:{g.new_extraction_device}"


def set_device_cookie(response):
    identity = g.get("new_extraction_device")
    if identity:
        response.set_cookie(
            COOKIE, _serializer().dumps(identity), max_age=COOKIE_AGE,
            httponly=True, secure=current_app.config["SESSION_COOKIE_SECURE"], samesite="Lax",
        )
    return response


def recent_extraction_stats(user):
    from models import AuditDailyStat, AuditLog, db

    today = datetime.now(timezone.utc).date()
    first_day = _shift_month(today, -1)
    cutoff = datetime.combine(first_day, time.min)
    actions = ("fetch_code", "fetch_blocked")
    live = (
        select(AuditLog.action, AuditLog.status, func.count().label("total"))
        .where(AuditLog.user_id == user.id, AuditLog.requested_at >= cutoff, AuditLog.action.in_(actions))
        .group_by(AuditLog.action, AuditLog.status)
    )
    # Archived rows use UTC days and usernames. Exclude archives on and before
    # creation day, when a deleted account with the same name could own them.
    archived = select(AuditDailyStat.action, AuditDailyStat.status, AuditDailyStat.count.label("total")).where(
        AuditDailyStat.username == user.username, AuditDailyStat.stat_date >= first_day,
        AuditDailyStat.stat_date <= today, AuditDailyStat.stat_date > user.created_at.date(),
        AuditDailyStat.action.in_(actions),
    )
    # One statement sees a consistent snapshot even while maintenance archives rows.
    rows = db.session.execute(union_all(live, archived))
    total = succeeded = blocked = 0
    for action, status, count in rows:
        total += count
        if action == "fetch_code" and status == "success":
            succeeded += count
        if action == "fetch_blocked":
            blocked += count
    return {"attempts": total, "successes": succeeded, "blocked": blocked}


def recent_extraction_records(user, limit=30):
    from models import AuditLog, EmailConfig, db

    today = datetime.now(timezone.utc).date()
    cutoff = datetime.combine(_shift_month(today, -1), time.min)
    rows = (
        db.session.query(AuditLog, EmailConfig.display_name, EmailConfig.email_address)
        .outerjoin(EmailConfig, AuditLog.email_config_id == EmailConfig.id)
        .filter(
            AuditLog.user_id == user.id,
            AuditLog.requested_at >= cutoff,
            AuditLog.action.in_(("fetch_code", "fetch_blocked")),
        )
        .order_by(AuditLog.requested_at.desc(), AuditLog.id.desc())
        .limit(limit)
        .all()
    )
    status_labels = {
        "success": "成功",
        "not_found": "未找到",
        "busy": "查询繁忙",
        "cooldown": "冷却中",
        "extraction_disabled": "已停用",
        "extraction_rate_limited": "已达上限",
        "chatgpt_email_selection_required": "待选邮箱",
    }
    records = []
    for log, display_name, email_address in rows:
        if display_name and email_address:
            mailbox_label = f"{display_name}（{email_address}）"
        elif display_name or email_address:
            mailbox_label = display_name or email_address
        else:
            mailbox_label = "系统/未指定邮箱"
        status_label = status_labels.get(log.status, "失败" if log.action == "fetch_code" else "拦截")
        records.append({
            "requested_at": log.requested_at,
            "mailbox_label": mailbox_label,
            "status": log.status,
            "status_label": status_label,
            "message": (log.message or "")[:120],
        })
    return records


@contextmanager
def _reservation_transaction(session):
    """Finish the request's authorization transaction before mailbox I/O."""
    try:
        conn = session.connection()
        if conn.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        yield conn
        session.commit()
    except Exception:
        session.rollback()
        raise


def _reserve(user_id, device, email_id=None):
    """Atomically reserve both counters before a request starts mailbox work."""
    from models import ExtractionRateWindow, User, db, user_email_permissions

    windows = ExtractionRateWindow.__table__
    users = User.__table__
    keys = (f"user:{user_id}", device)
    with _reservation_transaction(db.session) as conn:
        user_query = select(users.c.is_active_flag, users.c.role, users.c.extraction_disabled_until,
                            users.c.extraction_rate_limit_enabled,
                            users.c.chatgpt_single_email, users.c.chatgpt_login_email_id,
                            users.c.chatgpt_login_email_until).where(users.c.id == user_id)
        user = conn.execute(user_query.with_for_update()).one_or_none()
        now = datetime.now(timezone.utc)
        if user is None or not user.is_active_flag or extraction_disabled(user, now.replace(tzinfo=None)):
            return "extraction_disabled", None
        if user.role == "user" and user.chatgpt_single_email:
            if (not user.chatgpt_login_email_until or user.chatgpt_login_email_until <= now.replace(tzinfo=None)
                    or user.chatgpt_login_email_id != email_id):
                return "chatgpt_email_selection_required", None
            grants = user_email_permissions.c
            if conn.execute(select(grants.email_id).where(grants.user_id == user_id, grants.email_id == email_id)).scalar_one_or_none() is None:
                return "chatgpt_email_selection_required", None
        if not user.extraction_rate_limit_enabled:
            return None, None
        # The user row serializes one account. Lock the device independently
        # so different accounts sharing a browser also serialize.
        if conn.dialect.name == "postgresql":
            key = int.from_bytes(hashlib.sha256(device.encode()).digest()[:8], "big", signed=True)
            conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        now = datetime.now(timezone.utc)
        timestamp = now.timestamp()
        stored = dict(conn.execute(select(windows.c.key, windows.c.attempts).where(windows.c.key.in_(keys))).all())
        active = {}
        waits = []
        for key in keys:
            attempts = [(t, _attempt_expiry(t)) for t in json.loads(stored.get(key, "[]"))]
            remaining = [(t, expires) for t, expires in attempts if expires > timestamp]
            active[key] = [t for t, _ in remaining]
            if len(remaining) >= LIMIT:
                waits.append(ceil(min(expires for _, expires in remaining) - timestamp))
        if waits:
            return "extraction_rate_limited", max(waits)
        for key, attempts in active.items():
            values = {"attempts": json.dumps([*attempts, timestamp]), "updated_at": now.replace(tzinfo=None)}
            if key in stored:
                conn.execute(windows.update().where(windows.c.key == key).values(**values))
            else:
                conn.execute(windows.insert().values(key=key, **values))
    return None, None


def deny_extraction(user, log_action, *, email_id=None):
    if extraction_disabled(user):
        status, wait = "extraction_disabled", None
    elif email_id is not None:
        status, wait = _reserve(user.id, device_key(), email_id)
    else:
        return None
    if not status:
        return None
    return reject_extraction(user, log_action, status, wait)


def reject_extraction(user, log_action, status, wait=None):
    if wait:
        message = "由于近期验证码提取次数较多，为了保护共享账号，你的账号或当前浏览器已达到滚动一个月内的提取上限。"
        audit_message = "已达到滚动一个月内的验证码提取上限。"
        guidance = "请稍后再试，或联系管理员。"
        code = 429
    elif status == "chatgpt_email_selection_required":
        message = "请选择 ChatGPT 登录邮箱，或使用保护期内已选的邮箱。"
        audit_message = message
        guidance = "请刷新提取页，查看所选邮箱及有效期。"
        code = 403
    else:
        message = "由于近期验证码提取次数较多，为了保护共享账号，管理员暂时关闭了你的验证码提取功能。"
        audit_message = "管理员已暂停该用户的验证码提取功能。"
        guidance = "如需恢复，请联系管理员。"
        code = 403
    log_action("fetch_blocked", status, audit_message)
    response = jsonify(status=status, message=message, guidance=guidance,
                       activity=recent_extraction_stats(user))
    if wait:
        response.headers["Retry-After"] = str(wait)
    return response, code
