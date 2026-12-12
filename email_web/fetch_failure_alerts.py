"""User-scoped failure streaks and a durable, independently retried SMTP outbox."""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, text

from alerting import alert_config_from_env, build_fetch_failure_message, send_email_message
from models import AuditLog, EmailConfig, FetchAlertDelivery, SYSTEM_ADMIN_USERNAME, User, UserFetchFailureState, db

_state_lock = threading.RLock()
_delivery_lock = threading.Lock()


def validate_alert_email(value: str) -> str:
    value = (value or "").strip()
    if value and (len(value) > 255 or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?\.[A-Za-z]{2,63}", value)):
        raise ValueError("告警邮箱格式无效。")
    return value


@dataclass(frozen=True)
class FetchFailureAlertEvent:
    state_id: int
    claimed_at: datetime
    username: str
    display_name: str
    email_address: str
    failure_count: int
    failure_status: str
    window_minutes: int = 0
    owner_name: str = "归属异常（仅通知系统管理员）"
    event_id: str = ""
    reason_code: str = "unknown"


def next_alert_send_at(now: datetime) -> datetime:
    """Input/output UTC; Beijing quiet hours are [23:00, next day 09:30)."""
    utc = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
    local = utc + timedelta(hours=8)
    minute = local.hour * 60 + local.minute
    if minute >= 23 * 60:
        local = (local + timedelta(days=1)).replace(hour=9, minute=30, second=0, microsecond=0)
    elif minute < 9 * 60 + 30:
        local = local.replace(hour=9, minute=30, second=0, microsecond=0)
    else:
        return utc
    return local - timedelta(hours=8)


def _audit(message: str, status: str = "info") -> None:
    db.session.add(AuditLog(action="fetch_alert_delivery", status=status,
                            message=message, visible_to_admin=False))


def resolve_alert_recipients(user: User) -> tuple[list[str], str]:
    systems = User.query.filter(or_(User.role == "system_admin", User.username == SYSTEM_ADMIN_USERNAME)).all()
    addresses = [admin.alert_email for admin in systems if admin.alert_email]
    if not addresses:
        addresses = os.environ.get("ALERT_EMAIL_TO", "").split(",")
    owner = user if user.is_admin else user.parent_admin
    owner_name = "归属异常（仅通知系统管理员）"
    if owner and owner.is_admin:
        owner_name = owner.username
        if not owner.is_system_admin:
            if owner.is_active and owner.alert_email:
                addresses.append(owner.alert_email)
            else:
                _audit(f"所属管理员 {owner.username} 未配置有效告警邮箱或已停用；系统管理员仍接收告警", "warning")
    else:
        _audit(f"用户 {user.username} 归属异常；仅通知系统管理员", "warning")
    recipients = {}
    for raw in addresses:
        try:
            address = validate_alert_email(raw)
        except ValueError:
            _audit("告警接收邮箱格式异常，已跳过该地址", "error")
            continue
        if address:
            recipients.setdefault(address.casefold(), address)
    return list(recipients.values()), owner_name


def record_fetch_result(user: User, email_config: EmailConfig, status: str, *,
                        now: datetime | None = None,
                        alerts_enabled: bool = True, reason_code: str = "unknown") -> FetchFailureAlertEvent | None:
    """Count retrieval outcomes only. Success starts a fresh streak immediately."""
    now = now or datetime.utcnow()
    normalized = (status or "error").strip().lower()
    if normalized not in {"success", "error", "not_found"}:
        return None
    user_id = user.id
    with _state_lock:
        try:
            if db.engine.dialect.name == "postgresql":
                lock_id = int.from_bytes(hashlib.blake2b(f"fetch-failure:{user_id}".encode(), digest_size=8).digest(), "big") & 0x7FFF_FFFF_FFFF_FFFF
                db.session.execute(text("SELECT pg_advisory_xact_lock(:id)"), {"id": lock_id})
            else:
                # Take SQLite's database write lock before reading the streak.
                db.session.execute(text("UPDATE users SET id=id WHERE id=:id"), {"id": user_id})
            state = UserFetchFailureState.query.filter_by(user_id=user_id).populate_existing().with_for_update().first()
            if state is None:
                state = UserFetchFailureState(user_id=user_id, consecutive_failures=0)
                db.session.add(state)
            if normalized == "success":
                state.consecutive_failures = 0
                state.last_failure_at = None
                state.last_alert_at = None
                db.session.commit()
                return None
            state.consecutive_failures += 1
            state.last_failure_at = now
            event = None
            if alerts_enabled and state.consecutive_failures >= 3 and state.last_alert_at is None:
                db.session.refresh(user)
                recipients, owner_name = resolve_alert_recipients(user)
                state.last_alert_at = now
                event = FetchFailureAlertEvent(user_id, now, user.username,
                    (user.display_name or user.note or user.username)[:120],
                    email_config.email_address, state.consecutive_failures, normalized,
                    owner_name=owner_name, event_id=str(uuid.uuid4()), reason_code=reason_code)
                payload = asdict(event)
                payload["claimed_at"] = now.isoformat()
                for recipient in recipients:
                    db.session.add(FetchAlertDelivery(event_id=event.event_id, recipient=recipient,
                        payload=json.dumps(payload, ensure_ascii=False), next_attempt_at=next_alert_send_at(now)))
                    _audit(f"告警 {event.event_id} 用户 {user.username} 接收方 {recipient} 已入队")
                if not recipients:
                    _audit(f"告警 {event.event_id} 无有效接收邮箱", "error")
            db.session.commit()
            return event
        except Exception:
            db.session.rollback()
            raise


def deliver_pending_alerts(*, now: datetime | None = None, sender=None, limit: int = 50) -> int:
    """Successful recipients are never retried; failed recipients retry up to 3 times."""
    fixed_time = now is not None
    now = now or datetime.utcnow()
    if fixed_time and next_alert_send_at(now) > now:
        return 0
    sender = sender or send_email_message
    delivered = 0
    with _delivery_lock:
        eligible = (FetchAlertDelivery.attempts < 3) & or_(
            FetchAlertDelivery.status.in_(["pending", "failed"]),
            (FetchAlertDelivery.status == "sending") & (FetchAlertDelivery.claimed_at < now - timedelta(minutes=5)),
        )
        due = FetchAlertDelivery.next_attempt_at <= now
        if not fixed_time:
            due = due | ((FetchAlertDelivery.status == "pending") & (FetchAlertDelivery.attempts == 0))
        ids = [row.id for row in FetchAlertDelivery.query.filter(eligible, due).order_by(FetchAlertDelivery.id).limit(limit).all()]
        db.session.rollback()
        for delivery_id in ids:
            claimed_at = now if fixed_time else datetime.utcnow()
            if fixed_time and next_alert_send_at(claimed_at) > claimed_at:
                break
            token = str(uuid.uuid4())
            claimed = FetchAlertDelivery.query.filter(FetchAlertDelivery.id == delivery_id,
                eligible, due).update({
                    FetchAlertDelivery.status: "sending", FetchAlertDelivery.claimed_at: claimed_at,
                    FetchAlertDelivery.claim_token: token,
                    FetchAlertDelivery.attempts: FetchAlertDelivery.attempts + 1,
                }, synchronize_session=False)
            db.session.commit()
            if not claimed:
                continue
            delivery = db.session.get(FetchAlertDelivery, delivery_id)
            recipient, raw_payload, event_id = delivery.recipient, delivery.payload, delivery.event_id
            db.session.rollback()
            error_code = None
            try:
                config = alert_config_from_env(recipients=(recipient,))
                payload = json.loads(raw_payload)
                payload["claimed_at"] = datetime.fromisoformat(payload["claimed_at"])
                sender(build_fetch_failure_message(config, FetchFailureAlertEvent(**payload)), config)
            except Exception as exc:
                error_code = type(exc).__name__[:80]
            finished_at = now if fixed_time else datetime.utcnow()
            values = {
                FetchAlertDelivery.status: "failed" if error_code else "sent",
                FetchAlertDelivery.last_error: error_code,
                FetchAlertDelivery.sent_at: None if error_code else finished_at,
                FetchAlertDelivery.next_attempt_at: next_alert_send_at(finished_at + timedelta(minutes=5)),
            }
            updated = FetchAlertDelivery.query.filter_by(id=delivery_id, claim_token=token).update(values, synchronize_session=False)
            if updated:
                _audit(f"告警 {event_id} 接收方 {recipient}：" + (f"发送失败（{error_code}）" if error_code else "SMTP 已接受"), "error" if error_code else "success")
                delivered += int(error_code is None)
            db.session.commit()
    return delivered
