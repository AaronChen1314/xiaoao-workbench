"""Single Source of Truth (SSoT) for personal notification email and unified 2-state routing policy.

Canonical storage is ``MeetingPreference`` (1-to-1 by ``user_id``), strictly scoped to
``current_user.id`` for all roles (system_admin, admin, member, independent user).
"""
from __future__ import annotations

import smtplib
import ssl
import threading
from datetime import datetime, timezone
from email.message import EmailMessage

from flask import Blueprint, jsonify, request
from flask_login import current_user, login_required

personal_email_bp = Blueprint("personal_email", __name__)

_last_test_lock = threading.Lock()
_last_test_state: dict[int, dict] = {}


def _clean_and_validate_email(raw_email: str) -> str:
    from fetch_failure_alerts import validate_alert_email

    cleaned = validate_alert_email(str(raw_email or ""))
    if cleaned and (".." in cleaned or cleaned.startswith(".") or ".@" in cleaned):
        raise ValueError("邮箱格式不正确，请核对后再保存")
    return cleaned


def _user_team_ids(user) -> list[int]:
    """Return all active team IDs that belong to ``user`` (never another user)."""
    from models import Team, TeamMembership

    ids: set[int] = set()
    if getattr(user, "team_id", None):
        ids.add(int(user.team_id))
    effective = getattr(user, "effective_team", None)
    if effective is not None and getattr(effective, "id", None):
        ids.add(int(effective.id))
    for row in TeamMembership.query.filter_by(user_id=user.id).all():
        if row.team_id:
            ids.add(int(row.team_id))
    if getattr(user, "is_admin", False) and not getattr(user, "is_system_admin", False):
        for team in Team.active_for_admin(user.id).all():
            ids.add(int(team.id))
    return sorted(ids)


def _is_mail_transport_ready() -> tuple[bool, str]:
    from meeting_mail_http import configured as http_configured, provider as mail_provider
    from meeting_notifications import smtp_config

    cfg = smtp_config()
    smtp_ok = bool(cfg.get("username") and cfg.get("password"))
    transport = mail_provider()
    if transport != "smtp":
        if http_configured() or smtp_ok:
            return True, ""
        return False, "系统发信服务未配置，请联系管理员"
    if smtp_ok:
        return True, ""
    return False, "系统发信授权未配置，请联系管理员"


def resolve_notification_email(user) -> dict:
    """Resolve personal notification email state strictly for ``user`` (SSoT).

    Reads ``MeetingPreference`` first; if absent, safely falls back to the same
    user's ``NoticeAddress``, ``User.alert_email``, ``User.bound_email``, or
    numeric QQ username default. Never reads any other user's data.
    """
    from models import MeetingPreference, NoticeAddress, db

    smtp_ready, smtp_err = _is_mail_transport_ready()
    if not user or not getattr(user, "is_active", False):
        return {
            "email": "",
            "configured": False,
            "email_enabled": False,
            "source": "none",
            "smtp_ready": smtp_ready,
            "status": "inactive",
            "status_label": "账号不可用",
            "last_error": "账号不可用",
        }

    email = ""
    email_enabled = False
    source = "none"

    pref = db.session.get(MeetingPreference, user.id)
    explicitly_cleared = bool(pref is not None and pref.email == "")
    if pref is not None and (pref.email or "").strip():
        email = pref.email.strip()
        email_enabled = bool(pref.email_enabled)
        source = "meeting_preference"
    elif not explicitly_cleared:
        addr = None
        if getattr(user, "team_id", None):
            addr = db.session.get(NoticeAddress, (user.team_id, user.id))
        if addr is None:
            addr = (
                NoticeAddress.query.filter_by(user_id=user.id)
                .filter(NoticeAddress.email != "")
                .order_by(NoticeAddress.team_id.asc())
                .first()
            )
        if addr is not None and (addr.email or "").strip():
            email = addr.email.strip()
            email_enabled = bool(addr.email_enabled)
            source = "notice_address"
        elif (getattr(user, "alert_email", None) or "").strip():
            email = user.alert_email.strip()
            email_enabled = bool(pref.email_enabled) if pref is not None else True
            source = "user_alert_email"
        elif (getattr(user, "bound_email", None) or "").strip():
            email = user.bound_email.strip()
            email_enabled = bool(pref.email_enabled) if pref is not None else True
            source = "user_bound_email"
        else:
            username = (getattr(user, "username", "") or "").strip()
            if username.isascii() and username.isdigit():
                email = f"{username}@qq.com"
                email_enabled = bool(pref.email_enabled) if pref is not None else True
                source = "qq_username_default"

    configured = bool(email)
    with _last_test_lock:
        last_test = dict(_last_test_state.get(user.id) or {})
    last_error = ""
    if last_test.get("email") == email and not last_test.get("ok", True):
        last_error = str(last_test.get("error") or "")

    if not configured:
        status = "unconfigured"
        status_label = "未配置"
    elif not email_enabled:
        status = "disabled"
        status_label = "已停用"
    elif not smtp_ready:
        status = "smtp_unconfigured"
        status_label = "发信服务未配置"
        last_error = smtp_err
    elif last_error:
        status = "error"
        status_label = "测试连接异常"
    else:
        status = "ready"
        status_label = "已配置可用"

    return {
        "email": email,
        "configured": configured,
        "email_enabled": email_enabled,
        "source": source,
        "smtp_ready": smtp_ready,
        "status": status,
        "status_label": status_label,
        "last_error": last_error,
    }


