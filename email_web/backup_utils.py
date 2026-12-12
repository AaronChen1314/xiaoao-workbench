from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from datetime import datetime, timezone

import requests
from sqlalchemy import text

from models import (
    AuditDailyStat,
    AuditHistoryStat,
    AuditHistoryCoverage,
    AuditLog,
    CodexInviteCard,
    CodexInviteEvent,
    CodexInviteTask,
    CodexOutlookAccount,
    EmailConfig,
    FetchFailureAlertState,
    FetchAlertDelivery,
    UserFetchFailureState,
    GatewayAPIKey,
    GatewayRateWindow,
    GatewayRoute,
    GatewayUpstream,
    GatewayUsage,
    User,
    db,
    user_email_permissions,
)

BACKUP_SCHEMA_VERSION = 7
SUPPORTED_BACKUP_SCHEMA_VERSIONS = {1, 2, 3, 4, 5, 6, 7}
APP_VERSION = "email-web-db-v6"
BACKUP_INTEGRITY_ALGORITHM = "HMAC-SHA256"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_stamp() -> str:
    return utc_now().strftime("%Y%m%d-%H%M%SZ")


def isoformat(value):
    if not value:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).isoformat()
    return value.astimezone(timezone.utc).isoformat()


def parse_dt(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
    except ValueError:
        return None


def encryption_key_fingerprint() -> str:
    raw = os.environ.get("ENCRYPTION_KEY") or os.environ.get("SECRET_KEY") or "dev-secret-change-me"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _integrity_key() -> bytes:
    raw = os.environ.get("ENCRYPTION_KEY") or os.environ.get("SECRET_KEY") or "dev-secret-change-me"
    return hashlib.sha256(("backup-integrity:" + raw).encode("utf-8")).digest()


def _canonical_backup_bytes(payload: dict) -> bytes:
    unsigned = {key: value for key, value in payload.items() if key != "integrity"}
    return json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def attach_backup_integrity(payload: dict) -> dict:
    payload["integrity"] = {
        "algorithm": BACKUP_INTEGRITY_ALGORITHM,
        "value": hmac.new(
            _integrity_key(),
            _canonical_backup_bytes(payload),
            hashlib.sha256,
        ).hexdigest(),
    }
    return payload


def verify_backup_integrity(payload: dict) -> bool:
    integrity = payload.get("integrity")
    if integrity is None:
        return False
    if not isinstance(integrity, dict):
        raise ValueError("备份完整性信息格式错误。")
    if integrity.get("algorithm") != BACKUP_INTEGRITY_ALGORITHM:
        raise ValueError("不支持的备份完整性算法。")
    supplied = str(integrity.get("value") or "")
    expected = hmac.new(
        _integrity_key(),
        _canonical_backup_bytes(payload),
        hashlib.sha256,
    ).hexdigest()
    if not supplied or not hmac.compare_digest(supplied, expected):
        raise ValueError("备份完整性校验失败：文件可能损坏、被修改或使用了不同密钥。")
    return True


def _make_backup_payload_v1(include_auth_code: bool = True, audit_log_limit: int | None = None, backup_mode: str = "full") -> dict:
    permissions = db.session.execute(user_email_permissions.select()).all()
    email_configs = []
    for email in EmailConfig.query.order_by(EmailConfig.id).all():
        item = {
            "id": email.id,
            "display_name": email.display_name,
            "email_address": email.email_address,
            "encrypted_auth_code": email.encrypted_auth_code,
            "owner_admin_id": email.owner_admin_id,
            "created_at": isoformat(email.created_at),
        }
        if include_auth_code:
            item["auth_code"] = email.auth_code
        email_configs.append(item)

    log_query = AuditLog.query.order_by(AuditLog.id)
    if audit_log_limit is not None:
        recent_logs = AuditLog.query.order_by(AuditLog.id.desc()).limit(max(int(audit_log_limit), 0)).all()
        logs = list(reversed(recent_logs))
    else:
        logs = log_query.all()

    payload = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "generated_at": isoformat(utc_now()),
        "app_version": APP_VERSION,
        "backup_mode": backup_mode,
        "audit_log_limit": audit_log_limit,
        "encryption_key_fingerprint": encryption_key_fingerprint(),
        "users": [
            {
                "id": user.id,
                "username": user.username,
                "password_hash": user.password_hash,
                "role": user.role,
                "bound_email": user.bound_email,
                "alert_email": user.alert_email,
                "display_name": user.display_name,
                "note": user.note,
                "parent_admin_id": user.parent_admin_id,
                "formula_daily_limit": user.formula_daily_limit,
                "is_active_flag": user.is_active_flag,
                "created_at": isoformat(user.created_at),
                "last_login": isoformat(user.last_login),
                "last_ip": user.last_ip,
                "last_device": user.last_device,
                "password_notice_shown_at": isoformat(user.password_notice_shown_at),
            }
            for user in User.query.order_by(User.id).all()
        ],
        "email_configs": email_configs,
        "user_email_permissions": [
            {"user_id": row.user_id, "email_id": row.email_id}
            for row in permissions
        ],
        "audit_logs": [
            {
                "id": log.id,
                "requested_at": isoformat(log.requested_at),
                "user_id": log.user_id,
                "email_config_id": log.email_config_id,
                "action": log.action,
                "status": log.status,
                "reason_code": log.reason_code,
                "message": log.message,
                "ip_address": log.ip_address,
                "device": log.device,
                "visible_to_admin": log.visible_to_admin,
                "history_owner_id": log.history_owner_id, "history_email_owner_id": log.history_email_owner_id,
                "history_user_id": log.history_user_id, "history_email_id": log.history_email_id,
                "history_scoped": log.history_scoped,
            }
            for log in logs
        ],
    }
    return payload


