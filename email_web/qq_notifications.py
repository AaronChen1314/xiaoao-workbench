"""PostgreSQL-backed QQ notifications; no timers or chat sessions own a job.

An invocation marker is committed before contacting OpenClaw.  If the process
dies beyond that marker, recovery holds the delivery as unknown and queues an
email fallback rather than blindly replaying a potentially accepted QQ send.
Platform acceptance (a concrete message id) is recorded separately from human
receipt; real QQ account tests are still required by the deployment checklist.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import select
import socket
import ssl
import struct
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import and_, func, or_, text, tuple_
from sqlalchemy.exc import IntegrityError
from shared_io import Lease


def enabled() -> bool:
    return bool(current_app.config.get("QQ_ASSISTANT_ENABLED", False))


def _snapshot(booking, event, *, removed=False):
    return {"title": booking.title, "start": booking.start_time.isoformat(),
            "end": booking.end_time.isoformat(), "code": booking.provider_meeting_code,
            "url": booking.provider_join_url, "original_event": event,
            "removed_participant": removed, "revision": booking.revision}


def _message(data):
    start = datetime.fromisoformat(data["start"]) + timedelta(hours=8)
    end = datetime.fromisoformat(data["end"]) + timedelta(hours=8)
    event = data["original_event"]
    labels = {"booking_confirmed": "腾讯会议预约成功", "booking_changed": "腾讯会议预约已变更",
              "booking_cancelled": "腾讯会议预约已取消", "meeting_reminder": "腾讯会议即将开始"}
    lines = [labels.get(event, "腾讯会议通知"), f"主题：{data['title']}",
             f"时间（北京时间）：{start:%Y-%m-%d %H:%M} 至 {end:%Y-%m-%d %H:%M}"]
    if data.get("removed_participant"):
        lines.append("你的参会邀请已移除，请以新的参会安排为准。")
    else:
        lines.append(f"会议号：{data.get('code') or '尚未生成'}")
        if data.get("url"):
            lines.append(f"入会链接：{data['url']}")
    if event == "booking_cancelled": lines.append("该预约已取消，请勿按原安排参会。")
    if event == "meeting_reminder": lines.append("请按以上时间参会。")
    return "\n".join(lines)


def _key(account_id, openid, email):
    identity = [account_id, "qq", openid] if openid else ["email", email.casefold()]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _targets(booking):
    from models import QQUserBinding
    from meeting_notifications import _recipient
    targets = {}
    users = [booking.user] + [item.user for item in booking.recipients if item.user]
    for user in users:
        if not user or not user.is_active: continue
        email = _recipient(user)
        bindings = QQUserBinding.query.filter_by(user_id=user.id, status="active").all()
        if bindings:
            for binding in bindings:
                key = _key(binding.account_id, binding.qq_openid, email)
                targets[key] = {"account_id": binding.account_id, "target_openid": binding.qq_openid,
                                "user_id": user.id, "contact_id": None, "fallback_email": email or None}
        elif email:
            targets[_key("default", "", email)] = {"account_id": "default", "target_openid": "",
                "user_id": user.id, "contact_id": None, "fallback_email": email}
    for link in booking.contact_links:
        contact = link.contact
        if not contact or not contact.is_active: continue
        account_id = getattr(contact, "account_id", None) or "default"
        openid, email = contact.qq_openid or "", (contact.email or "").strip()
        linked = [value for value in targets.values() if contact.user_id and value["user_id"] == contact.user_id]
        if not openid and linked:
            for value in linked:
                value["contact_id"] = contact.id
                if email: value["fallback_email"] = email
            continue
        if not openid and not email: continue
        key = _key(account_id, openid, email)
        existing = targets.get(key, {})
        targets[key] = {"account_id": account_id, "target_openid": openid,
                        "user_id": contact.user_id or existing.get("user_id"), "contact_id": contact.id,
                        "fallback_email": email or existing.get("fallback_email")}
    return targets


def supersede(booking_id, *, commit=True):
    """Invalidate pending QQ/reminder fallback rows in the caller's transaction."""
    from models import QQNotificationDelivery, MeetingNotification, db
    rows = QQNotificationDelivery.query.filter_by(booking_id=booking_id).filter(
        QQNotificationDelivery.event == "meeting_reminder",
        QQNotificationDelivery.status.in_(["pending", "retry", "paused", "email_fallback", "failed", "delivery_unknown"])).all()
    for row in rows:
        row.status = "superseded"
        if row.fallback_notification_id:
            mail = db.session.get(MeetingNotification, row.fallback_notification_id)
            if mail and mail.status in {"pending", "retry"}: mail.status = "superseded"
    if commit: db.session.commit()
    return len(rows)


def _notify_notifications_lane():
    try:
        from pg_notify import notify_lane
        notify_lane("notifications")
    except Exception:
        pass


