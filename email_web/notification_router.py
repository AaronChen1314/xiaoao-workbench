"""Multi-channel notification router with zero-dependency-added RFC 8291/8292 Web Push.

Implements:
- RFC 8292 VAPID ES256 JWT signing using `cryptography` (SECP256R1).
- RFC 8291 (`aes128gcm`) Web Push payload encryption (ECDH P-256 + HKDF-SHA256 + AES-128-GCM).
- Persistent WebPushSubscription & InAppNotification management (dynamic `models` lookup).
- Idempotent multi-channel routing (`route_notification`) avoiding duplicate interruption.
"""
from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import struct
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from flask import current_app, has_app_context
from sqlalchemy.exc import IntegrityError

MAX_FAIL_COUNT = 5
MAX_ENDPOINT_LENGTH = 2048
MAX_PUSH_PLAINTEXT_BYTES = 3400
DEFAULT_VAPID_SUBJECT = "mailto:admin@localhost"
VALID_NOTIFY_CHANNELS = frozenset({"auto", "qq_first", "web_first", "all"})


class NotificationRouterError(ValueError):
    """Structured domain error for Web Push and in-app notification APIs."""

    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _models():
    import models as active_models
    return active_models


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    if not isinstance(value, str):
        raise ValueError("base64url value must be a string")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("base64url value is empty")
    padding = "=" * ((4 - len(cleaned) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(cleaned + padding)
    except Exception as exc:
        raise ValueError("invalid base64url encoding") from exc


def _user_id_of(user_or_id) -> int:
    if isinstance(user_or_id, int) and not isinstance(user_or_id, bool):
        return user_or_id
    uid = getattr(user_or_id, "id", None)
    if isinstance(uid, int) and not isinstance(uid, bool):
        return uid
    raise NotificationRouterError("INVALID_USER", "无法识别当前用户。", 400)


def _config_value(key: str, default: str = "") -> str:
    env_val = os.environ.get(key)
    if env_val is not None and str(env_val).strip():
        return str(env_val).strip()
    if has_app_context():
        app_val = current_app.config.get(key)
        if app_val is not None and str(app_val).strip():
            return str(app_val).strip()
    return default


def _web_push_flag_enabled() -> bool:
    if has_app_context() and "WEB_PUSH_ENABLED" in current_app.config:
        return bool(current_app.config.get("WEB_PUSH_ENABLED"))
    return os.environ.get("WEB_PUSH_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}


def generate_vapid_keypair() -> dict:
    """Generate a P-256 VAPID keypair in PEM and compact base64url formats."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("ascii")
    private_scalar = private_key.private_numbers().private_value.to_bytes(32, "big")
    public_bytes = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return {
        "private_key_pem": private_pem,
        "private_key": _b64url_encode(private_scalar),
        "public_key": _b64url_encode(public_bytes),
    }


def _load_vapid_private_key(raw_key: str):
    if not isinstance(raw_key, str) or not raw_key.strip():
        raise ValueError("VAPID private key is empty")
    text = raw_key.strip()
    if "-----BEGIN" in text:
        pem_text = text.replace("\\n", "\n")
        key = serialization.load_pem_private_key(pem_text.encode("utf-8"), password=None)
    else:
        raw = _b64url_decode(text)
        if len(raw) == 32:
            scalar = int.from_bytes(raw, "big")
            if scalar <= 0:
                raise ValueError("invalid P-256 private scalar")
            key = ec.derive_private_key(scalar, ec.SECP256R1())
        else:
            key = serialization.load_der_private_key(raw, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(key.curve, ec.SECP256R1):
        raise ValueError("VAPID private key must use P-256 (SECP256R1)")
    return key


def _public_key_b64url(private_key) -> str:
    pub = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    return _b64url_encode(pub)


def vapid_public_config() -> dict:
    """Return Web Push public configuration for the browser client."""
    raw_priv = _config_value("VAPID_PRIVATE_KEY", "")
    raw_pub = _config_value("VAPID_PUBLIC_KEY", "")
    configured = False
    public_key = ""
    if raw_priv:
        try:
            priv = _load_vapid_private_key(raw_priv)
            derived_pub = _public_key_b64url(priv)
            if raw_pub:
                pub_bytes = _b64url_decode(raw_pub)
                if len(pub_bytes) == 65 and pub_bytes[0] == 0x04:
                    public_key = raw_pub
                else:
                    public_key = derived_pub
            else:
                public_key = derived_pub
            configured = bool(public_key)
        except Exception:
            configured = False
            public_key = ""
    enabled = bool(_web_push_flag_enabled() and configured)
    return {
        "enabled": enabled,
        "public_key": public_key if configured else "",
        "configured": configured,
    }


def _validate_push_endpoint(endpoint: str) -> str:
    if not isinstance(endpoint, str):
        raise NotificationRouterError("INVALID_ENDPOINT", "推送端点无效。", 400)
    clean = endpoint.strip()
    if not clean or len(clean) > MAX_ENDPOINT_LENGTH or any(ord(ch) < 32 for ch in clean):
        raise NotificationRouterError("INVALID_ENDPOINT", "推送端点格式无效。", 400)
    parsed = urlsplit(clean)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise NotificationRouterError("INVALID_ENDPOINT", "推送端点必须使用有效的 HTTPS 地址。", 400)
    if parsed.username or parsed.password:
        raise NotificationRouterError("INVALID_ENDPOINT", "推送端点不能包含凭据信息。", 400)
    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".localhost"):
        raise NotificationRouterError("INVALID_ENDPOINT", "不允许使用本地回环地址作为推送端点。", 400)
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None
    if ip_obj is not None and (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        raise NotificationRouterError("INVALID_ENDPOINT", "不允许使用内网或保留 IP 作为推送端点。", 400)
    return clean


def _validate_subscription_keys(p256dh: str, auth: str) -> tuple[str, str]:
    try:
        pub_bytes = _b64url_decode(p256dh)
        if len(pub_bytes) != 65 or pub_bytes[0] != 0x04:
            raise ValueError("invalid p256dh length")
        ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), pub_bytes)
    except Exception:
        raise NotificationRouterError("INVALID_PUSH_KEY", "浏览器推送公钥 p256dh 无效。", 400) from None
    try:
        auth_bytes = _b64url_decode(auth)
        if len(auth_bytes) != 16:
            raise ValueError("invalid auth secret length")
    except Exception:
        raise NotificationRouterError("INVALID_PUSH_AUTH", "浏览器推送认证密钥 auth 无效。", 400) from None
    return p256dh.strip(), auth.strip()


def build_vapid_headers(
    endpoint: str,
    *,
    private_key: str | None = None,
    public_key: str | None = None,
    subject: str | None = None,
    ttl: int = 43200,
    now: int | None = None,
) -> dict:
    """Build RFC 8292 `Authorization: vapid t=<jwt>, k=<pub>` headers."""
    clean_endpoint = _validate_push_endpoint(endpoint)
    parsed = urlsplit(clean_endpoint)
    aud = f"{parsed.scheme.lower()}://{parsed.netloc}"

    raw_priv = private_key if private_key is not None else _config_value("VAPID_PRIVATE_KEY", "")
    priv = _load_vapid_private_key(raw_priv)
    pub_b64 = (public_key or "").strip() or _config_value("VAPID_PUBLIC_KEY", "") or _public_key_b64url(priv)
    sub = (subject or "").strip() or _config_value("VAPID_SUBJECT", DEFAULT_VAPID_SUBJECT)

    issued = int(time.time() if now is None else now)
    exp = issued + max(60, min(int(ttl), 86400))

    header_json = json.dumps({"typ": "JWT", "alg": "ES256"}, separators=(",", ":")).encode("utf-8")
    claims_json = json.dumps({"aud": aud, "exp": exp, "sub": sub}, separators=(",", ":")).encode("utf-8")
    signing_input = f"{_b64url_encode(header_json)}.{_b64url_encode(claims_json)}"

    der_sig = priv.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    jwt_token = f"{signing_input}.{_b64url_encode(raw_sig)}"
    return {"Authorization": f"vapid t={jwt_token}, k={pub_b64}"}


def encrypt_web_push_payload(
    plaintext: bytes | str,
    p256dh_b64: str,
    auth_b64: str,
    *,
    salt: bytes | None = None,
    as_private_key=None,
    record_size: int = 4096,
) -> bytes:
    """Encrypt plaintext per RFC 8291 (`aes128gcm`) and RFC 8188."""
    data = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
    ua_public_bytes = _b64url_decode(p256dh_b64)
    if len(ua_public_bytes) != 65 or ua_public_bytes[0] != 0x04:
        raise ValueError("ua public key must be 65-byte uncompressed P-256 point")
    ua_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public_bytes)

    auth_secret = _b64url_decode(auth_b64)
    if len(auth_secret) != 16:
        raise ValueError("auth secret must be 16 bytes")

    ephemeral_priv = as_private_key or ec.generate_private_key(ec.SECP256R1())
    as_public_bytes = ephemeral_priv.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )

    ecdh_secret = ephemeral_priv.exchange(ec.ECDH(), ua_public_key)
    key_info = b"WebPush: info\x00" + ua_public_bytes + as_public_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)

    used_salt = os.urandom(16) if salt is None else bytes(salt)
    if len(used_salt) != 16:
        raise ValueError("salt must be 16 bytes")

    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=used_salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=used_salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)

    padded = data + b"\x02"
    rs = max(int(record_size), len(padded) + 16)
    ciphertext = AESGCM(cek).encrypt(nonce, padded, None)
    header = used_salt + struct.pack("!I", rs) + bytes([len(as_public_bytes)]) + as_public_bytes
    return header + ciphertext


def decrypt_web_push_payload(encrypted: bytes, ua_private_key, auth_b64: str) -> bytes:
    """Decrypt an RFC 8291 (`aes128gcm`) payload (used for verification and tests)."""
    if len(encrypted) < 21:
        raise ValueError("encrypted payload too short")
    salt = encrypted[:16]
    _rs = struct.unpack("!I", encrypted[16:20])[0]
    key_id_len = encrypted[20]
    header_end = 21 + key_id_len
    if key_id_len != 65 or len(encrypted) <= header_end + 16:
        raise ValueError("invalid aes128gcm header")
    as_public_bytes = encrypted[21:header_end]
    ciphertext = encrypted[header_end:]

    as_public_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), as_public_bytes)
    ua_public_bytes = ua_private_key.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    auth_secret = _b64url_decode(auth_b64)
    ecdh_secret = ua_private_key.exchange(ec.ECDH(), as_public_key)
    key_info = b"WebPush: info\x00" + ua_public_bytes + as_public_bytes
    ikm = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=auth_secret,
        info=key_info,
    ).derive(ecdh_secret)
    cek = HKDF(
        algorithm=hashes.SHA256(),
        length=16,
        salt=salt,
        info=b"Content-Encoding: aes128gcm\x00",
    ).derive(ikm)
    nonce = HKDF(
        algorithm=hashes.SHA256(),
        length=12,
        salt=salt,
        info=b"Content-Encoding: nonce\x00",
    ).derive(ikm)
    padded = AESGCM(cek).decrypt(nonce, ciphertext, None)
    idx = len(padded) - 1
    while idx >= 0 and padded[idx] == 0:
        idx -= 1
    if idx < 0 or padded[idx] != 0x02:
        raise ValueError("missing RFC 8188 final record delimiter")
    return padded[:idx]


def _encode_push_payload(payload: dict | str | bytes) -> bytes:
    if isinstance(payload, bytes):
        raw = payload
    elif isinstance(payload, str):
        raw = payload.encode("utf-8")
    else:
        data = dict(payload)
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_PUSH_PLAINTEXT_BYTES and isinstance(data.get("body"), str):
            data["body"] = data["body"][:400] + "…"
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return raw[:MAX_PUSH_PLAINTEXT_BYTES]


def send_web_push(
    endpoint: str,
    p256dh: str,
    auth: str,
    payload: dict | str | bytes,
    *,
    ttl: int = 3600,
    timeout: tuple[float, float] = (3, 8),
) -> dict:
    """Encrypt and POST a single Web Push notification. Never raises."""
    try:
        clean_endpoint = _validate_push_endpoint(endpoint)
        plaintext = _encode_push_payload(payload)
        encrypted = encrypt_web_push_payload(plaintext, p256dh, auth)
        headers = build_vapid_headers(clean_endpoint)
        headers.update({
            "Content-Encoding": "aes128gcm",
            "Content-Type": "application/octet-stream",
            "TTL": str(max(60, min(int(ttl), 86400))),
            "Urgency": "normal",
        })
        resp = requests.post(clean_endpoint, data=encrypted, headers=headers, timeout=timeout)
        status_code = int(resp.status_code)
        if 200 <= status_code < 300:
            return {"ok": True, "status_code": status_code, "expired": False, "error": None}
        if status_code in (404, 410):
            return {"ok": False, "status_code": status_code, "expired": True, "error": f"HTTP_{status_code}"}
        return {"ok": False, "status_code": status_code, "expired": False, "error": f"HTTP_{status_code}"}
    except Exception as exc:
        return {"ok": False, "status_code": None, "expired": False, "error": type(exc).__name__}


def save_push_subscription(user, payload: dict, *, user_agent: str | None = None) -> dict:
    """Validate and persist a browser Web Push subscription for `user`."""
    m = _models()
    uid = _user_id_of(user)
    if not isinstance(payload, dict):
        raise NotificationRouterError("INVALID_PAYLOAD", "订阅数据格式无效。", 400)
    endpoint = _validate_push_endpoint(payload.get("endpoint"))
    keys = payload.get("keys") if isinstance(payload.get("keys"), dict) else {}
    p256dh_raw = keys.get("p256dh") or payload.get("p256dh") or ""
    auth_raw = keys.get("auth") or payload.get("auth") or ""
    p256dh, auth = _validate_subscription_keys(p256dh_raw, auth_raw)
    ua = (user_agent or payload.get("user_agent") or "").strip()[:255] or None

    now = _utc_now()
    existing = m.WebPushSubscription.query.filter_by(endpoint=endpoint).first()
    if existing is not None:
        if existing.user_id != uid:
            raise NotificationRouterError(
                "ENDPOINT_CONFLICT",
                "该推送订阅端点已绑定到其他账号，无法覆盖。",
                409,
            )
        existing.p256dh = p256dh
        existing.auth = auth
        existing.user_agent = ua or existing.user_agent
        existing.is_active = True
        existing.fail_count = 0
        existing.updated_at = now
        m.db.session.commit()
        return {
            "subscription_id": existing.id,
            "endpoint": existing.endpoint,
            "is_active": bool(existing.is_active),
        }

    row = m.WebPushSubscription(
        user_id=uid,
        endpoint=endpoint,
        p256dh=p256dh,
        auth=auth,
        user_agent=ua,
        is_active=True,
        fail_count=0,
        created_at=now,
        updated_at=now,
    )
    m.db.session.add(row)
    m.db.session.commit()
    return {
        "subscription_id": row.id,
        "endpoint": row.endpoint,
        "is_active": bool(row.is_active),
    }


def remove_push_subscription(user, endpoint: str | None) -> dict:
    """Deactivate a user's Web Push subscription (strictly scoped to `user`)."""
    m = _models()
    uid = _user_id_of(user)
    clean = str(endpoint or "").strip()
    if not clean:
        return {"removed": False, "count": 0}
    row = m.WebPushSubscription.query.filter_by(user_id=uid, endpoint=clean).first()
    if row is None:
        return {"removed": False, "count": 0}
    row.is_active = False
    row.updated_at = _utc_now()
    m.db.session.commit()
    return {"removed": True, "count": 1}


def _serialize_in_app(row) -> dict:
    return {
        "id": row.id,
        "event": row.event,
        "title": row.title,
        "body": row.body,
        "url": row.url or "/assistant",
        "channel_summary": row.channel_summary or "in_app",
        "is_read": bool(row.is_read),
        "read_at": (row.read_at.isoformat() + "Z") if row.read_at else None,
        "created_at": (row.created_at.isoformat() + "Z") if row.created_at else None,
    }


def list_in_app_notifications(user_id: int, *, limit: int = 30) -> dict:
    """List recent in-app notifications and total unread count for `user_id`."""
    m = _models()
    uid = _user_id_of(user_id)
    capped = max(1, min(int(limit or 30), 100))
    rows = (
        m.InAppNotification.query.filter_by(user_id=uid)
        .order_by(m.InAppNotification.created_at.desc(), m.InAppNotification.id.desc())
        .limit(capped)
        .all()
    )
    unread_count = (
        m.InAppNotification.query.filter_by(user_id=uid, is_read=False).count()
    )
    return {
        "notifications": [_serialize_in_app(row) for row in rows],
        "unread_count": int(unread_count),
    }


def mark_in_app_read(user_id: int, notification_id: int) -> dict:
    """Mark one in-app notification as read (strictly scoped to `user_id`)."""
    m = _models()
    uid = _user_id_of(user_id)
    row = m.InAppNotification.query.filter_by(id=notification_id, user_id=uid).first()
    updated = False
    if row is not None and not row.is_read:
        row.is_read = True
        row.read_at = _utc_now()
        m.db.session.commit()
        updated = True
    unread_count = m.InAppNotification.query.filter_by(user_id=uid, is_read=False).count()
    return {
        "updated": updated,
        "found": row is not None,
        "notification_id": notification_id,
        "unread_count": int(unread_count),
    }


def mark_all_in_app_read(user_id: int) -> dict:
    """Mark all unread in-app notifications for `user_id` as read."""
    m = _models()
    uid = _user_id_of(user_id)
    now = _utc_now()
    updated_count = (
        m.InAppNotification.query.filter_by(user_id=uid, is_read=False)
        .update({"is_read": True, "read_at": now}, synchronize_session=False)
    )
    m.db.session.commit()
    return {
        "updated_count": int(updated_count or 0),
        "unread_count": 0,
    }


def _normalize_delivery_key(delivery_key: str) -> str:
    clean = str(delivery_key or "").strip()
    if not clean:
        raise ValueError("delivery_key is required")
    if len(clean) <= 128:
        return clean
    return hashlib.sha256(clean.encode("utf-8")).hexdigest()


def _safe_relative_url(url: str | None) -> str:
    clean = str(url or "/assistant").strip()
    if not clean.startswith("/") or clean.startswith("//"):
        return "/assistant"
    return clean[:255]


def route_notification(
    user_id: int,
    *,
    event: str,
    title: str,
    body: str,
    delivery_key: str,
    url: str = "/assistant",
    qq_sent: bool = False,
    qq_failed: bool = False,
    commit: bool = True,
) -> dict:
    """Route a notification across In-App and Web Push with idempotent deduplication.

    Never raises unhandled exceptions that could block notification workers.
    """
    result = {
        "in_app_created": False,
        "web_push_sent": 0,
        "web_push_failed": 0,
        "channels_used": [],
    }
    if not user_id or not delivery_key:
        return result

    try:
        m = _models()
        uid = _user_id_of(user_id)
        norm_key = _normalize_delivery_key(delivery_key)
        clean_event = str(event or "notification").strip()[:40] or "notification"
        clean_title = str(title or "小奥同学提醒").strip()[:160] or "小奥同学提醒"
        clean_body = str(body or "").strip()[:2000]
        clean_url = _safe_relative_url(url)

        pref = m.db.session.get(m.SecretaryPreference, uid)
        in_app_enabled = bool(getattr(pref, "in_app_enabled", True)) if pref is not None else True
        web_push_enabled = bool(getattr(pref, "web_push_enabled", True)) if pref is not None else True
        preferred = str(getattr(pref, "preferred_notify_channel", None) or "auto").strip().lower()
        if preferred not in VALID_NOTIFY_CHANNELS:
            preferred = "auto"

        # Idempotent dedup: if this delivery_key was already recorded, do not duplicate.
        existing = m.InAppNotification.query.filter_by(delivery_key=norm_key).first()
        if existing is not None:
            return result

        channels_used: list[str] = []
        if qq_sent:
            channels_used.append("qq")

        in_app_row = None
        if in_app_enabled:
            in_app_row = m.InAppNotification(
                user_id=uid,
                event=clean_event,
                title=clean_title,
                body=clean_body,
                url=clean_url,
                delivery_key=norm_key,
                channel_summary=",".join(channels_used + ["in_app"]),
                is_read=False,
                created_at=_utc_now(),
            )
            try:
                with m.db.session.begin_nested():
                    m.db.session.add(in_app_row)
                    m.db.session.flush()
                result["in_app_created"] = True
                channels_used.append("in_app")
            except IntegrityError:
                # Concurrent worker already inserted this delivery_key.
                return result

        # Decide whether to send Web Push (anti-duplicate policy).
        should_push = False
        if web_push_enabled and vapid_public_config()["enabled"]:
            if preferred == "all":
                should_push = True
            elif preferred == "web_first":
                should_push = True
            else:
                # "auto" or "qq_first": push only when QQ was NOT sent.
                should_push = not bool(qq_sent)

        if should_push:
            subs = (
                m.WebPushSubscription.query.filter_by(user_id=uid, is_active=True)
                .order_by(m.WebPushSubscription.id.asc())
                .all()
            )
            sub_snapshots = [
                (sub.id, sub.endpoint, sub.p256dh, sub.auth)
                for sub in subs
            ]
            if sub_snapshots:
                push_payload = {
                    "title": clean_title,
                    "body": clean_body[:400],
                    "url": clean_url,
                    "event": clean_event,
                    "tag": norm_key[:64],
                }
                outcomes: list[tuple[int, dict]] = []
                for sub_id, endpoint, p256dh, auth in sub_snapshots:
                    outcome = send_web_push(endpoint, p256dh, auth, push_payload)
                    outcomes.append((sub_id, outcome))

                now = _utc_now()
                for sub_id, outcome in outcomes:
                    sub_row = m.db.session.get(m.WebPushSubscription, sub_id)
                    if sub_row is None:
                        continue
                    if outcome["ok"]:
                        sub_row.last_success_at = now
                        sub_row.fail_count = 0
                        sub_row.updated_at = now
                        result["web_push_sent"] += 1
                    else:
                        sub_row.fail_count = int(sub_row.fail_count or 0) + 1
                        if outcome.get("expired") or sub_row.fail_count >= MAX_FAIL_COUNT:
                            sub_row.is_active = False
                        sub_row.updated_at = now
                        result["web_push_failed"] += 1

                if result["web_push_sent"] > 0:
                    channels_used.append("web_push")

        if in_app_row is not None:
            in_app_row.channel_summary = (",".join(channels_used) or "in_app")[:64]

        result["channels_used"] = channels_used
        if commit:
            m.db.session.commit()
        else:
            m.db.session.flush()
    except Exception:
        try:
            _models().db.session.rollback()
        except Exception:
            pass
        if has_app_context():
            try:
                current_app.logger.warning("notification_router_route_failed event=%s", event)
            except Exception:
                pass
    return result


__all__ = [
    "NotificationRouterError",
    "generate_vapid_keypair",
    "build_vapid_headers",
    "encrypt_web_push_payload",
    "decrypt_web_push_payload",
    "vapid_public_config",
    "send_web_push",
    "save_push_subscription",
    "remove_push_subscription",
    "list_in_app_notifications",
    "mark_in_app_read",
    "mark_all_in_app_read",
    "route_notification",
]