def make_backup_payload(
    include_auth_code: bool = False,
    audit_log_limit: int | None = None,
    backup_mode: str = "full",
    include_audit_logs: bool = True,
    backup_profile: str = "manual_sensitive",
) -> dict:
    """Create a schema-v2 backup; scheduled backups never contain raw audit details."""
    permissions = db.session.execute(user_email_permissions.select()).all()
    emails = []
    for email in EmailConfig.query.order_by(EmailConfig.id).all():
        item = {
            "id": email.id,
            "display_name": email.display_name,
            "email_address": email.email_address,
            "encrypted_auth_code": email.encrypted_auth_code,
            "owner_admin_id": email.owner_admin_id,
            "created_at": isoformat(email.created_at),
        }
        if include_auth_code:
            item["auth_code"] = email.auth_code
        emails.append(item)

    users = []
    for user in User.query.order_by(User.id).all():
        item = {
            "id": user.id,
            "username": user.username,
            "password_hash": user.password_hash,
            "role": user.role,
            "bound_email": user.bound_email,
            "alert_email": user.alert_email,
            "display_name": user.display_name,
            "note": user.note,
            "admin_note": user.admin_note,
            "parent_admin_id": user.parent_admin_id,
            "formula_daily_limit": user.formula_daily_limit,
            "is_active_flag": user.is_active_flag,
            "created_at": isoformat(user.created_at),
            "last_login": isoformat(user.last_login),
            "password_notice_shown_at": isoformat(user.password_notice_shown_at),
            "onboarding_completed_at": isoformat(user.onboarding_completed_at),
        }
        if backup_profile != "scheduled_privacy":
            item["last_ip"] = user.last_ip
            item["last_device"] = user.last_device
        users.append(item)

    logs = []
    if include_audit_logs:
        query = AuditLog.query.order_by(AuditLog.id)
        if audit_log_limit is not None:
            recent = AuditLog.query.order_by(AuditLog.id.desc()).limit(max(int(audit_log_limit), 0)).all()
            selected_logs = list(reversed(recent))
        else:
            selected_logs = query.all()
        logs = [{
            "id": log.id,
            "requested_at": isoformat(log.requested_at),
            "user_id": log.user_id,
            "email_config_id": log.email_config_id,
            "action": log.action,
            "status": log.status,
            "reason_code": log.reason_code,
            "module": log.module,
            "target_object": log.target_object,
            "message": log.message,
            "ip_address": log.ip_address,
            "device": log.device,
            "visible_to_admin": log.visible_to_admin,
                "history_owner_id": log.history_owner_id, "history_email_owner_id": log.history_email_owner_id,
                "history_user_id": log.history_user_id, "history_email_id": log.history_email_id,
                "history_scoped": log.history_scoped,
        } for log in selected_logs]

    payload = {
        "schema_version": BACKUP_SCHEMA_VERSION,
        "generated_at": isoformat(utc_now()),
        "app_version": APP_VERSION,
        "backup_mode": backup_mode,
        "backup_profile": backup_profile,
        "history_coverage_complete": bool(include_audit_logs and audit_log_limit is None and backup_profile != "scheduled_privacy"),
        "audit_log_limit": audit_log_limit,
        "encryption_key_fingerprint": encryption_key_fingerprint(),
        "users": users,
        "email_configs": emails,
        "user_email_permissions": [
            {"user_id": row.user_id, "email_id": row.email_id} for row in permissions
        ],
        "audit_logs": logs,
        "audit_history_coverage": [{"id": item.id, "started_at": item.started_at.isoformat()} for item in AuditHistoryCoverage.query.all()],
        "audit_history_stats": [{**{column.name: getattr(item, column.name) for column in AuditHistoryStat.__table__.columns if column.name != "stat_date"},
            "stat_date": item.stat_date.isoformat()} for item in AuditHistoryStat.query.all()],
        "audit_daily_stats": [{
            "stat_date": stat.stat_date.isoformat(),
            "username": stat.username,
            "action": stat.action,
            "status": stat.status,
            "count": stat.count,
            "history_count": stat.history_count,
        } for stat in AuditDailyStat.query.order_by(
            AuditDailyStat.stat_date,
            AuditDailyStat.username,
            AuditDailyStat.action,
            AuditDailyStat.status,
        ).all()],
        "codex_invite_cards": [{
            "id": card.id,
            "code_hash": card.code_hash,
            "code_preview": card.code_preview,
            "status": card.status,
            "note": card.note,
            "bound_session_id": card.bound_session_id,
            "created_at": isoformat(card.created_at),
            "used_at": isoformat(card.used_at),
        } for card in CodexInviteCard.query.order_by(CodexInviteCard.id).all()],
        "codex_outlook_accounts": [{
            "id": account.id,
            "email_address": account.email_address,
            "encrypted_refresh_token": account.encrypted_refresh_token,
            "encrypted_password": account.encrypted_password,
            "tenant_id": account.tenant_id,
            "status": account.status,
            "locked_until": isoformat(account.locked_until),
            "lock_session_id": account.lock_session_id,
            "last_error_code": account.last_error_code,
            "consecutive_failures": account.consecutive_failures,
            "last_tested_at": isoformat(account.last_tested_at),
            "last_success_at": isoformat(account.last_success_at),
            "last_used_at": isoformat(account.last_used_at),
            "last_alerted_at": isoformat(account.last_alerted_at),
            "created_at": isoformat(account.created_at),
            "updated_at": isoformat(account.updated_at),
        } for account in CodexOutlookAccount.query.order_by(CodexOutlookAccount.id).all()],
        "codex_invite_tasks": [{
            "id": task.id,
            "account_id": task.account_id,
            "created_by_id": task.created_by_id,
            "state": task.state,
            "note": task.note,
            "encrypted_invite_url": task.encrypted_invite_url,
            "encrypted_verification_code": task.encrypted_verification_code,
            "source_message_id": task.source_message_id,
            "check_attempts": task.check_attempts,
            "last_error_code": task.last_error_code,
            "last_error_summary": task.last_error_summary,
            "created_at": isoformat(task.created_at),
            "updated_at": isoformat(task.updated_at),
            "expires_at": isoformat(task.expires_at),
            "next_check_at": isoformat(task.next_check_at),
            "last_checked_at": isoformat(task.last_checked_at),
            "mail_received_at": isoformat(task.mail_received_at),
            "accepted_at": isoformat(task.accepted_at),
            "confirmed_at": isoformat(task.confirmed_at),
            "completed_at": isoformat(task.completed_at),
            "last_alerted_at": isoformat(task.last_alerted_at),
        } for task in CodexInviteTask.query.order_by(CodexInviteTask.created_at).all()],
        "codex_invite_events": [{
            "id": event.id,
            "task_id": event.task_id,
            "user_id": event.user_id,
            "action": event.action,
            "status": event.status,
            "error_code": event.error_code,
            "message": event.message,
            "created_at": isoformat(event.created_at),
        } for event in CodexInviteEvent.query.order_by(CodexInviteEvent.id).all()],
        "gateway_upstreams": [{
            "id": upstream.id,
            "display_name": upstream.display_name,
            "base_url": upstream.base_url,
            "encrypted_api_key": upstream.encrypted_api_key,
            "enabled": upstream.enabled,
            "consecutive_failures": upstream.consecutive_failures,
            "circuit_open_until": isoformat(upstream.circuit_open_until),
            "created_at": isoformat(upstream.created_at),
            "updated_at": isoformat(upstream.updated_at),
        } for upstream in GatewayUpstream.query.order_by(GatewayUpstream.id).all()],
        "gateway_routes": [{
            "id": route.id,
            "public_model": route.public_model,
            "upstream_model": route.upstream_model,
            "upstream_id": route.upstream_id,
            "enabled": route.enabled,
            "created_at": isoformat(route.created_at),
            "updated_at": isoformat(route.updated_at),
        } for route in GatewayRoute.query.order_by(GatewayRoute.id).all()],
        "gateway_api_keys": [{
            "id": key.id,
            "label": key.label,
            "secret_hash": key.secret_hash,
            "key_prefix": key.key_prefix,
            "enabled": key.enabled,
            "requests_per_minute": key.requests_per_minute,
            "allowed_models_json": key.allowed_models_json,
            "daily_token_limit": key.daily_token_limit,
            "monthly_token_limit": key.monthly_token_limit,
            "expires_at": isoformat(key.expires_at),
            "last_used_at": isoformat(key.last_used_at),
            "created_at": isoformat(key.created_at),
        } for key in GatewayAPIKey.query.order_by(GatewayAPIKey.id).all()],
        "gateway_rate_windows": [{
            "id": window.id,
            "api_key_id": window.api_key_id,
            "window_start": isoformat(window.window_start),
            "request_count": window.request_count,
        } for window in GatewayRateWindow.query.order_by(GatewayRateWindow.id).all()],
        "gateway_usage": [{
            "id": usage.id,
            "api_key_id": usage.api_key_id,
            "upstream_id": usage.upstream_id,
            "public_model": usage.public_model,
            "status_code": usage.status_code,
            "prompt_tokens": usage.prompt_tokens,
            "completion_tokens": usage.completion_tokens,
            "total_tokens": usage.total_tokens,
            "latency_ms": usage.latency_ms,
            "created_at": isoformat(usage.created_at),
        } for usage in GatewayUsage.query.order_by(GatewayUsage.id).all()],
    }
    return attach_backup_integrity(payload)