def enqueue(booking, event, *, scheduled_at=None, commit=True, existing_keys=None):
    """Insert immutable recipient jobs, optionally in the booking transaction."""
    from models import QQNotificationDelivery, db
    if not enabled() or not booking: return 0
    if event not in {"booking_confirmed", "booking_changed", "booking_cancelled", "meeting_reminder"}:
        raise ValueError("Unsupported QQ notification event")
    is_scheduled = scheduled_at is not None
    scheduled_at = scheduled_at or datetime.utcnow()
    targets = _targets(booking)
    active_keys = set(targets)
    # Previously invited people receive an explicit withdrawal after changes.
    # Do not carry removed attendees into the new reminder target list.
    if event == "booking_changed":
        old_rows = QQNotificationDelivery.query.filter(
            QQNotificationDelivery.booking_id == booking.id,
            QQNotificationDelivery.revision == booking.revision - 1,
            QQNotificationDelivery.event.in_(["booking_confirmed", "booking_changed"])).order_by(QQNotificationDelivery.revision.desc()).all()
        for old in old_rows:
            if json.loads(old.snapshot_json).get("removed_participant"):
                continue
            if old.recipient_key not in targets:
                targets[old.recipient_key] = {"account_id": old.account_id, "target_openid": old.target_openid,
                    "user_id": old.user_id, "contact_id": old.contact_id, "fallback_email": old.fallback_email}
    if event in {"booking_changed", "booking_cancelled", "meeting_reminder"}:
        stale = QQNotificationDelivery.query.filter(QQNotificationDelivery.booking_id == booking.id,
            QQNotificationDelivery.revision != booking.revision,
            QQNotificationDelivery.status.in_(["pending", "retry", "paused"])).all()
        for old in stale: old.status = "superseded"
        # Fallback email is a separate transport job, but it carries the same
        # revision. Retire its stale reminder at this mutation boundary too.
        old_reminders = QQNotificationDelivery.query.filter(QQNotificationDelivery.booking_id == booking.id,
            QQNotificationDelivery.revision != booking.revision, QQNotificationDelivery.event == "meeting_reminder").all()
        from models import MeetingNotification
        for old in old_reminders:
            if old.fallback_notification_id:
                mail = db.session.get(MeetingNotification, old.fallback_notification_id)
                if mail and mail.status in {"pending", "retry"}: mail.status = "superseded"
    if existing_keys is None and targets:
        existing_keys = {
            (booking.id, rk, event, booking.revision)
            for rk, in db.session.query(QQNotificationDelivery.recipient_key).filter(
                QQNotificationDelivery.booking_id == booking.id,
                QQNotificationDelivery.event == event,
                QQNotificationDelivery.revision == booking.revision,
                QQNotificationDelivery.recipient_key.in_(list(targets.keys())),
            ).all()
        }
    elif existing_keys is None:
        existing_keys = set()
    count = 0
    for recipient_key, target in targets.items():
        dedup_key = (booking.id, recipient_key, event, booking.revision)
        if dedup_key in existing_keys:
            continue
        from models import SecretaryPreference
        pref = db.session.get(SecretaryPreference, target['user_id'],populate_existing=True) if target.get('user_id') else None
        target_at, target_status = scheduled_at, 'pending'
        if event == 'meeting_reminder':
            minutes = pref.meeting_reminder_minutes if pref else 10
            if is_scheduled: target_at = max(datetime.utcnow(), booking.start_time-timedelta(minutes=minutes))
            if pref and not pref.meeting_reminders_enabled: target_status = 'paused'
        data = _snapshot(booking, event, removed=event == "booking_changed" and recipient_key not in active_keys)
        row = QQNotificationDelivery(booking_id=booking.id, recipient_key=recipient_key, event=event,
            revision=booking.revision, scheduled_at=target_at, status=target_status, snapshot_json=json.dumps(data, ensure_ascii=False), **target)
        try:
            with db.session.begin_nested():
                db.session.add(row); db.session.flush()
            existing_keys.add(dedup_key)
            count += 1
        except IntegrityError:
            existing_keys.add(dedup_key)
    if commit: db.session.commit()
    wake_worker()
    if commit and count > 0:
        _notify_notifications_lane()
    return count


def enqueue_confirmation(booking, *, commit=True):
    return enqueue(booking, "booking_confirmed", commit=commit)


def schedule_reminders(booking, *, commit=True):
    if booking.status != "confirmed" or not booking.provider_meeting_code or booking.start_time <= datetime.utcnow(): return 0
    return enqueue(booking, "meeting_reminder", scheduled_at=max(datetime.utcnow(), booking.start_time - timedelta(minutes=10)), commit=commit)


def _queue_email_fallback(row):
    from models import MeetingNotification, SecretaryPreference, db
    pref = db.session.get(SecretaryPreference, row.user_id) if row.user_id else None
    if pref and not pref.email_enabled: return False
    if row.fallback_notification_id or row.fallback_queued_at: return False
    if not row.fallback_email:
        return False
    # The outbox id makes this deterministic across crashes, unlike random events.
    event = f"qq_fallback_{row.id}"
    data = json.loads(row.snapshot_json)
    data["fallback_email"] = row.fallback_email
    data["qq_delivery_id"] = row.id
    mail = MeetingNotification.query.filter_by(booking_id=row.booking_id,
        user_id=row.user_id or row.booking.user_id, event=event, revision=row.revision, channel="email").first()
    if mail is None:
        mail = MeetingNotification(booking_id=row.booking_id, user_id=row.user_id or row.booking.user_id,
            event=event, revision=row.revision, channel="email", scheduled_at=datetime.utcnow(),
            snapshot_json=json.dumps(data, ensure_ascii=False))
        db.session.add(mail); db.session.flush()
    row.fallback_notification_id, row.fallback_queued_at = mail.id, datetime.utcnow()
    return True