def save_personal_notification_email(
    user,
    email: str,
    email_enabled: bool = True,
    *,
    commit: bool = True,
) -> dict:
    """Validate and save ``user``'s personal notification email to SSoT + sync mirrors."""
    from models import MeetingPreference, NoticeAddress, db

    if not user or not getattr(user, "id", None):
        raise ValueError("无效用户")

    cleaned = _clean_and_validate_email(email)
    enabled = bool(cleaned and email_enabled)

    pref = db.session.get(MeetingPreference, user.id)
    if pref is None:
        pref = MeetingPreference(user_id=user.id)
        db.session.add(pref)
    pref.email = cleaned
    pref.email_enabled = enabled

    # Mirror to NoticeAddress for any teams this user belongs to (backward compat)
    team_ids = set(_user_team_ids(user))
    existing_rows = NoticeAddress.query.filter_by(user_id=user.id).all()
    for row in existing_rows:
        row.email = cleaned
        row.email_enabled = enabled
        team_ids.discard(int(row.team_id))
    for tid in sorted(team_ids):
        db.session.add(
            NoticeAddress(team_id=tid, user_id=user.id, email=cleaned, email_enabled=enabled)
        )

    # Sync User.alert_email for admin / system_admin if currently empty
    if (
        cleaned
        and (getattr(user, "is_admin", False) or getattr(user, "is_system_admin", False))
        and not (getattr(user, "alert_email", None) or "").strip()
    ):
        user.alert_email = cleaned

    with _last_test_lock:
        _last_test_state.pop(user.id, None)

    if commit:
        db.session.commit()
    else:
        db.session.flush()
    return resolve_notification_email(user)


def test_personal_notification_email(user) -> dict:
    """Check mail transport config and send a live test email to ``user``'s saved address."""
    from meeting_mail_http import MailHTTPError, configured as http_configured, payload as http_payload, provider as mail_provider, send as http_send
    from meeting_notifications import smtp_config, smtp_error_code

    state = resolve_notification_email(user)
    target = state["email"]
    if not target or not state["email_enabled"]:
        return {
            "ok": False,
            "status": "unconfigured",
            "message": "请先保存并启用个人通知邮箱后再发送测试邮件",
        }

    cfg = smtp_config()
    msg = EmailMessage()
    msg["Subject"] = "小奥工作台 · 个人通知邮箱测试"
    msg["From"] = cfg.get("username") or "noreply@xiaoao.local"
    msg["To"] = target
    display_name = getattr(user, "display_name", None) or getattr(user, "username", "用户")
    msg.set_content(
        f"你好，{display_name}：\n\n"
        "这是一封来自小奥工作台的个人通知邮箱连通性测试邮件。\n"
        "如果你收到此邮件，说明你的个人通知邮箱已配置成功，可用于接收会议通知、智能秘书提醒及 QQ 发送失败时的自动兜底通知。\n\n"
        f"测试时间（UTC）：{datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')}"
    )

    transport = mail_provider()
    # Prefer SMTP when SMTP is selected or when HTTP provider is not configured
    if transport == "smtp" or not http_configured():
        if not cfg.get("username") or not cfg.get("password"):
            with _last_test_lock:
                _last_test_state[user.id] = {
                    "email": target,
                    "ok": False,
                    "error": "SMTP_CONFIG_INCOMPLETE",
                }
            return {
                "ok": False,
                "status": "SMTP_CONFIG_INCOMPLETE",
                "message": "系统发信授权未配置，请联系系统管理员",
            }
        smtp = None
        phase = "connect"
        try:
            smtp = smtplib.SMTP_SSL(
                cfg["host"],
                cfg["port"],
                timeout=10,
                context=ssl.create_default_context(),
            )
            phase = "login"
            smtp.login(cfg["username"], cfg["password"])
            phase = "send"
            refused = smtp.send_message(msg)
            if refused:
                code = "SMTP_PARTIAL_RECIPIENTS"
                with _last_test_lock:
                    _last_test_state[user.id] = {"email": target, "ok": False, "error": code}
                return {
                    "ok": False,
                    "status": code,
                    "message": f"测试邮件被目标邮箱拒收（{code}）",
                }
            with _last_test_lock:
                _last_test_state[user.id] = {"email": target, "ok": True, "error": ""}
            return {
                "ok": True,
                "status": "ok",
                "message": f"测试邮件已发送至 {target}，请注意查收",
            }
        except Exception as exc:
            code = smtp_error_code(exc, phase)
            with _last_test_lock:
                _last_test_state[user.id] = {"email": target, "ok": False, "error": code}
            return {
                "ok": False,
                "status": code,
                "message": f"测试邮件发送失败（{code}），请检查邮箱地址或稍后重试",
            }
        finally:
            if smtp is not None:
                try:
                    smtp.close()
                except Exception:
                    pass

    # HTTP transactional provider (brevo / resend)
    try:
        import uuid

        body = http_payload(msg)
        http_send(body, str(uuid.uuid4()), transport)
        with _last_test_lock:
            _last_test_state[user.id] = {"email": target, "ok": True, "error": ""}
        return {
            "ok": True,
            "status": "ok",
            "message": f"测试邮件已发送至 {target}，请注意查收",
        }
    except MailHTTPError as exc:
        with _last_test_lock:
            _last_test_state[user.id] = {"email": target, "ok": False, "error": exc.code}
        return {
            "ok": False,
            "status": exc.code,
            "message": f"测试邮件发送失败（{exc.code}）",
        }