def backup_filename() -> str:
    return f"email-web-backup-{utc_stamp()}.json"


def compact_backup_filename() -> str:
    return f"email-web-compact-backup-{utc_stamp()}.json"


def dumps_backup(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)


def load_backup_file(file_storage) -> dict:
    if not file_storage or not file_storage.filename:
        raise ValueError("请选择备份 JSON 文件。")
    raw = file_storage.read()
    if not raw:
        raise ValueError("备份文件为空。")
    try:
        return json.loads(raw.decode("utf-8-sig"))
    except UnicodeDecodeError as exc:
        raise ValueError("备份文件必须是 UTF-8 JSON。") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(f"备份 JSON 格式错误：{exc}") from exc


def validate_backup_payload(payload: dict) -> dict:
    required = ["schema_version", "generated_at", "app_version", "encryption_key_fingerprint", "users", "email_configs", "user_email_permissions", "audit_logs"]
    missing = [key for key in required if key not in payload]
    if missing:
        raise ValueError("备份缺少字段：" + ", ".join(missing))
    if payload["schema_version"] not in SUPPORTED_BACKUP_SCHEMA_VERSIONS:
        raise ValueError(f"不支持的备份版本：{payload['schema_version']}")
    for key in ["users", "email_configs", "user_email_permissions", "audit_logs"]:
        if not isinstance(payload[key], list):
            raise ValueError(f"字段 {key} 必须是列表。")
    for user in payload['users']:
        if not isinstance(user, dict):
            raise ValueError('用户记录必须是对象。')
        limit = user.get('formula_daily_limit')
        if limit is not None and (type(limit) is not int or not 0 <= limit <= 200):
            raise ValueError('公式每日额度必须为0至200的整数或默认值。')
    if payload["schema_version"] >= 2 and not isinstance(payload.get("audit_daily_stats"), list):
        raise ValueError("audit_daily_stats must be a list")
    if payload["schema_version"] >= 7:
        for key in ("audit_history_stats", "audit_history_coverage"):
            if not isinstance(payload.get(key), list):
                raise ValueError(f"{key} must be a list")
        for item in payload["audit_history_stats"]:
            if not isinstance(item, dict) or parse_dt(item.get("stat_date")) is None:
                raise ValueError("Invalid history statistics date")
            if not isinstance(item.get("count"), int) or item["count"] < 0:
                raise ValueError("Invalid history statistics count")
        for item in payload["audit_daily_stats"]:
            if not 0 <= int(item.get("history_count", 0)) <= int(item.get("count", 0)):
                raise ValueError("History statistics overlap count is invalid")
    if payload["schema_version"] >= 3:
        for key in ["codex_invite_cards", "codex_outlook_accounts"]:
            if not isinstance(payload.get(key), list):
                raise ValueError(f"{key} must be a list")
    if payload["schema_version"] >= 4:
        for key in ["codex_invite_tasks", "codex_invite_events"]:
            if not isinstance(payload.get(key), list):
                raise ValueError(f"{key} must be a list")
    if payload["schema_version"] >= 5:
        for key in ["gateway_upstreams", "gateway_routes", "gateway_api_keys", "gateway_rate_windows", "gateway_usage"]:
            if not isinstance(payload.get(key), list):
                raise ValueError(f"{key} must be a list")
    integrity_verified = verify_backup_integrity(payload)
    fingerprint_match = payload.get("encryption_key_fingerprint") == encryption_key_fingerprint()
    missing_plain_auth = [
        item.get("email_address") or f"邮箱ID {item.get('id')}"
        for item in payload["email_configs"]
        if isinstance(item, dict) and not item.get("auth_code")
    ]
    has_plain_auth = not missing_plain_auth
    return {
        "schema_version": payload["schema_version"],
        "generated_at": payload.get("generated_at"),
        "app_version": payload.get("app_version"),
        "backup_profile": payload.get("backup_profile", "legacy_full"),
        "encryption_key_fingerprint": payload.get("encryption_key_fingerprint"),
        "current_encryption_key_fingerprint": encryption_key_fingerprint(),
        "encryption_key_matches": fingerprint_match,
        "contains_plain_auth_code": has_plain_auth,
        "missing_plain_auth_code_emails": missing_plain_auth,
        "integrity_present": "integrity" in payload,
        "integrity_verified": integrity_verified,
        "counts": {
            "users": len(payload["users"]),
            "email_configs": len(payload["email_configs"]),
            "user_email_permissions": len(payload["user_email_permissions"]),
            "audit_logs": len(payload["audit_logs"]),
            "audit_daily_stats": len(payload.get("audit_daily_stats", [])),
            "audit_history_stats": len(payload.get("audit_history_stats", [])),
            "codex_invite_cards": len(payload.get("codex_invite_cards", [])),
            "codex_outlook_accounts": len(payload.get("codex_outlook_accounts", [])),
            "codex_invite_tasks": len(payload.get("codex_invite_tasks", [])),
            "codex_invite_events": len(payload.get("codex_invite_events", [])),
            "gateway_upstreams": len(payload.get("gateway_upstreams", [])),
            "gateway_routes": len(payload.get("gateway_routes", [])),
            "gateway_api_keys": len(payload.get("gateway_api_keys", [])),
            "gateway_rate_windows": len(payload.get("gateway_rate_windows", [])),
            "gateway_usage": len(payload.get("gateway_usage", [])),
        },
    }


