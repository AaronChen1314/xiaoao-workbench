from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from html import unescape
from urllib.parse import urlparse

import requests
from flask import Blueprint, abort, current_app, has_request_context, jsonify, redirect, render_template, request, session, url_for
from flask_login import current_user
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy import case
from sqlalchemy.exc import OperationalError

from alerting import alert_config_from_env, send_email_message
from models import (
    CodexInviteEvent,
    CodexInviteTask,
    CodexOutlookAccount,
    SYSTEM_ADMIN_USERNAME,
    db,
    decrypt_secret,
    encrypt_secret,
)

OWNER_USERNAME = SYSTEM_ADMIN_USERNAME
TASK_LOCK_MINUTES = 30
POLL_DELAYS = (5, 10, 20, 30, 60)
ACTIVE_STATES = {"WAITING_SEND", "MONITORING", "AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD"}
TERMINAL_STATES = {"CONFIRMED", "FAILED", "CANCELLED", "EXPIRED"}
ACCOUNT_STATES = {"available", "locked", "used", "quarantined", "disabled"}
SUBJECT_MARKERS = ("invite", "invitation", "codex", "邀请", "verification", "verify")
CODE_PATTERN = re.compile(r"(?<![A-Z0-9])([A-Z0-9]{4,12})(?![A-Z0-9])", re.I)
URL_PATTERN = re.compile(r"https://[^\s<>\"']+", re.I)
EMAIL_PATTERN = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def _now() -> datetime:
    return datetime.utcnow()


def _invite_alerts_enabled() -> bool:
    return os.environ.get("CODEX_INVITE_ALERTS_ENABLED", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _is_owner() -> bool:
    return bool(current_user.is_authenticated and current_user.username == OWNER_USERNAME)


def _error(code: str, message: str, status: int, suggestion: str | None = None):
    return jsonify({
        "ok": False,
        "data": None,
        "error": {"code": code, "message": message, "suggestion": suggestion},
    }), status


def _ok(data=None, status: int = 200):
    return jsonify({"ok": True, "data": data if data is not None else {}, "error": None}), status


def _require_api_owner():
    if not current_user.is_authenticated:
        return _error("AUTH_REQUIRED", "请先登录。", 401, "登录系统管理员账号后重试。")
    if current_user.username != OWNER_USERNAME:
        return _error("NOT_FOUND", "资源不存在。", 404)
    return None


def _csrf_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="codex-invite-csrf-v1")


def _csrf_session_binding() -> str:
    return f"{session.get('_user_id', '')}:{session.get('_id', '')}"


def _issue_csrf_token() -> str:
    return _csrf_serializer().dumps({"username": OWNER_USERNAME, "session": _csrf_session_binding()})


def _valid_csrf_token(token: str) -> bool:
    if not token:
        return False
    try:
        payload = _csrf_serializer().loads(token, max_age=3600)
    except BadData:
        return False
    return bool(
        isinstance(payload, dict)
        and secrets.compare_digest(str(payload.get("username") or ""), OWNER_USERNAME)
        and secrets.compare_digest(str(payload.get("session") or ""), _csrf_session_binding())
    )


def _mask_email(value: str) -> str:
    local, separator, domain = (value or "").partition("@")
    if not separator:
        return "***"
    return f"{local[:2] if len(local) > 2 else local[:1]}***@{domain}"


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def _event(task: CodexInviteTask | None, action: str, status="info", error_code=None, message=None):
    # Never pass tokens, URLs, codes, or full mailbox addresses to this helper.
    db.session.add(CodexInviteEvent(
        task=task,
        user_id=current_user.id if has_request_context() and current_user.is_authenticated else None,
        action=action[:80],
        status=status[:40],
        error_code=(error_code or None),
        message=(message or None),
    ))


def _allowed_sender(address: str) -> bool:
    address = (address or "").strip().lower()
    configured = {
        item.strip().lower()
        for item in os.environ.get(
            "CODEX_INVITE_ALLOWED_SENDERS",
            "noreply@openai.com,no-reply@openai.com,invitations@openai.com,noreply@chatgpt.com",
        ).split(",")
        if item.strip()
    }
    if address in configured:
        return True
    domain = address.rpartition("@")[2]
    return domain in {"openai.com", "chatgpt.com"} and address.startswith(("noreply@", "no-reply@", "invitations@"))


def _allowed_invite_url(value: str) -> bool:
    try:
        parsed = urlparse(value)
    except ValueError:
        return False
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower().rstrip(".")
    allowed = {
        item.strip().lower()
        for item in os.environ.get(
            "CODEX_INVITE_ALLOWED_DOMAINS", "openai.com,chatgpt.com,auth.openai.com"
        ).split(",")
        if item.strip()
    }
    return any(host == domain or host.endswith("." + domain) for domain in allowed)


def _safe_summary(value: str | None, fallback: str = "操作未完成") -> str:
    text = re.sub(r"https?://\S+", "[链接已隐藏]", str(value or ""))
    text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+", "[邮箱已隐藏]", text)
    return (text.strip() or fallback)[:255]