@dataclass(frozen=True)
class DeliveryResult:
    accepted: bool = False
    message_id: str | None = None
    error_code: str | None = None
    retryable: bool = False
    unknown: bool = False


def _parse_openclaw_result(payload, returncode=0, expected_key=None):
    """Accept our bridge's authenticated one-shot send result, never an echo."""
    try: data = json.loads(payload)
    except (TypeError, ValueError): return DeliveryResult(error_code="QQ_RESULT_INVALID", unknown=True)
    if not isinstance(data, dict): return DeliveryResult(error_code="QQ_RESULT_INVALID", unknown=True)
    if data.get("dryRun") is True: return DeliveryResult(error_code="QQ_DRY_RUN", unknown=False)
    if data.get("ok") is False or data.get("error") or data.get("success") is False:
        # Only our bridge can explicitly prove it stopped before adapter I/O.
        # Generic CLI/Gateway errors do not carry this proof.
        safe_errors = {"INVALID_DELIVERY_REQUEST", "DELIVERY_EXPIRED", "QQ_ADAPTER_UNAVAILABLE"}
        if data.get("attempted") is False and isinstance(data.get("error"), str) and data["error"] in safe_errors:
            return DeliveryResult(error_code=data["error"], retryable=data["error"] == "QQ_ADAPTER_UNAVAILABLE")
        # Generic CLI error envelopes can discard the transport's dispatch
        # boundary. Do not assume the QQ platform rejected an error after the
        # command started; a partial send or queued gateway retry may exist.
        error = data.get("error") if isinstance(data.get("error"), dict) else {}
        details = error.get("details") if isinstance(error.get("details"), dict) else {}
        code = "QQ_GATEWAY_QUEUED" if details.get("code") == "OUTBOUND_DELIVERY_QUEUED" else "QQ_GATEWAY_ERROR"
        return DeliveryResult(error_code=code, unknown=True)
    if returncode != 0: return DeliveryResult(error_code="QQ_RESULT_UNKNOWN", unknown=True)
    message_id = data.get("messageId")
    # qq.meeting.send is registered by this project's OpenClaw bridge. It
    # invokes the loaded official QQ adapter directly, with no second queue.
    if (data.get("ok") is not True or not expected_key or data.get("runId") != expected_key or data.get("channel") != "qqbot"
            or not isinstance(message_id, str) or not message_id.strip()
            or message_id.strip().lower() in {"unknown", "undefined", "null"}):
        return DeliveryResult(error_code="QQ_RESULT_UNKNOWN", unknown=True)
    return DeliveryResult(accepted=True, message_id=message_id[:255])