def assert_scheduled_privacy_payload(payload: dict) -> dict:
    """Fail closed before a scheduled payload can leave the application."""
    preview = validate_backup_payload(payload)
    violations = []
    if payload.get("schema_version") != BACKUP_SCHEMA_VERSION:
        violations.append("schema_version must be the current version")
    if payload.get("backup_profile") != "scheduled_privacy":
        violations.append("backup_profile must be scheduled_privacy")
    if payload.get("backup_mode") != "scheduled":
        violations.append("backup_mode must be scheduled")
    if payload.get("audit_logs") != []:
        violations.append("audit_logs must be empty")
    if not preview["integrity_verified"]:
        violations.append("backup integrity signature is required")

    for index, user in enumerate(payload.get("users", [])):
        if any(key in user for key in ("last_ip", "last_device")):
            violations.append(f"users[{index}] contains device identity fields")
    for index, email in enumerate(payload.get("email_configs", [])):
        if "auth_code" in email:
            violations.append(f"email_configs[{index}] contains plaintext auth_code")
        if not email.get("encrypted_auth_code"):
            violations.append(f"email_configs[{index}] is missing encrypted_auth_code")
    for index, upstream in enumerate(payload.get("gateway_upstreams", [])):
        if "api_key" in upstream:
            violations.append(f"gateway_upstreams[{index}] contains plaintext api_key")
        if not upstream.get("encrypted_api_key"):
            violations.append(f"gateway_upstreams[{index}] is missing encrypted_api_key")
    for index, key in enumerate(payload.get("gateway_api_keys", [])):
        if "api_key" in key or "secret" in key:
            violations.append(f"gateway_api_keys[{index}] contains plaintext key material")

    if violations:
        raise ValueError("Scheduled privacy backup rejected: " + "; ".join(violations))
    return preview["counts"]