def _oauth_config() -> dict:
    client_id = os.environ.get("MS_GRAPH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("MS_GRAPH_CLIENT_SECRET", "").strip()
    tenant = os.environ.get("MS_GRAPH_TENANT_ID", "common").strip() or "common"
    redirect_uri = os.environ.get("MS_GRAPH_REDIRECT_URI", "").strip() or url_for(
        "codex_invite.outlook_callback", _external=True, _scheme="https" if current_app.config.get("PREFERRED_URL_SCHEME") == "https" else None
    )
    if not client_id or not client_secret:
        raise RuntimeError("GRAPH_CONFIG_MISSING")
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "tenant": tenant,
        "redirect_uri": redirect_uri,
        "token_url": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token",
        "authorize_url": f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize",
    }


def _http_timeout() -> tuple[int, int]:
    return (5, int(os.environ.get("GRAPH_READ_TIMEOUT_SECONDS", "20")))


class GraphFailure(RuntimeError):
    def __init__(self, code: str, summary: str, transient: bool = False, retry_after: int | None = None):
        super().__init__(summary)
        self.code = code
        self.summary = _safe_summary(summary)
        self.transient = transient
        self.retry_after = retry_after


def _parse_retry_after(response) -> int | None:
    try:
        return max(1, min(int(response.headers.get("Retry-After", "")), 300))
    except (TypeError, ValueError):
        return None