def _build_signed_params(row, text_body):
    expires_at = min(datetime.utcnow() + timedelta(seconds=30), row.expires_at)
    outbound_secret = (os.environ.get("OPENCLAW_MEETING_OUTBOUND_SECRET") or "").strip()
    params = {
        "to": f"qqbot:c2c:{row.target_openid}",
        "message": text_body,
        "accountId": row.account_id,
        "deliveryKey": row.idempotency_key,
        "expiresAt": expires_at.isoformat(timespec="milliseconds") + "Z",
    }
    canonical = json.dumps(params, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    params["signature"] = hmac.new(outbound_secret.encode(), canonical, hashlib.sha256).hexdigest()
    return params


def _ws_encode_frame(opcode: int, payload: bytes) -> bytes:
    mask_key = os.urandom(4)
    length = len(payload)
    header = bytearray([0x80 | (opcode & 0x0F)])
    if length < 126:
        header.append(0x80 | length)
    elif length <= 0xFFFF:
        header.append(0x80 | 126)
        header.extend(struct.pack("!H", length))
    else:
        header.append(0x80 | 127)
        header.extend(struct.pack("!Q", length))
    header.extend(mask_key)
    masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
    return bytes(header) + masked


def _ws_read_exact(sock: socket.socket, buf: bytearray, count: int) -> bytes:
    while len(buf) < count:
        chunk = sock.recv(max(4096, count - len(buf)))
        if not chunk:
            raise EOFError("WebSocket closed")
        buf.extend(chunk)
    out = bytes(buf[:count])
    del buf[:count]
    return out


def _ws_recv_message(sock: socket.socket, buf: bytearray, max_bytes: int = 1024 * 1024) -> bytes:
    fragments: list[bytes] = []
    total = 0
    while True:
        b1, b2 = _ws_read_exact(sock, buf, 2)
        fin = bool(b1 & 0x80)
        opcode = b1 & 0x0F
        masked = bool(b2 & 0x80)
        length = b2 & 0x7F
        if length == 126:
            length = struct.unpack("!H", _ws_read_exact(sock, buf, 2))[0]
        elif length == 127:
            length = struct.unpack("!Q", _ws_read_exact(sock, buf, 8))[0]
        if length > max_bytes or total + length > max_bytes:
            raise ValueError("WebSocket payload too large")
        mask_key = _ws_read_exact(sock, buf, 4) if masked else b""
        payload = _ws_read_exact(sock, buf, length) if length else b""
        if masked:
            payload = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        if opcode == 0x8:
            raise EOFError("WebSocket close frame")
        if opcode == 0x9:
            sock.sendall(_ws_encode_frame(0xA, payload))
            continue
        if opcode == 0xA:
            continue
        fragments.append(payload)
        total += len(payload)
        if fin:
            return b"".join(fragments)


def ws_rpc_call(
    ws_url: str,
    method: str,
    params: dict | None = None,
    *,
    token: str | None = None,
    timeout: float = 20.0,
    on_dispatch=None,
):
    """Perform a single loopback RFC6455 WebSocket JSON-RPC call without Node CLI forks."""
    parsed = urlsplit(ws_url)
    if parsed.scheme not in {"ws", "wss"} or not parsed.hostname:
        raise ValueError("INVALID_WS_URL")
    port = parsed.port or (443 if parsed.scheme == "wss" else 18789)
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    sock = socket.create_connection((parsed.hostname, port), timeout=timeout)
    try:
        if parsed.scheme == "wss":
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=parsed.hostname)
        sock.settimeout(timeout)

        ws_key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_header = f"{parsed.hostname}:{port}"
        headers = [
            f"GET {path} HTTP/1.1",
            f"Host: {host_header}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {ws_key}",
            "Sec-WebSocket-Version: 13",
        ]
        if token:
            headers.append(f"Authorization: Bearer {token}")
        sock.sendall(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))

        raw = bytearray()
        while b"\r\n\r\n" not in raw:
            chunk = sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket upgrade closed")
            raw.extend(chunk)
            if len(raw) > 16384:
                raise ValueError("WebSocket upgrade headers too large")
        sep = raw.index(b"\r\n\r\n")
        head_text = bytes(raw[:sep]).decode("latin-1")
        buf = bytearray(raw[sep + 4:])

        lines = head_text.split("\r\n")
        if not lines or "101" not in lines[0]:
            raise ConnectionError("WebSocket upgrade rejected")
        resp_headers = {}
        for line in lines[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                resp_headers[k.strip().lower()] = v.strip()
        expected_accept = base64.b64encode(
            hashlib.sha1((ws_key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if resp_headers.get("sec-websocket-accept") != expected_accept:
            raise ConnectionError("Invalid Sec-WebSocket-Accept")

        # Handle optional OpenClaw gateway connect.challenge handshake if emitted immediately.
        challenge_ready = bool(buf)
        if not challenge_ready:
            readable, _, _ = select.select([sock], [], [], 0.25)
            challenge_ready = bool(readable)
        if challenge_ready:
            first_raw = _ws_recv_message(sock, buf)
            first_msg = json.loads(first_raw.decode("utf-8"))
            if isinstance(first_msg, dict) and first_msg.get("type") == "event" and first_msg.get("event") == "connect.challenge":
                connect_id = str(uuid.uuid4())
                connect_params = {
                    "minProtocol": 3,
                    "maxProtocol": 4,
                    "client": {"id": "gateway-client", "version": "1.0.0", "platform": os.name, "mode": "backend"},
                    "role": "operator",
                    "scopes": ["operator.read", "operator.write"],
                }
                if token:
                    connect_params["auth"] = {"token": token}
                connect_frame = json.dumps({"type": "req", "id": connect_id, "method": "connect", "params": connect_params}, separators=(",", ":"))
                sock.sendall(_ws_encode_frame(0x1, connect_frame.encode("utf-8")))
                while True:
                    reply_raw = _ws_recv_message(sock, buf)
                    reply_msg = json.loads(reply_raw.decode("utf-8"))
                    if isinstance(reply_msg, dict) and reply_msg.get("type") == "res" and reply_msg.get("id") == connect_id:
                        if reply_msg.get("ok") is not True:
                            raise PermissionError("Gateway connect rejected")
                        break

        req_id = str(uuid.uuid4())
        req_frame = json.dumps(
            {"type": "req", "id": req_id, "method": method, "params": params or {}},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        if on_dispatch is not None:
            on_dispatch()
        sock.sendall(_ws_encode_frame(0x1, req_frame))

        while True:
            msg_bytes = _ws_recv_message(sock, buf)
            msg = json.loads(msg_bytes.decode("utf-8"))
            if isinstance(msg, dict) and msg.get("type") == "event":
                continue
            if isinstance(msg, dict) and msg.get("type") == "res" and msg.get("id") not in (None, req_id):
                continue
            return msg
    finally:
        try:
            sock.sendall(_ws_encode_frame(0x8, b""))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass


def _direct_ws_send(row, text_body):
    outbound_secret = (os.environ.get("OPENCLAW_MEETING_OUTBOUND_SECRET") or "").strip()
    if len(outbound_secret) < 32:
        return DeliveryResult(error_code="QQ_OUTBOUND_SECRET_MISSING", retryable=True)
    ws_url = (os.environ.get("OPENCLAW_GATEWAY_WS_URL") or "ws://127.0.0.1:18789").strip()
    token = (os.environ.get("OPENCLAW_GATEWAY_TOKEN") or "").strip() or None
    params = _build_signed_params(row, text_body)
    dispatched = False

    def mark_dispatched():
        nonlocal dispatched
        dispatched = True

    try:
        response = ws_rpc_call(ws_url, "qq.meeting.send", params, token=token, timeout=20.0, on_dispatch=mark_dispatched)
    except (TimeoutError, socket.timeout):
        return DeliveryResult(error_code="QQ_SEND_TIMEOUT", unknown=True) if dispatched else DeliveryResult(error_code="QQ_GATEWAY_UNAVAILABLE", retryable=True)
    except (OSError, ConnectionError, PermissionError, EOFError, ValueError):
        return DeliveryResult(error_code="QQ_DELIVERY_UNKNOWN", unknown=True) if dispatched else DeliveryResult(error_code="QQ_GATEWAY_UNAVAILABLE", retryable=True)

    if not isinstance(response, dict):
        return DeliveryResult(error_code="QQ_RESULT_INVALID", unknown=True)
    if response.get("type") == "res":
        if response.get("ok") is True and isinstance(response.get("payload"), dict):
            return _parse_openclaw_result(json.dumps(response["payload"], ensure_ascii=False), 0, row.idempotency_key)
        payload = response.get("payload") if isinstance(response.get("payload"), dict) else {}
        envelope = {
            "ok": False,
            "error": response.get("error"),
            "attempted": response.get("attempted") if "attempted" in response else payload.get("attempted"),
        }
        return _parse_openclaw_result(json.dumps(envelope, ensure_ascii=False), 1, row.idempotency_key)
    if isinstance(response.get("result"), dict):
        return _parse_openclaw_result(json.dumps(response["result"], ensure_ascii=False), 0, row.idempotency_key)
    return _parse_openclaw_result(json.dumps(response, ensure_ascii=False), 0, row.idempotency_key)


def _direct_ws_send_enabled() -> bool:
    return os.environ.get("QQ_DIRECT_WS_SEND", "false").strip().lower() in {"1", "true", "yes"}


def default_sender():
    return _direct_ws_send if _direct_ws_send_enabled() else _openclaw_send


def _openclaw_send(row, text):
    executable = (os.environ.get("OPENCLAW_BIN") or "openclaw").strip()
    outbound_secret = (os.environ.get("OPENCLAW_MEETING_OUTBOUND_SECRET") or "").strip()
    if len(outbound_secret) < 32:
        return DeliveryResult(error_code="QQ_OUTBOUND_SECRET_MISSING", retryable=True)
    # Core generic `send` owns another durable queue with no public expiration
    # or cancellation API. Our bridge invokes the official loaded QQ adapter
    # once, so PostgreSQL remains the only owner of revisions and reminders.
    params = _build_signed_params(row, text)
    args = [executable, "gateway", "call", "qq.meeting.send", "--params", json.dumps(params, ensure_ascii=False, separators=(",", ":")),
            "--json", "--timeout", "20000"]
    try:
        completed = subprocess.run(args, capture_output=True, text=True, timeout=30, check=False, shell=False)
    except OSError:
        return DeliveryResult(error_code="OPENCLAW_UNAVAILABLE", retryable=True)
    except subprocess.TimeoutExpired:
        return DeliveryResult(error_code="QQ_SEND_TIMEOUT", unknown=True)
    if len(completed.stdout or "") > 256 * 1024:
        return DeliveryResult(error_code="QQ_RESULT_TOO_LARGE", unknown=True)
    if completed.returncode != 0 and not (completed.stdout or "").strip():
        stderr_lower = (completed.stderr or "").lower()
        if "econnrefused" in stderr_lower or "gateway not running" in stderr_lower:
            return DeliveryResult(error_code="QQ_GATEWAY_UNAVAILABLE", retryable=True)
    return _parse_openclaw_result(completed.stdout, completed.returncode, row.idempotency_key)


def _admit_account_send(row, now):
    """Database-visible pacing across independent workers, not a memory timer."""
    from models import QQNotificationDelivery, db
    try: seconds = max(0, min(60, float(os.environ.get("QQ_NOTIFICATION_MIN_INTERVAL_SECONDS", "1"))))
    except (ValueError, OverflowError): seconds = 1
    if seconds == 0: return True
    if db.engine.dialect.name == "postgresql":
        digest = hashlib.sha256(row.account_id.encode()).digest()
        lock_id = int.from_bytes(digest[:8], "big", signed=True)
        db.session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
    recent = db.session.query(QQNotificationDelivery.id).filter(
        QQNotificationDelivery.account_id == row.account_id,
        QQNotificationDelivery.id != row.id,
        QQNotificationDelivery.invocation_started_at > now - timedelta(seconds=seconds)).first()
    return recent is None


def _obsolete(row, now):
    booking = row.booking
    if not booking: return True
    if row.event == "booking_cancelled": return booking.status != "cancelled"
    if row.revision != booking.revision: return True
    if booking.status != "confirmed": return True
    return booking.start_time <= now if row.event == "meeting_reminder" else booking.end_time <= now


def _target_revoked(row):
    from models import QQUserBinding, User, db
    if row.user_id:
        user = db.session.get(User, row.user_id)
        if user and not user.is_active: return True
    binding = QQUserBinding.query.filter_by(account_id=row.account_id, qq_openid=row.target_openid).first()
    return bool(binding and binding.status != "active")


_MEETING_ROUTE_TITLES = {
    "booking_confirmed": "腾讯会议预约成功",
    "booking_changed": "腾讯会议预约已变更",
    "booking_cancelled": "腾讯会议预约已取消",
    "meeting_reminder": "腾讯会议即将开始",
}


def _route_meeting_notification(user_id, booking_id, event, revision, snapshot_json, *, qq_sent=False, qq_failed=False):
    if not user_id:
        return
    try:
        import notification_router
        data = json.loads(snapshot_json) if snapshot_json else {}
        body = _message(data) if data else _MEETING_ROUTE_TITLES.get(event, "腾讯会议通知")
        title = _MEETING_ROUTE_TITLES.get(event, "腾讯会议通知")
        if data.get("title"):
            title = f"{title}：{data['title']}"[:160]
        notification_router.route_notification(
            user_id,
            event=event,
            title=title,
            body=body,
            delivery_key=f"qq_meeting:{booking_id}:{user_id}:{event}:{revision}",
            url="/assistant",
            qq_sent=qq_sent,
            qq_failed=qq_failed,
            commit=True,
        )
    except Exception:
        pass


def recover_stale(now=None, lease_seconds=120):
    from models import QQNotificationDelivery, db
    now = now or datetime.utcnow()
    from secretary_preferences import reconsider_deferred
    reconsider_deferred(QQNotificationDelivery,now)
    rows = QQNotificationDelivery.query.filter(QQNotificationDelivery.status == "sending",
        or_(QQNotificationDelivery.claimed_at < now - timedelta(seconds=lease_seconds),
            QQNotificationDelivery.claimed_at.is_(None))).with_for_update(skip_locked=True).all()
    unknown_routes = []
    for row in rows:
        if _obsolete(row, now):
            row.status = "superseded"
        elif row.invocation_started_at is None:
            row.status, row.error_code = "retry", "QQ_CLAIM_RECOVERED"
            row.scheduled_at = now
        else:
            row.status, row.error_code = "delivery_unknown", "QQ_DELIVERY_UNKNOWN"
            _queue_email_fallback(row)
            if row.user_id:
                unknown_routes.append((row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json))
        row.claim_token = None
    db.session.commit()
    if any(row.fallback_notification_id for row in rows):
        from meeting_notifications import wake_mailer
        wake_mailer()
    for uid, bid, ev, rev, sjson in unknown_routes:
        _route_meeting_notification(uid, bid, ev, rev, sjson, qq_sent=False, qq_failed=True)
    return len(rows)


def reconcile_outbox(now=None):
    """Repair jobs for active meetings and recent cancellations without duplicate rollbacks."""
    from models import MeetingBooking, QQActionRequest, QQNotificationDelivery, db
    if not enabled(): return 0
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    # Repair QQ-created bookings, plus any booking which already entered the QQ
    # notification center. Cancelled bookings are bounded to a 24h window.
    owned = or_(MeetingBooking.request_id.like("qq-%"),
        QQActionRequest.query.filter(QQActionRequest.booking_id == MeetingBooking.id).exists(),
        QQNotificationDelivery.query.filter(QQNotificationDelivery.booking_id == MeetingBooking.id).exists())
    rows = MeetingBooking.query.filter(owned, or_(
        (MeetingBooking.status == "confirmed") & (MeetingBooking.end_time > now),
        (MeetingBooking.status == "cancelled") & or_(MeetingBooking.updated_at >= cutoff, MeetingBooking.end_time >= cutoff),
    )).order_by(MeetingBooking.id).all()
    if not rows:
        return 0
    booking_ids = [booking.id for booking in rows]
    existing_keys = set(
        db.session.query(
            QQNotificationDelivery.booking_id,
            QQNotificationDelivery.recipient_key,
            QQNotificationDelivery.event,
            QQNotificationDelivery.revision,
        ).filter(QQNotificationDelivery.booking_id.in_(booking_ids)).all()
    )
    count = 0
    for booking in rows:
        event = "booking_cancelled" if booking.status == "cancelled" else ("booking_confirmed" if booking.revision == 1 else "booking_changed")
        count += enqueue(booking, event, commit=False, existing_keys=existing_keys)
        if booking.status == "confirmed":
            count += enqueue(booking, "meeting_reminder", scheduled_at=max(now, booking.start_time - timedelta(minutes=10)), commit=False, existing_keys=existing_keys) if (booking.provider_meeting_code and booking.start_time > now) else 0
    db.session.commit()
    if count > 0:
        wake_worker()
        _notify_notifications_lane()
    return count


def _account_min_interval_seconds() -> float:
    try:
        return max(0.0, min(60.0, float(os.environ.get("QQ_NOTIFICATION_MIN_INTERVAL_SECONDS", "1"))))
    except (ValueError, OverflowError):
        return 1.0


def send_due(limit=20, sender=None, now=None):
    from models import QQNotificationDelivery, SecretaryPreference, db
    if not enabled(): return 0
    from runtime_controls import notifications_paused
    if notifications_paused(): return 0
    now = now or datetime.utcnow()
    from secretary_preferences import deferred_condition
    has_due = and_(QQNotificationDelivery.status.in_(["pending", "retry"]), QQNotificationDelivery.scheduled_at <= now)
    has_stale = and_(
        QQNotificationDelivery.status == "sending",
        or_(QQNotificationDelivery.claimed_at < now - timedelta(seconds=120), QQNotificationDelivery.claimed_at.is_(None)),
    )
    if not db.session.query(QQNotificationDelivery.id).filter(
        or_(has_due, has_stale, deferred_condition(QQNotificationDelivery))
    ).first():
        db.session.rollback()
        return 0
    with Lease('notification') as lease:
        if not lease.acquired:
            return 0
        sender = sender or default_sender()
        recover_stale(now)
        sent = 0
        deadline = time.monotonic() + 20
        ids = [value for value, in db.session.query(QQNotificationDelivery.id).filter(
            QQNotificationDelivery.status.in_(["pending", "retry"]), QQNotificationDelivery.scheduled_at <= now
        ).order_by(QQNotificationDelivery.scheduled_at, QQNotificationDelivery.id).with_for_update(skip_locked=True).limit(limit).all()]
        for row_id in ids:
            if time.monotonic() >= deadline: break
            from worker_health import progress
            progress('qq')
            row = QQNotificationDelivery.query.filter_by(id=row_id).populate_existing().with_for_update(skip_locked=True).first()
            if not row or row.status not in {"pending", "retry"} or row.scheduled_at > now:
                db.session.rollback(); continue
            if _obsolete(row, now):
                row.status = "superseded"; db.session.commit(); continue
            pref = db.session.get(SecretaryPreference, row.user_id, populate_existing=True) if row.user_id else None
            if pref and row.event == 'meeting_reminder' and not pref.meeting_reminders_enabled:
                row.status = 'paused'; db.session.commit(); continue
            if pref and not pref.qq_enabled:
                r_meta = (row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json)
                row.status, row.error_code = 'email_fallback', 'QQ_DISABLED_BY_USER'
                _queue_email_fallback(row); db.session.commit()
                _route_meeting_notification(*r_meta, qq_sent=False, qq_failed=False); continue
            if row.target_openid and _target_revoked(row):
                r_meta = (row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json)
                row.status, row.error_code = "failed", "QQ_BINDING_REVOKED"
                _queue_email_fallback(row); db.session.commit()
                from meeting_notifications import wake_mailer
                wake_mailer()
                _route_meeting_notification(*r_meta, qq_sent=False, qq_failed=True); continue
            if not row.target_openid:
                r_meta = (row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json)
                row.status = "email_fallback"
                row.error_code = "QQ_TARGET_UNAVAILABLE"
                _queue_email_fallback(row); db.session.commit()
                from meeting_notifications import wake_mailer
                wake_mailer()
                _route_meeting_notification(*r_meta, qq_sent=False, qq_failed=False); continue
            token = str(uuid.uuid4())
            changed = QQNotificationDelivery.query.filter_by(id=row_id, status=row.status).update({
                "status": "sending", "claimed_at": now, "claim_token": token,
                "invocation_started_at": None, "attempts": row.attempts + 1}, synchronize_session=False)
            db.session.commit()
            if changed != 1: continue
            row = QQNotificationDelivery.query.filter_by(id=row_id, claim_token=token, status="sending").populate_existing().with_for_update(skip_locked=True).first()
            if not row: db.session.rollback(); continue
            if _obsolete(row, datetime.utcnow()):
                row.status, row.claim_token = "superseded", None; db.session.commit(); continue
            if notifications_paused():
                row.status, row.claim_token = 'retry', None
                row.scheduled_at = datetime.utcnow() + timedelta(seconds=30); row.attempts = max(0, row.attempts - 1)
                db.session.commit(); break
            if not _admit_account_send(row, datetime.utcnow()):
                interval = _account_min_interval_seconds()
                latest_inv = db.session.query(func.max(QQNotificationDelivery.invocation_started_at)).filter(
                    QQNotificationDelivery.account_id == row.account_id,
                    QQNotificationDelivery.id != row.id,
                ).scalar()
                remaining = (latest_inv + timedelta(seconds=interval) - datetime.utcnow()).total_seconds() if latest_inv else 0.0
                admitted = False
                if 0 < remaining <= 1.05 and time.monotonic() + remaining < deadline:
                    db.session.commit()
                    time.sleep(min(1.0, max(0.01, remaining)))
                    progress('qq')
                    row = QQNotificationDelivery.query.filter_by(id=row_id, claim_token=token, status="sending").populate_existing().with_for_update(skip_locked=True).first()
                    if not row:
                        db.session.rollback(); continue
                    admitted = _admit_account_send(row, datetime.utcnow())
                if not admitted:
                    row.status, row.claim_token = "retry", None
                    row.attempts = max(0, row.attempts - 1)
                    row.scheduled_at = datetime.utcnow() + timedelta(seconds=max(1, int(math.ceil(interval))))
                    db.session.commit(); continue
            # A preference write can commit after the initial selection/claim.
            # Recheck immediately before crossing the physical send boundary.
            pref = db.session.get(SecretaryPreference, row.user_id, populate_existing=True) if row.user_id else None
            if pref and row.event == 'meeting_reminder':
                due = row.booking.start_time - timedelta(minutes=pref.meeting_reminder_minutes)
                if not pref.meeting_reminders_enabled or due > datetime.utcnow():
                    row.status = 'pending' if pref.meeting_reminders_enabled else 'paused'
                    row.scheduled_at = max(datetime.utcnow(), due)
                    row.claim_token = None; row.attempts = max(0, row.attempts - 1)
                    db.session.commit(); continue
            if pref and row.event == 'meeting_reminder':
                from secretary_preferences import delivery_after
                gate_now = datetime.utcnow(); postponed = delivery_after(pref, gate_now, 'meeting_reminder')
                if postponed > gate_now:
                    row.status = 'pending'; row.claim_token = None; row.scheduled_at = postponed; row.error_code = 'PREFERENCE_DEFERRED'; row.claimed_at = gate_now
                    row.attempts = max(0, row.attempts - 1); db.session.commit(); continue
            if pref and not pref.qq_enabled:
                r_meta = (row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json)
                row.status, row.error_code, row.claim_token = 'email_fallback', 'QQ_DISABLED_BY_USER', None
                row.attempts = max(0, row.attempts - 1)
                _queue_email_fallback(row); db.session.commit()
                _route_meeting_notification(*r_meta, qq_sent=False, qq_failed=False); continue
            # Freeze everything required for I/O before committing the invocation
            # boundary; do not lazily reload ORM state while the network is open.
            delivery_key = hashlib.sha256(json.dumps(["qq-meeting-delivery-v1", row.booking.request_id,
                row.recipient_key, row.event, row.revision], separators=(",", ":")).encode()).hexdigest()
            send_target = SimpleNamespace(id=row.id, account_id=row.account_id, target_openid=row.target_openid,
                                          idempotency_key=delivery_key,
                                          expires_at=row.booking.start_time if row.event == "meeting_reminder" else datetime.utcnow() + timedelta(seconds=30))
            send_text = _message(json.loads(row.snapshot_json))
            row.invocation_started_at = datetime.utcnow()
            db.session.commit()
            try:
                result = sender(send_target, send_text)
                if not isinstance(result, DeliveryResult):
                    raise TypeError("QQ sender must return DeliveryResult")
            except Exception:
                result = DeliveryResult(error_code="QQ_DELIVERY_UNKNOWN", unknown=True)
            # A stale process must never overwrite another worker's completion.
            row = QQNotificationDelivery.query.filter_by(id=row_id, claim_token=token, status="sending").populate_existing().with_for_update().first()
            if not row: db.session.rollback(); continue
            if result.accepted and result.message_id:
                row.status, row.sent_at, row.error_code = "sent", datetime.utcnow(), None
                row.provider_message_id = result.message_id; sent += 1
            else:
                row.error_code = result.error_code or "QQ_SEND_FAILED"
                row.status = "delivery_unknown" if result.unknown else ("retry" if result.retryable and row.attempts < 3 else "failed")
                row.scheduled_at = datetime.utcnow() + timedelta(seconds=min(300, 15 * row.attempts))
                if row.status != "retry": _queue_email_fallback(row)
            route_meta = (row.user_id, row.booking_id, row.event, row.revision, row.snapshot_json, row.status)
            has_fallback = bool(row.fallback_notification_id)
            row.claim_token = None
            db.session.commit()
            if has_fallback:
                from meeting_notifications import wake_mailer
                wake_mailer()
                _notify_notifications_lane()
            if route_meta[5] in {"sent", "failed", "delivery_unknown"}:
                _route_meeting_notification(
                    route_meta[0],
                    route_meta[1],
                    route_meta[2],
                    route_meta[3],
                    route_meta[4],
                    qq_sent=(route_meta[5] == "sent"),
                    qq_failed=(route_meta[5] != "sent"),
                )
        return sent


_wake = threading.Event()
_started = False
_lock = threading.Lock()


def wake_worker():
    _wake.set()


def start_worker(app):
    global _started
    with _lock:
        if _started or not app.config.get("QQ_ASSISTANT_ENABLED"): return
        _started = True
    def loop():
        import time
        next_repair = 0
        while True:
            from worker_health import progress
            progress('qq')
            _wake.clear()
            try:
                with app.app_context():
                    if time.monotonic() >= next_repair:
                        reconcile_outbox(); next_repair = time.monotonic() + 60
                    send_due()
                    from models import db
                    db.session.remove()
            except Exception:
                app.logger.warning("qq_notification_cycle_failed")
            try: delay = max(1, min(60, float(os.environ.get("QQ_NOTIFICATION_POLL_SECONDS", "5"))))
            except (ValueError, OverflowError): delay = 5
            progress('qq', delay)
            _wake.wait(delay)
    threading.Thread(target=loop, name="qq-notifications", daemon=True).start()


__all__ = ["enqueue", "enqueue_confirmation", "schedule_reminders", "supersede", "send_due", "recover_stale",
           "reconcile_outbox", "start_worker", "wake_worker", "DeliveryResult", "_direct_ws_send", "ws_rpc_call", "default_sender"]