def _reset_postgres_sequences():
    if db.engine.dialect.name != "postgresql":
        return
    for table_name in [
        "users",
        "email_configs",
        "audit_logs",
        "codex_invite_cards",
        "codex_outlook_accounts",
        "codex_invite_events",
        "gateway_upstreams",
        "gateway_api_keys",
        "gateway_routes",
        "gateway_rate_windows",
        "gateway_usage",
    ]:
        db.session.execute(text(
            "SELECT setval(pg_get_serial_sequence(:table_name, 'id'), "
            f"COALESCE((SELECT MAX(id) FROM {table_name}), 1), true)"
        ), {"table_name": table_name})


def restore_backup_payload(payload: dict) -> dict:
    preview = validate_backup_payload(payload)
    if not preview["encryption_key_matches"] and not preview["contains_plain_auth_code"]:
        missing = "、".join(preview["missing_plain_auth_code_emails"][:10])
        extra = " 等" if len(preview["missing_plain_auth_code_emails"]) > 10 else ""
        raise ValueError(f"ENCRYPTION_KEY 指纹不一致，且以下邮箱缺少授权码原文：{missing}{extra}。请使用本地完整备份，或保持旧服务 ENCRYPTION_KEY 不变。")

    try:
        db.session.execute(user_email_permissions.delete())
        GatewayUsage.query.delete()
        GatewayRateWindow.query.delete()
        GatewayRoute.query.delete()
        GatewayAPIKey.query.delete()
        GatewayUpstream.query.delete()
        CodexInviteEvent.query.delete()
        CodexInviteTask.query.delete()
        CodexOutlookAccount.query.delete()
        CodexInviteCard.query.delete()
        AuditHistoryStat.query.delete()
        AuditHistoryCoverage.query.delete()
        AuditDailyStat.query.delete()
        AuditLog.query.delete()
        FetchFailureAlertState.query.delete()
        UserFetchFailureState.query.delete()
        FetchAlertDelivery.query.delete()
        EmailConfig.query.delete()
        User.query.update({User.parent_admin_id: None})
        User.query.delete()
        db.session.flush()

        parent_map = {}
        for item in payload["users"]:
            parent_map[int(item["id"])] = item.get("parent_admin_id")
            user = User(
                id=item["id"], username=item["username"], password_hash=item.get("password_hash"), role=item.get("role") or "user",
                bound_email=item.get("bound_email"), alert_email=item.get("alert_email"), display_name=item.get("display_name"), note=item.get("note"), admin_note=item.get("admin_note"), parent_admin_id=None,
                is_active_flag=bool(item.get("is_active_flag", True)), created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                last_login=parse_dt(item.get("last_login")), last_ip=item.get("last_ip"), last_device=item.get("last_device"),
                password_notice_shown_at=parse_dt(item.get("password_notice_shown_at")),
                onboarding_completed_at=parse_dt(item.get("onboarding_completed_at")),
                formula_daily_limit=item.get('formula_daily_limit'),
            )
            db.session.add(user)
        db.session.flush()

        for user_id, parent_admin_id in parent_map.items():
            if parent_admin_id:
                user = db.session.get(User, user_id)
                if user and db.session.get(User, parent_admin_id):
                    user.parent_admin_id = parent_admin_id
        db.session.flush()

        for item in payload["email_configs"]:
            email = EmailConfig(
                id=item["id"], display_name=item["display_name"], email_address=item["email_address"],
                encrypted_auth_code=item.get("encrypted_auth_code") or "",
                owner_admin_id=item.get("owner_admin_id") if item.get("owner_admin_id") and db.session.get(User, item.get("owner_admin_id")) else None,
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
            )
            if item.get("auth_code"):
                email.set_auth_code(item.get("auth_code", ""))
            db.session.add(email)
        db.session.flush()

        for item in payload["user_email_permissions"]:
            if db.session.get(User, item.get("user_id")) and db.session.get(EmailConfig, item.get("email_id")):
                db.session.execute(user_email_permissions.insert().values(user_id=item["user_id"], email_id=item["email_id"]))

        for item in payload["audit_logs"]:
            user_id = item.get("user_id") if item.get("user_id") and db.session.get(User, item.get("user_id")) else None
            email_id = item.get("email_config_id") if item.get("email_config_id") and db.session.get(EmailConfig, item.get("email_config_id")) else None
            log = AuditLog(
                id=item["id"], requested_at=parse_dt(item.get("requested_at")) or datetime.utcnow(), user_id=user_id, email_config_id=email_id,
                action=item.get("action") or "unknown", status=item.get("status") or "info", message=item.get("message"),
                module=item.get("module"), target_object=item.get("target_object"),
                ip_address=item.get("ip_address"), device=item.get("device"), visible_to_admin=bool(item.get("visible_to_admin", True)),
                history_owner_id=item.get("history_owner_id"), history_email_owner_id=item.get("history_email_owner_id"),
                history_user_id=item.get("history_user_id"), history_email_id=item.get("history_email_id"),
                history_scoped=bool(item.get("history_scoped", False)),
                reason_code=item.get("reason_code"),
            )
            db.session.add(log)
        for item in payload.get("audit_daily_stats", []):
            stat_date = parse_dt(item.get("stat_date"))
            if stat_date is None:
                raise ValueError("Invalid audit daily statistics date")
            db.session.add(AuditDailyStat(
                stat_date=stat_date.date(),
                username=item.get("username") or "<deleted>",
                action=item.get("action") or "unknown",
                status=item.get("status") or "info",
                count=max(0, int(item.get("count") or 0)),
                history_count=max(0, int(item.get("history_count") or 0)),
            ))

        for item in payload.get("audit_history_stats", []):
            values = {column.name: item.get(column.name) for column in AuditHistoryStat.__table__.columns}
            values["stat_date"] = parse_dt(item.get("stat_date")).date()
            db.session.add(AuditHistoryStat(**values))
        for item in payload.get("audit_history_coverage", []):
            # Backups omitting or truncating raw logs cannot prove continuous coverage.
            full_raw = payload.get("history_coverage_complete", False)
            db.session.add(AuditHistoryCoverage(id=item["id"], started_at=parse_dt(item["started_at"]) if full_raw else datetime.utcnow()))
        if not payload.get("audit_history_coverage"):
            db.session.add(AuditHistoryCoverage(id=1))

        for item in payload.get("codex_invite_cards", []):
            db.session.add(CodexInviteCard(
                id=item.get("id"),
                code_hash=item.get("code_hash") or "",
                code_preview=item.get("code_preview") or "",
                status=item.get("status") or "unused",
                note=item.get("note"),
                bound_session_id=item.get("bound_session_id"),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                used_at=parse_dt(item.get("used_at")),
            ))

        for item in payload.get("codex_outlook_accounts", []):
            db.session.add(CodexOutlookAccount(
                id=item.get("id"),
                email_address=item.get("email_address") or "",
                encrypted_refresh_token=item.get("encrypted_refresh_token") or "",
                encrypted_password=item.get("encrypted_password"),
                tenant_id=item.get("tenant_id"),
                status=item.get("status") or "available",
                locked_until=parse_dt(item.get("locked_until")),
                lock_session_id=item.get("lock_session_id"),
                last_error=item.get("last_error"),
                last_error_code=item.get("last_error_code"),
                consecutive_failures=max(0, int(item.get("consecutive_failures") or 0)),
                last_tested_at=parse_dt(item.get("last_tested_at")),
                last_success_at=parse_dt(item.get("last_success_at")),
                last_used_at=parse_dt(item.get("last_used_at")),
                last_alerted_at=parse_dt(item.get("last_alerted_at")),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                updated_at=parse_dt(item.get("updated_at")) or datetime.utcnow(),
            ))

        db.session.flush()
        for item in payload.get("codex_invite_tasks", []):
            account_id = item.get("account_id")
            if not db.session.get(CodexOutlookAccount, account_id):
                continue
            created_by_id = item.get("created_by_id") if item.get("created_by_id") and db.session.get(User, item.get("created_by_id")) else None
            db.session.add(CodexInviteTask(
                id=item.get("id"),
                account_id=account_id,
                created_by_id=created_by_id,
                state=item.get("state") or "FAILED",
                note=item.get("note"),
                encrypted_invite_url=item.get("encrypted_invite_url"),
                encrypted_verification_code=item.get("encrypted_verification_code"),
                source_message_id=item.get("source_message_id"),
                check_attempts=max(0, int(item.get("check_attempts") or 0)),
                last_error_code=item.get("last_error_code"),
                last_error_summary=item.get("last_error_summary"),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                updated_at=parse_dt(item.get("updated_at")) or datetime.utcnow(),
                expires_at=parse_dt(item.get("expires_at")) or datetime.utcnow(),
                next_check_at=parse_dt(item.get("next_check_at")),
                last_checked_at=parse_dt(item.get("last_checked_at")),
                mail_received_at=parse_dt(item.get("mail_received_at")),
                accepted_at=parse_dt(item.get("accepted_at")),
                confirmed_at=parse_dt(item.get("confirmed_at")),
                completed_at=parse_dt(item.get("completed_at")),
                last_alerted_at=parse_dt(item.get("last_alerted_at")),
            ))

        db.session.flush()
        for item in payload.get("codex_invite_events", []):
            task_id = item.get("task_id") if item.get("task_id") and db.session.get(CodexInviteTask, item.get("task_id")) else None
            user_id = item.get("user_id") if item.get("user_id") and db.session.get(User, item.get("user_id")) else None
            db.session.add(CodexInviteEvent(
                id=item.get("id"),
                task_id=task_id,
                user_id=user_id,
                action=item.get("action") or "restored",
                status=item.get("status") or "info",
                error_code=item.get("error_code"),
                message=item.get("message"),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
            ))

        for item in payload.get("gateway_upstreams", []):
            db.session.add(GatewayUpstream(
                id=item.get("id"),
                display_name=item.get("display_name") or "",
                base_url=item.get("base_url") or "",
                encrypted_api_key=item.get("encrypted_api_key") or "",
                enabled=bool(item.get("enabled", True)),
                consecutive_failures=max(0, int(item.get("consecutive_failures") or 0)),
                circuit_open_until=parse_dt(item.get("circuit_open_until")),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                updated_at=parse_dt(item.get("updated_at")) or datetime.utcnow(),
            ))

        db.session.flush()
        for item in payload.get("gateway_api_keys", []):
            db.session.add(GatewayAPIKey(
                id=item.get("id"),
                label=item.get("label") or "",
                secret_hash=item.get("secret_hash") or "",
                key_prefix=item.get("key_prefix") or "",
                enabled=bool(item.get("enabled", True)),
                requests_per_minute=max(1, int(item.get("requests_per_minute") or 30)),
                allowed_models_json=item.get("allowed_models_json") or "[]",
                daily_token_limit=item.get("daily_token_limit"),
                monthly_token_limit=item.get("monthly_token_limit"),
                expires_at=parse_dt(item.get("expires_at")),
                last_used_at=parse_dt(item.get("last_used_at")),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
            ))

        db.session.flush()
        for item in payload.get("gateway_routes", []):
            upstream_id = item.get("upstream_id")
            if not db.session.get(GatewayUpstream, upstream_id):
                continue
            db.session.add(GatewayRoute(
                id=item.get("id"),
                public_model=item.get("public_model") or "",
                upstream_model=item.get("upstream_model") or "",
                upstream_id=upstream_id,
                enabled=bool(item.get("enabled", True)),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
                updated_at=parse_dt(item.get("updated_at")) or datetime.utcnow(),
            ))

        db.session.flush()
        for item in payload.get("gateway_rate_windows", []):
            api_key_id = item.get("api_key_id")
            if not db.session.get(GatewayAPIKey, api_key_id):
                continue
            db.session.add(GatewayRateWindow(
                id=item.get("id"),
                api_key_id=api_key_id,
                window_start=parse_dt(item.get("window_start")) or datetime.utcnow(),
                request_count=max(0, int(item.get("request_count") or 0)),
            ))

        for item in payload.get("gateway_usage", []):
            api_key_id = item.get("api_key_id") if item.get("api_key_id") and db.session.get(GatewayAPIKey, item.get("api_key_id")) else None
            upstream_id = item.get("upstream_id") if item.get("upstream_id") and db.session.get(GatewayUpstream, item.get("upstream_id")) else None
            db.session.add(GatewayUsage(
                id=item.get("id"),
                api_key_id=api_key_id,
                upstream_id=upstream_id,
                public_model=item.get("public_model") or "",
                status_code=int(item.get("status_code") or 0),
                prompt_tokens=max(0, int(item.get("prompt_tokens") or 0)),
                completion_tokens=max(0, int(item.get("completion_tokens") or 0)),
                total_tokens=max(0, int(item.get("total_tokens") or 0)),
                latency_ms=item.get("latency_ms"),
                created_at=parse_dt(item.get("created_at")) or datetime.utcnow(),
            ))

        # Restored rows retain their original primary keys. Flush them before
        # moving PostgreSQL sequences so that the next audit entry cannot reuse
        # an ID that already exists in the restored backup.
        db.session.flush()
        _reset_postgres_sequences()
        db.session.commit()
        return preview
    except Exception:
        db.session.rollback()
        raise