def get_unified_notification_policy(user) -> dict:
    """Return the unified 2-state QQ / Email notification routing policy for ``user``."""
    from models import QQUserBinding

    email_state = resolve_notification_email(user)
    qq_bound = False
    qq_pending = False

    if user and getattr(user, "is_active", False):
        bindings = (
            QQUserBinding.query.filter(
                QQUserBinding.user_id == user.id,
                QQUserBinding.status.in_(["active", "pending"]),
            )
            .order_by(QQUserBinding.id.desc())
            .all()
        )
        for binding in bindings:
            if binding.status == "active" and (binding.qq_openid or "").strip():
                qq_bound = True
                break
            if binding.status == "pending":
                qq_pending = True

    if qq_bound:
        return {
            "qq_bound": True,
            "qq_label": "已绑定 QQ 机器人",
            "email_state": email_state,
            "active_strategy": "qq_primary_email_fallback",
            "strategy_label": "QQ 优先 · 邮件兜底",
            "summary": "已绑定 QQ 机器人：QQ 优先通知，发送失败时自动通过邮件备用兜底",
        }

    return {
        "qq_bound": False,
        "qq_label": "QQ 绑定待审核" if qq_pending else "未绑定 QQ 机器人",
        "email_state": email_state,
        "active_strategy": "email_only",
        "strategy_label": "个人通知邮箱",
        "summary": "未绑定 QQ 机器人：将通过个人通知邮箱发送提醒与会议通知",
    }


def _reject_cross_user_request() -> tuple | None:
    """Reject any explicit attempt to read or mutate another user's personal email."""
    target_id = request.args.get("user_id")
    if target_id is None and request.is_json:
        body = request.get_json(silent=True) or {}
        if isinstance(body, dict) and "user_id" in body:
            target_id = body.get("user_id")
    if target_id is not None and str(target_id).strip() != "" and str(target_id).strip() != str(current_user.id):
        return jsonify(ok=False, error="仅可查看或修改本人的个人通知邮箱"), 403
    return None


@personal_email_bp.get("/api/account/notification-email")
@login_required
def api_get_personal_notification_email():
    denied = _reject_cross_user_request()
    if denied is not None:
        return denied
    from models import User, db

    user = db.session.get(User, current_user.id)
    email_state = resolve_notification_email(user)
    policy = get_unified_notification_policy(user)
    resp = jsonify(ok=True, **email_state, email_state=email_state, policy=policy)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@personal_email_bp.post("/api/account/notification-email")
@login_required
def api_save_personal_notification_email():
    denied = _reject_cross_user_request()
    if denied is not None:
        return denied
    from models import User, db

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="请求格式无效"), 400
    raw_email = data.get("email") if "email" in data else data.get("address", "")
    raw_enabled = data.get("email_enabled") if "email_enabled" in data else data.get("enabled", True)
    if not isinstance(raw_enabled, bool):
        raw_enabled = str(raw_enabled).strip().lower() not in {"0", "false", "no", "off"}

    user = db.session.get(User, current_user.id)
    try:
        email_state = save_personal_notification_email(user, raw_email, email_enabled=raw_enabled)
    except ValueError as exc:
        return jsonify(ok=False, error=str(exc)), 400

    policy = get_unified_notification_policy(user)
    message = (
        "个人通知邮箱已清空"
        if not email_state["configured"]
        else ("个人通知邮箱已保存并启用" if email_state["email_enabled"] else "个人通知邮箱已保存（当前已停用）")
    )
    resp = jsonify(
        ok=True,
        message=message,
        **email_state,
        email_state=email_state,
        policy=policy,
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@personal_email_bp.post("/api/account/notification-email/test")
@login_required
def api_test_personal_notification_email():
    denied = _reject_cross_user_request()
    if denied is not None:
        return denied
    from models import User, db

    user = db.session.get(User, current_user.id)
    result = test_personal_notification_email(user)
    email_state = resolve_notification_email(user)
    policy = get_unified_notification_policy(user)
    status_code = 200 if result["ok"] else (400 if result["status"] == "unconfigured" else 502)
    resp = jsonify(**result, email_state=email_state, policy=policy)
    resp.headers["Cache-Control"] = "no-store"
    return resp, status_code