def _token_from_refresh(account: CodexOutlookAccount) -> str:
    try:
        config = _oauth_config()
    except RuntimeError as exc:
        raise GraphFailure("GRAPH_CONFIG_MISSING", "Microsoft Graph 尚未配置。") from exc
    tenant = (account.tenant_id or config["tenant"]).strip() or config["tenant"]
    token_url = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
    refresh_token = decrypt_secret(account.encrypted_refresh_token)
    if not refresh_token:
        raise GraphFailure("INVALID_GRANT", "授权凭据无法解密，请重新授权。")
    try:
        response = requests.post(token_url, data={
            "client_id": config["client_id"],
            "client_secret": config["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": "Mail.Read User.Read offline_access",
        }, timeout=_http_timeout())
    except requests.RequestException as exc:
        raise GraphFailure("GRAPH_NETWORK", "Microsoft Graph 暂时无法连接。", transient=True) from exc
    payload = response.json() if "json" in response.headers.get("content-type", "").lower() else {}
    if response.status_code == 429 or response.status_code >= 500:
        raise GraphFailure("GRAPH_RETRY", "Microsoft Graph 暂时不可用。", transient=True, retry_after=_parse_retry_after(response))
    if response.status_code >= 400:
        oauth_code = str(payload.get("error") or "").lower()
        code = "INVALID_GRANT" if response.status_code == 401 or oauth_code == "invalid_grant" else "GRAPH_AUTH_FAILED"
        raise GraphFailure(code, "Outlook 授权已失效，请重新授权。")
    access_token = payload.get("access_token")
    if not access_token:
        raise GraphFailure("GRAPH_AUTH_FAILED", "Microsoft Graph 未返回访问凭据。")
    rotated = payload.get("refresh_token")
    if rotated and rotated != refresh_token:
        account.encrypted_refresh_token = encrypt_secret(rotated)
    return access_token


def _graph_get(path: str, access_token: str, params=None):
    if path.startswith("https://"):
        parsed = urlparse(path)
        if parsed.scheme != "https" or parsed.hostname != "graph.microsoft.com":
            raise GraphFailure("GRAPH_NEXT_LINK_INVALID", "Microsoft Graph 分页地址无效。")
        url = path
    else:
        url = "https://graph.microsoft.com/v1.0" + path
    try:
        response = requests.get(
            url,
            params=params,
            headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
            timeout=_http_timeout(),
        )
    except requests.RequestException as exc:
        raise GraphFailure("GRAPH_NETWORK", "Microsoft Graph 暂时无法连接。", transient=True) from exc
    if response.status_code == 429 or response.status_code >= 500:
        raise GraphFailure("GRAPH_RETRY", "Microsoft Graph 暂时不可用。", transient=True, retry_after=_parse_retry_after(response))
    if response.status_code == 401:
        raise GraphFailure("INVALID_GRANT", "Outlook 授权已失效，请重新授权。")
    if response.status_code >= 400:
        raise GraphFailure("GRAPH_REQUEST_FAILED", "Microsoft Graph 请求失败。", transient=response.status_code >= 500)
    try:
        return response.json()
    except ValueError as exc:
        raise GraphFailure("GRAPH_RESPONSE_INVALID", "Microsoft Graph 返回格式异常。", transient=True) from exc


def _record_account_failure(account: CodexOutlookAccount, failure: GraphFailure) -> None:
    account.last_tested_at = _now()
    account.last_error_code = failure.code
    account.last_error = failure.summary
    account.consecutive_failures = int(account.consecutive_failures or 0) + 1
    if failure.code in {"INVALID_GRANT", "GRAPH_AUTH_FAILED"} or account.consecutive_failures >= 3:
        account.status = "quarantined"
        account.locked_until = None
        account.lock_session_id = None
        _send_immediate_alert(
            "AUTH_QUARANTINED",
            f"Outlook 授权已隔离：{_mask_email(account.email_address)}",
            "请在邀请助手的账号池中重新授权该邮箱。",
            account=account,
        )


def _record_account_success(account: CodexOutlookAccount) -> None:
    now = _now()
    account.last_tested_at = now
    account.last_success_at = now
    account.last_error = None
    account.last_error_code = None
    account.consecutive_failures = 0


def _send_immediate_alert(kind: str, subject: str, body: str, task=None, account=None) -> None:
    if not _invite_alerts_enabled():
        return
    now = _now()
    last_alerted = task.last_alerted_at if task else account.last_alerted_at if account else None
    if last_alerted and last_alerted >= now - timedelta(minutes=60):
        return
    if CodexInviteEvent.query.filter(
        CodexInviteEvent.action == f"alert:{kind}",
        CodexInviteEvent.created_at >= now - timedelta(minutes=60),
    ).first():
        return
    try:
        config = alert_config_from_env()
        message = EmailMessage()
        message["Subject"] = f"[Codex 邀请助手] {subject}"[:160]
        message["From"] = config.smtp_username
        message["To"] = ", ".join(config.recipients)
        message.set_content("\n".join([
            body,
            "",
            "请登录邀请助手工作台处理。",
            "本邮件不包含 token、验证码、邀请链接或完整邮箱地址。",
        ]))
        send_email_message(message, config)
        if task:
            task.last_alerted_at = now
        if account:
            account.last_alerted_at = now
        _event(task, f"alert:{kind}", "info", message="已发送脱敏即时告警")
    except RuntimeError as exc:
        current_app.logger.warning("Codex invite alert is not configured: %s", kind)
    except Exception:
        current_app.logger.exception("Codex invite alert delivery failed: %s", kind)


def _serialize_account(account: CodexOutlookAccount) -> dict:
    return {
        "id": account.id,
        "email": account.email_address,
        "emailMasked": _mask_email(account.email_address),
        "status": account.status,
        "lockedUntil": _iso(account.locked_until),
        "lastTestedAt": _iso(account.last_tested_at),
        "lastSuccessAt": _iso(account.last_success_at),
        "lastUsedAt": _iso(account.last_used_at),
        "failureCount": int(account.consecutive_failures or 0),
        "lastErrorCode": account.last_error_code,
        "recovery": "重新授权" if account.status == "quarantined" else None,
    }


def _serialize_task(task: CodexInviteTask, include_sensitive: bool = False) -> dict:
    payload = {
        "id": task.id,
        "state": task.state,
        "note": task.note or "",
        "accountId": task.account_id,
        "email": task.account.email_address,
        "emailMasked": _mask_email(task.account.email_address),
        "createdAt": _iso(task.created_at),
        "updatedAt": _iso(task.updated_at),
        "expiresAt": _iso(task.expires_at),
        "nextCheckAt": _iso(task.next_check_at),
        "lastCheckedAt": _iso(task.last_checked_at),
        "mailReceivedAt": _iso(task.mail_received_at),
        "acceptedAt": _iso(task.accepted_at),
        "confirmedAt": _iso(task.confirmed_at),
        "checkAttempts": int(task.check_attempts or 0),
        "lastErrorCode": task.last_error_code,
        "lastErrorSummary": task.last_error_summary,
    }
    if include_sensitive and task.state in {"AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD"}:
        payload["inviteUrl"] = task.invite_url or None
        payload["verificationCode"] = task.verification_code or None
    return payload


def _release_account(task: CodexInviteTask) -> None:
    account = task.account
    if account.status == "locked" and account.lock_session_id == task.id:
        account.status = "available"
        account.locked_until = None
        account.lock_session_id = None


def _mark_account_used(task: CodexInviteTask) -> None:
    account = task.account
    account.status = "used"
    account.locked_until = None
    account.lock_session_id = None
    account.last_used_at = _now()


def _poll_delay(attempts: int) -> int:
    return POLL_DELAYS[min(max(int(attempts or 1) - 1, 0), len(POLL_DELAYS) - 1)]


def _expire_stale_locks(now: datetime) -> int:
    expired = 0
    accounts = CodexOutlookAccount.query.filter(
        CodexOutlookAccount.status == "locked",
        CodexOutlookAccount.locked_until.isnot(None),
        CodexOutlookAccount.locked_until <= now,
    ).all()
    for account in accounts:
        task = db.session.get(CodexInviteTask, account.lock_session_id) if account.lock_session_id else None
        if task and task.state in {"WAITING_SEND", "MONITORING", "AWAITING_OFFICIAL"}:
            task.state = "EXPIRED"
            task.completed_at = now
            task.updated_at = now
            task.last_error_code = "TASK_LOCK_EXPIRED"
            task.last_error_summary = "页面长时间未监测，账号锁已到期"
            task.clear_sensitive_fields()
            _event(task, "task_lock_expired", "warning", "TASK_LOCK_EXPIRED", "账号锁到期，任务已结束")
            _send_immediate_alert("TASK_TIMEOUT", "邀请任务锁已超时", "页面长时间未监测，任务已结束并释放邮箱。", task=task)
        account.status = "available"
        account.locked_until = None
        account.lock_session_id = None
        expired += 1
    return expired


def _find_invite_message(task: CodexInviteTask, access_token: str) -> dict | None:
    next_page = "/me/messages"
    params = {
        "$top": "100",
        "$select": "id,subject,receivedDateTime,from,body,bodyPreview",
        "$orderby": "receivedDateTime desc",
    }
    visited_pages = set()
    while next_page and next_page not in visited_pages:
        visited_pages.add(next_page)
        payload = _graph_get(next_page, access_token, params=params)
        params = None
        for message in payload.get("value", []):
            message_id = str(message.get("id") or "")[:512]
            if not message_id or message_id == task.source_message_id:
                continue
            if CodexInviteTask.query.filter(
                CodexInviteTask.id != task.id,
                CodexInviteTask.source_message_id == message_id,
            ).first():
                continue
            sender = (((message.get("from") or {}).get("emailAddress") or {}).get("address") or "")
            subject = str(message.get("subject") or "")
            if not _allowed_sender(sender) or not any(marker in subject.lower() for marker in SUBJECT_MARKERS):
                continue
            try:
                received = datetime.fromisoformat(str(message.get("receivedDateTime") or "").replace("Z", "+00:00"))
            except ValueError:
                continue
            body = unescape(str(((message.get("body") or {}).get("content")) or message.get("bodyPreview") or ""))
            urls = [item.rstrip(".,);]") for item in URL_PATTERN.findall(body)]
            invite_url = next((item for item in urls if _allowed_invite_url(item)), "")
            code = ""
            for match in CODE_PATTERN.finditer(re.sub(r"<[^>]+>", " ", body)):
                candidate = match.group(1)
                if any(char.isdigit() for char in candidate):
                    code = candidate
                    break
            if invite_url or code:
                return {"id": message_id, "received": received, "url": invite_url, "code": code}
        next_page = str(payload.get("@odata.nextLink") or "")
    return None


def _parse_import(text: str) -> list[dict]:
    rows = []
    for index, raw in enumerate(str(text or "").splitlines()):
        line = raw.strip()
        if not line:
            continue
        parts = line.split("----", 3) if "----" in line else re.split(r"[\t,;]", line, maxsplit=1)
        if len(parts) == 4:
            email, _legacy_password, tenant, token = (part.strip() for part in parts)
        elif len(parts) == 2:
            email, token = (part.strip() for part in parts)
            tenant = ""
        else:
            rows.append({"index": index, "valid": False, "errorCode": "FORMAT_INVALID"})
            continue
        email = email.lower()
        if not EMAIL_PATTERN.match(email) or len(token) < 20:
            rows.append({"index": index, "emailMasked": _mask_email(email), "valid": False, "errorCode": "CREDENTIAL_INVALID"})
            continue
        existing = CodexOutlookAccount.query.filter_by(email_address=email).first()
        rows.append({
            "index": index,
            "email": email,
            "emailMasked": _mask_email(email),
            "tenant": tenant[:120],
            "token": token,
            "valid": True,
            "action": "update" if existing else "create",
            "accountId": existing.id if existing else None,
        })
    return rows


def create_codex_invite_blueprint(limiter) -> Blueprint:
    blueprint = Blueprint("codex_invite", __name__)

    @blueprint.before_request
    def require_feature_enabled():
        if current_app.config.get("CODEX_INVITE_ENABLED", False):
            return None
        if request.path.startswith("/api/codex-invite/"):
            return _error("NOT_FOUND", "资源不存在。", 404)
        abort(404)

    @blueprint.before_request
    def protect_write_api():
        if not request.path.startswith("/api/codex-invite/") or request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        if current_app.testing and not current_app.config.get("WTF_CSRF_ENABLED", True):
            return None
        denied = _require_api_owner()
        if denied:
            return denied
        if not _valid_csrf_token(request.headers.get("X-CSRFToken", "")):
            return _error(
                "CSRF_INVALID",
                "安全校验失败或页面已过期。",
                400,
                "工作台将自动更新安全令牌并重试。",
            )
        return None

    @blueprint.after_request
    def private_headers(response):
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @blueprint.get("/codex-invite")
    def workbench():
        if not current_user.is_authenticated:
            return redirect(url_for("login", next=request.path))
        if not _is_owner():
            abort(404)
        return render_template("codex_invite.html")

    @blueprint.get("/codex-invite/outlook/connect")
    @limiter.limit("10 per hour")
    def outlook_connect():
        if not current_user.is_authenticated:
            return redirect(url_for("login", next=request.path))
        if not _is_owner():
            abort(404)
        try:
            config = _oauth_config()
        except RuntimeError:
            return _error("GRAPH_CONFIG_MISSING", "Microsoft Graph 尚未配置。", 503, "在 Render 配置 Graph 环境变量。")
        state = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        session["codex_oauth"] = {"state": state, "verifier": verifier, "created": _now().timestamp()}
        from urllib.parse import urlencode
        return redirect(config["authorize_url"] + "?" + urlencode({
            "client_id": config["client_id"],
            "response_type": "code",
            "redirect_uri": config["redirect_uri"],
            "response_mode": "query",
            "scope": "Mail.Read User.Read offline_access",
            "state": state,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }))

    @blueprint.get("/codex-invite/outlook/callback")
    @limiter.limit("20 per hour")
    def outlook_callback():
        if not current_user.is_authenticated:
            return redirect(url_for("login", next=request.path))
        if not _is_owner():
            abort(404)
        oauth = session.pop("codex_oauth", None) or {}
        if (
            not oauth
            or not secrets.compare_digest(str(oauth.get("state") or ""), str(request.args.get("state") or ""))
            or float(oauth.get("created") or 0) < (_now() - timedelta(minutes=10)).timestamp()
        ):
            return _error("OAUTH_STATE_INVALID", "OAuth 状态无效或已过期。", 400, "返回工作台重新授权。")
        if not request.args.get("code"):
            return _error("OAUTH_DENIED", "Microsoft 授权未完成。", 400, "返回工作台重新授权。")
        try:
            config = _oauth_config()
            response = requests.post(config["token_url"], data={
                "client_id": config["client_id"], "client_secret": config["client_secret"],
                "grant_type": "authorization_code", "code": request.args["code"],
                "redirect_uri": config["redirect_uri"], "code_verifier": oauth["verifier"],
                "scope": "Mail.Read User.Read offline_access",
            }, timeout=_http_timeout())
            payload = response.json() if "json" in response.headers.get("content-type", "").lower() else {}
            if response.status_code >= 400 or not payload.get("refresh_token") or not payload.get("access_token"):
                raise GraphFailure("OAUTH_EXCHANGE_FAILED", "Microsoft 授权交换失败。")
            profile = _graph_get("/me", payload["access_token"], params={"$select": "mail,userPrincipalName"})
            email = str(profile.get("mail") or profile.get("userPrincipalName") or "").strip().lower()
            if not EMAIL_PATTERN.match(email):
                raise GraphFailure("GRAPH_PROFILE_INVALID", "Microsoft 账号未返回有效邮箱。")
            account = CodexOutlookAccount.query.filter_by(email_address=email).first()
            if account is None:
                account = CodexOutlookAccount(email_address=email, encrypted_refresh_token=encrypt_secret(payload["refresh_token"]))
                db.session.add(account)
            else:
                account.encrypted_refresh_token = encrypt_secret(payload["refresh_token"])
                if account.status in {"quarantined", "disabled"}:
                    account.status = "available"
            account.tenant_id = config["tenant"]
            _record_account_success(account)
            account.updated_at = _now()
            _event(None, "oauth_connected", "success", message=f"已接入 {_mask_email(email)}")
            db.session.commit()
            return redirect(url_for("codex_invite.workbench", connected="1"))
        except (GraphFailure, requests.RequestException) as exc:
            db.session.rollback()
            current_app.logger.warning("Outlook OAuth callback failed: %s", getattr(exc, "code", "network"))
            return _error("OAUTH_EXCHANGE_FAILED", "Microsoft 授权未能保存。", 502, "返回工作台重新授权。")

    @blueprint.get("/api/codex-invite/summary")
    @limiter.limit("120 per minute")
    def summary():
        denied = _require_api_owner()
        if denied:
            return denied
        tasks = CodexInviteTask.query.order_by(CodexInviteTask.created_at.desc()).limit(200).all()
        accounts = CodexOutlookAccount.query.order_by(CodexOutlookAccount.id.asc()).all()
        available_count = sum(account.status == "available" for account in accounts)
        quarantined_count = sum(account.status == "quarantined" for account in accounts)
        priorities = []
        if available_count == 0:
            priorities.append({"code": "POOL_EMPTY", "level": "critical", "message": "账号池没有可分配邮箱，请先接入或修复 Outlook。"})
        if quarantined_count:
            priorities.append({"code": "AUTH_QUARANTINED", "level": "critical", "message": f"有 {quarantined_count} 个 Outlook 授权已隔离，请重新授权。"})
        expired_count = sum(task.state == "EXPIRED" for task in tasks)
        if expired_count:
            priorities.append({"code": "TASK_TIMEOUT", "level": "warning", "message": f"有 {expired_count} 个任务已超时，请检查邀请发送情况。"})
        official_count = sum(task.state in {"AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD"} for task in tasks)
        if official_count:
            priorities.append({"code": "OFFICIAL_CONFIRMATION", "level": "action", "message": f"有 {official_count} 个任务等待你在官方界面确认。"})
        monitoring_count = sum(task.state in {"WAITING_SEND", "MONITORING"} for task in tasks)
        if monitoring_count:
            priorities.append({"code": "MONITORING", "level": "info", "message": f"正在处理 {monitoring_count} 个邀请任务。"})
        return _ok({
            "counts": {
                "actionRequired": sum(task.state in {"AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD", "FAILED", "EXPIRED"} for task in tasks),
                "monitoring": sum(task.state in {"WAITING_SEND", "MONITORING"} for task in tasks),
                "availableAccounts": available_count,
                "quarantinedAccounts": quarantined_count,
            },
            "priorities": priorities,
            "tasks": [_serialize_task(task, include_sensitive=True) for task in tasks],
            "accounts": [_serialize_account(account) for account in accounts],
            "oauthConfigured": bool(os.environ.get("MS_GRAPH_CLIENT_ID") and os.environ.get("MS_GRAPH_CLIENT_SECRET")),
            "csrfToken": _issue_csrf_token(),
        })

    @blueprint.get("/api/codex-invite/csrf")
    @limiter.limit("30 per minute")
    def refresh_csrf():
        denied = _require_api_owner()
        if denied:
            return denied
        return _ok({"csrfToken": _issue_csrf_token()})

    @blueprint.post("/api/codex-invite/tasks")
    @limiter.limit("20 per hour")
    def create_task():
        denied = _require_api_owner()
        if denied:
            return denied
        now = _now()
        try:
            _expire_stale_locks(now)
            query = CodexOutlookAccount.query.filter(CodexOutlookAccount.status == "available")
            query = query.order_by(case((CodexOutlookAccount.last_used_at.is_(None), 0), else_=1), CodexOutlookAccount.last_used_at.asc(), CodexOutlookAccount.id.asc())
            if db.engine.dialect.name == "postgresql":
                query = query.with_for_update(skip_locked=True)
            account = query.first()
            if not account:
                _send_immediate_alert("POOL_EMPTY", "Outlook 账号池已耗尽", "当前没有可分配的健康 Outlook 账号。")
                db.session.commit()
                return _error("ACCOUNT_POOL_EMPTY", "没有可用 Outlook 账号。", 409, "接入新账号或修复隔离账号。")
            task = CodexInviteTask(
                account=account,
                created_by_id=current_user.id,
                state="WAITING_SEND",
                note=str((request.get_json(silent=True) or {}).get("note") or "")[:255] or None,
                created_at=now,
                updated_at=now,
                expires_at=now + timedelta(hours=int(os.environ.get("CODEX_INVITE_TASK_TTL_HOURS", "24"))),
            )
            db.session.add(task)
            db.session.flush()
            account.status = "locked"
            account.lock_session_id = task.id
            account.locked_until = now + timedelta(minutes=TASK_LOCK_MINUTES)
            account.updated_at = now
            _event(task, "task_created", "success", message=f"已分配 {_mask_email(account.email_address)}")
            db.session.commit()
            return _ok(_serialize_task(task), 201)
        except OperationalError:
            db.session.rollback()
            return _error("ALLOCATION_BUSY", "账号正在被其他任务分配。", 409, "稍后重试。")

    @blueprint.get("/api/codex-invite/tasks/<task_id>")
    @limiter.limit("120 per minute")
    def get_task(task_id):
        denied = _require_api_owner()
        if denied:
            return denied
        task = db.session.get(CodexInviteTask, task_id)
        return _ok(_serialize_task(task, True)) if task else _error("TASK_NOT_FOUND", "任务不存在。", 404)

    @blueprint.post("/api/codex-invite/tasks/<task_id>/check")
    @limiter.limit("60 per minute")
    def check_task(task_id):
        denied = _require_api_owner()
        if denied:
            return denied
        task = db.session.get(CodexInviteTask, task_id)
        if not task:
            return _error("TASK_NOT_FOUND", "任务不存在。", 404)
        now = _now()
        if task.state not in {"WAITING_SEND", "MONITORING"}:
            return _error("TASK_NOT_MONITORING", "当前任务无需查信。", 409)
        if now >= task.expires_at:
            task.state, task.completed_at, task.updated_at = "EXPIRED", now, now
            task.clear_sensitive_fields()
            _release_account(task)
            _event(task, "task_expired", "warning", "TASK_EXPIRED", "任务超时，邮箱已释放")
            _send_immediate_alert("TASK_TIMEOUT", "邀请任务已超时", "任务等待邮件超过有效期，未使用邮箱已释放。", task=task)
            db.session.commit()
            return _error("TASK_EXPIRED", "任务已超时。", 409, "检查邀请是否发送正确后创建新任务。")
        if task.next_check_at and now < task.next_check_at:
            retry = max(1, int((task.next_check_at - now).total_seconds()))
            return _error("CHECK_TOO_EARLY", "尚未到下次检查时间。", 429, f"{retry} 秒后重试。")
        task.state = "MONITORING"
        task.check_attempts = int(task.check_attempts or 0) + 1
        task.last_checked_at = now
        task.updated_at = now
        task.account.locked_until = now + timedelta(minutes=TASK_LOCK_MINUTES)
        try:
            token = _token_from_refresh(task.account)
            found = _find_invite_message(task, token)
            _record_account_success(task.account)
            if found:
                task.source_message_id = found["id"]
                task.mail_received_at = found["received"].astimezone(timezone.utc).replace(tzinfo=None)
                task.set_invite_url(found["url"])
                task.set_verification_code(found["code"])
                task.state = "AWAITING_OFFICIAL"
                task.next_check_at = None
                _event(task, "invite_mail_found", "success", message="已找到并校验邀请邮件，等待官方确认")
            else:
                delay = _poll_delay(task.check_attempts)
                task.next_check_at = now + timedelta(seconds=delay)
                _event(task, "mail_checked", "info", message="未发现符合条件的新邀请邮件")
            db.session.commit()
            data = _serialize_task(task, True)
            data["retryAfter"] = _poll_delay(task.check_attempts) if not found else None
            return _ok(data)
        except GraphFailure as failure:
            _record_account_failure(task.account, failure)
            task.last_error_code = failure.code
            task.last_error_summary = failure.summary
            retry = failure.retry_after or _poll_delay(task.check_attempts)
            task.next_check_at = now + timedelta(seconds=retry)
            if task.account.status == "quarantined":
                task.state, task.completed_at = "FAILED", now
                task.clear_sensitive_fields()
            _event(task, "mail_check_failed", "error", failure.code, failure.summary)
            db.session.commit()
            return _error(failure.code, failure.summary, 502 if failure.transient else 409, "重新授权或稍后重试。")

    @blueprint.post("/api/codex-invite/tasks/<task_id>/official-status")
    @limiter.limit("30 per hour")
    def official_status(task_id):
        denied = _require_api_owner()
        if denied:
            return denied
        task = db.session.get(CodexInviteTask, task_id)
        if not task:
            return _error("TASK_NOT_FOUND", "任务不存在。", 404)
        requested = str((request.get_json(silent=True) or {}).get("status") or "").lower()
        now = _now()
        if requested == "accepted_waiting_reward" and task.state == "AWAITING_OFFICIAL":
            task.state, task.accepted_at, task.updated_at = "ACCEPTED_WAITING_REWARD", now, now
            _mark_account_used(task)
            _event(task, "official_accepted", "success", message="管理员已在官方界面确认接受，等待奖励")
        elif requested == "confirmed" and task.state == "ACCEPTED_WAITING_REWARD":
            task.state, task.confirmed_at, task.completed_at, task.updated_at = "CONFIRMED", now, now, now
            task.clear_sensitive_fields()
            _mark_account_used(task)
            _event(task, "reward_confirmed", "success", message="管理员已在官方界面确认奖励到账")
        elif requested == "rejected" and task.state in {"AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD"}:
            was_accepted = task.state == "ACCEPTED_WAITING_REWARD"
            task.state, task.completed_at, task.updated_at = "FAILED", now, now
            task.last_error_code, task.last_error_summary = "OFFICIAL_REJECTED", "官方状态未通过"
            task.clear_sensitive_fields()
            if was_accepted:
                _mark_account_used(task)
            else:
                _release_account(task)
            _event(task, "official_rejected", "warning", "OFFICIAL_REJECTED", "管理员确认官方状态未通过")
        else:
            return _error("STATE_TRANSITION_INVALID", "当前状态不允许此操作。", 409)
        db.session.commit()
        return _ok(_serialize_task(task, True))

    @blueprint.post("/api/codex-invite/tasks/<task_id>/cancel")
    @limiter.limit("30 per hour")
    def cancel_task(task_id):
        denied = _require_api_owner()
        if denied:
            return denied
        task = db.session.get(CodexInviteTask, task_id)
        if not task:
            return _error("TASK_NOT_FOUND", "任务不存在。", 404)
        if task.state not in {"WAITING_SEND", "MONITORING", "AWAITING_OFFICIAL"}:
            return _error("STATE_TRANSITION_INVALID", "任务已接受或已终结，不能取消。", 409)
        now = _now()
        task.state, task.completed_at, task.updated_at = "CANCELLED", now, now
        task.clear_sensitive_fields()
        _release_account(task)
        _event(task, "task_cancelled", "warning", message="任务已取消，未使用邮箱已释放")
        db.session.commit()
        return _ok(_serialize_task(task))

    @blueprint.post("/api/codex-invite/accounts/import/preview")
    @limiter.limit("20 per hour")
    def import_preview():
        denied = _require_api_owner()
        if denied:
            return denied
        rows = _parse_import(str((request.get_json(silent=True) or {}).get("text") or ""))
        return _ok({"rows": [{key: value for key, value in row.items() if key not in {"token", "email", "tenant"}} for row in rows]})

    @blueprint.post("/api/codex-invite/accounts/import")
    @limiter.limit("10 per hour")
    def import_accounts():
        denied = _require_api_owner()
        if denied:
            return denied
        payload = request.get_json(silent=True) or {}
        selected = {int(value) for value in payload.get("selected", []) if str(value).isdigit()}
        rows = [row for row in _parse_import(str(payload.get("text") or "")) if row.get("valid") and row["index"] in selected]
        results = []
        for row in rows:
            account = CodexOutlookAccount.query.filter_by(email_address=row["email"]).first()
            candidate = account or CodexOutlookAccount(email_address=row["email"], encrypted_refresh_token=encrypt_secret(row["token"]))
            original_token = candidate.encrypted_refresh_token
            candidate.encrypted_refresh_token = encrypt_secret(row["token"])
            candidate.tenant_id = row["tenant"] or candidate.tenant_id
            try:
                token = _token_from_refresh(candidate)
                profile = _graph_get("/me", token, params={"$select": "mail,userPrincipalName"})
                profile_email = str(profile.get("mail") or profile.get("userPrincipalName") or "").lower()
                if profile_email and profile_email != row["email"]:
                    raise GraphFailure("ACCOUNT_MISMATCH", "授权账号与导入邮箱不一致。")
                _record_account_success(candidate)
                if account is None:
                    candidate.status = "available"
                    db.session.add(candidate)
                elif candidate.status == "quarantined":
                    candidate.status = "available"
                candidate.updated_at = _now()
                results.append({"index": row["index"], "ok": True, "emailMasked": row["emailMasked"]})
            except GraphFailure as failure:
                candidate.encrypted_refresh_token = original_token
                results.append({"index": row["index"], "ok": False, "emailMasked": row["emailMasked"], "errorCode": failure.code})
        _event(None, "accounts_imported", "success", message=f"批量接入完成：成功 {sum(item['ok'] for item in results)} 条")
        db.session.commit()
        return _ok({"results": results})

    @blueprint.post("/api/codex-invite/accounts/<int:account_id>/test")
    @limiter.limit("60 per hour")
    def test_account(account_id):
        denied = _require_api_owner()
        if denied:
            return denied
        account = db.session.get(CodexOutlookAccount, account_id)
        if not account:
            return _error("ACCOUNT_NOT_FOUND", "账号不存在。", 404)
        try:
            token = _token_from_refresh(account)
            _graph_get("/me", token, params={"$select": "id"})
            _record_account_success(account)
            if account.status == "quarantined":
                account.status = "available"
            account.updated_at = _now()
            _event(None, "account_tested", "success", message=f"健康检查通过 {_mask_email(account.email_address)}")
            db.session.commit()
            return _ok(_serialize_account(account))
        except GraphFailure as failure:
            _record_account_failure(account, failure)
            _event(None, "account_test_failed", "error", failure.code, f"健康检查失败 {_mask_email(account.email_address)}")
            db.session.commit()
            return _error(failure.code, failure.summary, 502 if failure.transient else 409, "重新授权或稍后重试。")

    @blueprint.patch("/api/codex-invite/accounts/<int:account_id>")
    @limiter.limit("30 per hour")
    def update_account(account_id):
        denied = _require_api_owner()
        if denied:
            return denied
        account = db.session.get(CodexOutlookAccount, account_id)
        if not account:
            return _error("ACCOUNT_NOT_FOUND", "账号不存在。", 404)
        payload = request.get_json(silent=True) or {}
        requested = str(payload.get("status") or "")
        if requested not in ACCOUNT_STATES:
            return _error("ACCOUNT_STATUS_INVALID", "账号状态无效。", 400)
        if account.status == "locked" and requested == "available" and not payload.get("release"):
            return _error("ACCOUNT_LOCKED", "账号正被任务使用。", 409, "仅在确认任务未使用时选择释放。")
        if account.status == "used" and requested == "available":
            return _error("ACCOUNT_ALREADY_USED", "已接受邀请的邮箱不能重新分配。", 409)
        if requested == "available" and payload.get("release"):
            active = CodexInviteTask.query.filter_by(account_id=account.id).filter(CodexInviteTask.state.in_(ACTIVE_STATES)).first()
            if active:
                return _error("ACTIVE_TASK_EXISTS", "该账号仍有活动任务。", 409, "先取消对应任务。")
            account.locked_until = None
            account.lock_session_id = None
        account.status = requested
        account.updated_at = _now()
        _event(None, "account_updated", "warning", message=f"账号状态改为 {requested}：{_mask_email(account.email_address)}")
        db.session.commit()
        return _ok(_serialize_account(account))

    return blueprint


def cleanup_codex_invites(now: datetime | None = None, retention_days: int = 30) -> dict:
    now = now or _now()
    expired = 0
    for task in CodexInviteTask.query.filter(CodexInviteTask.state.in_(["WAITING_SEND", "MONITORING", "AWAITING_OFFICIAL"]), CodexInviteTask.expires_at <= now).all():
        task.state, task.completed_at, task.updated_at = "EXPIRED", now, now
        task.clear_sensitive_fields()
        _release_account(task)
        db.session.add(CodexInviteEvent(task=task, action="task_expired", status="warning", error_code="TASK_EXPIRED", message="日常维护标记任务超时"))
        _send_immediate_alert("TASK_TIMEOUT", "邀请任务已超时", "邀请任务超过有效期，未使用邮箱已释放。", task=task)
        expired += 1
    terminal = CodexInviteTask.query.filter(CodexInviteTask.state.in_(TERMINAL_STATES)).all()
    for task in terminal:
        task.clear_sensitive_fields()
    cutoff = now - timedelta(days=max(1, retention_days))
    old_ids = [row.id for row in CodexInviteTask.query.filter(CodexInviteTask.completed_at.isnot(None), CodexInviteTask.completed_at < cutoff).all()]
    deleted_events = 0
    deleted_tasks = 0
    if old_ids:
        deleted_events = CodexInviteEvent.query.filter(CodexInviteEvent.task_id.in_(old_ids)).delete(synchronize_session=False)
        deleted_tasks = CodexInviteTask.query.filter(CodexInviteTask.id.in_(old_ids)).delete(synchronize_session=False)
    db.session.commit()
    return {"expired": expired, "deleted_tasks": int(deleted_tasks), "deleted_events": int(deleted_events)}


def send_codex_daily_digest(now: datetime | None = None) -> bool:
    if not _invite_alerts_enabled():
        return False
    now = now or _now()
    since = now - timedelta(days=1)
    counts = {
        state: CodexInviteTask.query.filter(CodexInviteTask.state == state, CodexInviteTask.updated_at >= since).count()
        for state in ("CONFIRMED", "AWAITING_OFFICIAL", "ACCEPTED_WAITING_REWARD", "FAILED", "EXPIRED")
    }
    account_counts = {state: CodexOutlookAccount.query.filter_by(status=state).count() for state in ACCOUNT_STATES}
    config = alert_config_from_env()
    message = EmailMessage()
    message["Subject"] = "[Codex 邀请助手] 每日维护摘要"
    message["From"] = config.smtp_username
    message["To"] = ", ".join(config.recipients)
    message.set_content("\n".join([
        "过去 24 小时邀请任务摘要：",
        f"已确认奖励：{counts['CONFIRMED']}",
        f"等待官方确认：{counts['AWAITING_OFFICIAL']}",
        f"已接受待奖励：{counts['ACCEPTED_WAITING_REWARD']}",
        f"失败/超时：{counts['FAILED'] + counts['EXPIRED']}",
        "",
        "Outlook 账号池：" + "，".join(f"{state} {count}" for state, count in sorted(account_counts.items())),
        "",
        "摘要不包含 token、验证码、邀请链接或完整邮箱地址。",
    ]))
    send_email_message(message, config)
    return True