def github_config_status() -> dict:
    token = bool(os.environ.get("GITHUB_TOKEN"))
    repo = os.environ.get("GITHUB_BACKUP_REPO", "").strip()
    branch = os.environ.get("GITHUB_BACKUP_BRANCH", "main").strip() or "main"
    directory = os.environ.get("GITHUB_BACKUP_DIR", "render-email-web-backups").strip().strip("/") or "render-email-web-backups"
    return {"configured": bool(token and repo), "has_token": token, "repo": repo, "branch": branch, "directory": directory}


def _github_request_with_retry(method: str, url: str, **kwargs):
    """Retry short-lived GitHub API failures without retrying client errors."""
    request = getattr(requests, method.lower())
    response = None
    for attempt in range(3):
        response = request(url, **kwargs)
        if response.status_code not in {429, 500, 502, 503, 504}:
            return response
        if attempt < 2:
            time.sleep(2 ** attempt)
    return response


def push_backup_to_github(payload: dict | None = None) -> dict:
    status = github_config_status()
    if not status["configured"]:
        raise ValueError("缺少 GITHUB_TOKEN 或 GITHUB_BACKUP_REPO 环境变量。")
    filename = backup_filename()
    path = f"{status['directory']}/{filename}" if status["directory"] else filename
    content = dumps_backup(payload if payload is not None else make_backup_payload(
        include_auth_code=False,
        include_audit_logs=False,
        backup_mode="scheduled",
        backup_profile="scheduled_privacy",
    ))
    generated = utc_now().strftime("%Y-%m-%d %H:%M:%S UTC")
    url = f"https://api.github.com/repos/{status['repo']}/contents/{path}"
    body = {"message": f"backup: email web {generated}", "content": base64.b64encode(content.encode("utf-8")).decode("ascii"), "branch": status["branch"]}
    response = requests.put(url, headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}, json=body, timeout=20)
    if response.status_code not in {200, 201}:
        raise RuntimeError(f"GitHub 备份失败：HTTP {response.status_code} {response.text[:500]}")
    data = response.json()
    return {"path": path, "html_url": data.get("content", {}).get("html_url"), "sha": data.get("content", {}).get("sha")}


def prune_github_backups(keep_daily: int = 90, keep_months: int = 12) -> dict:
    """Retain recent daily files plus one file per recent calendar month."""
    status = github_config_status()
    if not status["configured"]:
        raise ValueError("GitHub backup repository is not configured")
    headers = {
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    directory = status["directory"]
    list_url = f"https://api.github.com/repos/{status['repo']}/contents/{directory}"
    response = _github_request_with_retry(
        "get", list_url, headers=headers, params={"ref": status["branch"]}, timeout=20
    )
    if response.status_code == 404:
        return {"deleted": 0, "kept": 0}
    if response.status_code != 200:
        raise RuntimeError(f"GitHub retention listing failed: HTTP {response.status_code}")

    files = []
    for item in response.json():
        name = item.get("name", "")
        try:
            stamp = name.removeprefix("email-web-backup-").removesuffix(".json")
            created = datetime.strptime(stamp, "%Y%m%d-%H%M%SZ")
        except (TypeError, ValueError):
            continue
        files.append((created, item))
    files.sort(key=lambda row: row[0], reverse=True)
    keep_shas = {item["sha"] for _, item in files[:keep_daily]}
    monthly = {}
    now = datetime.utcnow()
    for created, item in sorted(files, key=lambda row: row[0]):
        month_age = (now.year - created.year) * 12 + now.month - created.month
        if 0 <= month_age < keep_months:
            monthly.setdefault((created.year, created.month), item["sha"])
    keep_shas.update(monthly.values())

    deleted = 0
    for _, item in files:
        if item["sha"] in keep_shas:
            continue
        delete_url = f"https://api.github.com/repos/{status['repo']}/contents/{item['path']}"
        result = _github_request_with_retry(
            "delete", delete_url,
            headers=headers,
            json={
                "message": f"retention: remove {item['name']}",
                "sha": item["sha"],
                "branch": status["branch"],
            },
            timeout=20,
        )
        if result.status_code not in {200, 404}:
            raise RuntimeError(f"GitHub retention deletion failed: HTTP {result.status_code}")
        deleted += 1
    return {"deleted": deleted, "kept": len(keep_shas)}
