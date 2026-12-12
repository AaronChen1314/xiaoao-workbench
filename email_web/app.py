from __future__ import annotations

import base64
import csv
import io
import json
import os
import poplib
import queue
import re
import threading
import time
import hashlib
import hmac
import secrets
from collections import Counter, deque
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from flask import g, has_request_context, Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, stream_with_context, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import LoginManager, current_user, login_required, login_user, logout_user
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf
from sqlalchemy import event, exists, or_, and_, select, text, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import selectinload, joinedload
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from backup_utils import (
    backup_filename,
    compact_backup_filename,
    dumps_backup,
    load_backup_file,
    make_backup_payload,
    restore_backup_payload,
    validate_backup_payload,
)
from core.extractor import fetch_latest_verification_code
from fetch_guidance import attach_guidance
from fetch_failure_alerts import deliver_pending_alerts, record_fetch_result, validate_alert_email
from user_import import import_user_rows, read_user_rows
from gateway import gateway_bp, gateway_chat_completions, gateway_models, is_gateway_operator
from maintenance_status import (
    calculate_protection_health,
    github_login_url,
    github_repository_url,
    next_scheduled_run,
    next_weekly_run,
)
from models import (
    AuditDailyStat,
    AuditHistoryStat,
    AuditHistoryCoverage,
    AuditLog,
    EmailConfig,
    FetchFailureAlertState,
    UserFetchFailureState,
    GatewayAPIKey,
    GatewayRateWindow,
    GatewayRoute,
    GatewayUpstream,
    GatewayUsage,
    LogManager,
    MaintenanceRun,
    SYSTEM_ADMIN_USERNAME,
    User,
    Team,
    MeetingAccess,
    MeetingAuthAccess,
    MeetingBooking,
    MeetingChange,
    MeetingSeries,
    MeetingRecipient,
    MeetingPreference,
    MeetingSettings,
    MeetingNotification,
    QQUserBinding,
    MeetingContact,
    MeetingContactLink,
    QQAssistantSession,
    QQActionRequest,
    QQNotificationDelivery,
    SecretaryMemo,
    SecretaryPreference,
    SecretaryDelivery,
    AccountActivation,
    SecretaryRequest,
    TeamAdminApplication,
    TeamJoinRequest,
    TeamOnboardingState,
    MeetingCredential,
    MeetingCredentialGrant,
    TeamInviteCode,
    db,
    db_proxy,
    get_database_metrics,
    init_app_database,
    select_accessible_emails,
    validate_production_secrets,
)
from models import user_email_permissions
from meeting_provider import TencentMeetingProvider, MeetingProviderError
from meeting_titles import meeting_title
from error_pages import register as register_error_pages, render_http_error
from permissions_catalog import (
    clear_request_permission_cache,
    parse_invite_permissions_json,
    summarize_permissions,
    user_has_permission,
)

from extraction_protection import (
    POLICY as EXTRACTION_POLICY, PROTECTION_BLOCKED, PROTECTION_NOTICE, PROTECTION_STATUSES,
    deny_extraction, device_key,
    extraction_disabled, recent_extraction_records, recent_extraction_stats, reject_extraction, set_device_cookie, restriction_expiry,
)

load_dotenv()

validate_production_secrets()
app = Flask(__name__)
if os.environ.get('TRUST_PROXY_HEADERS', 'false').lower() == 'true':
    # Only enable behind the managed, loopback-only Nginx upstream. Nginx
    # overwrites both headers; never trust forwarded host/prefix from clients.
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=0, x_port=0, x_prefix=0)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "fallback_dev_key_change_me")
app.config["WTF_CSRF_TIME_LIMIT"] = 3600
app.config["CODEX_INVITE_ENABLED"] = os.environ.get("CODEX_INVITE_ENABLED", "false").lower() == "true"
app.config["TENCENT_MEETING_ENABLED"] = os.environ.get("TENCENT_MEETING_ENABLED", "false").lower() == "true"
app.config["MEETING_V2_ENABLED"] = os.environ.get("MEETING_V2_ENABLED", "false").lower() == "true"
app.config["MEETING_EMAIL_NOTIFICATION_ENABLED"] = os.environ.get("MEETING_EMAIL_NOTIFICATION_ENABLED", "false").lower() == "true"
app.config["QQ_ASSISTANT_ENABLED"] = os.environ.get("QQ_ASSISTANT_ENABLED", "false").lower() == "true"
app.config["QQ_ASSISTANT_GROUP_ENABLED"] = os.environ.get("QQ_ASSISTANT_GROUP_ENABLED", "false").lower() == "true"
app.config["WEB_ASSISTANT_ENABLED"] = os.environ.get("WEB_ASSISTANT_ENABLED", "true").lower() == "true"
app.config["QQ_SELF_BIND_ENABLED"] = os.environ.get("QQ_SELF_BIND_ENABLED", "true").lower() == "true"
app.config["WEB_PUSH_ENABLED"] = os.environ.get("WEB_PUSH_ENABLED", "true").lower() == "true"
app.config["MEETING_SERIES_ENABLED"] = os.environ.get("MEETING_SERIES_ENABLED", "false").lower() == "true"
app.config["BACKGROUND_VIDEO_ENABLED"] = os.environ.get("BACKGROUND_VIDEO_ENABLED", "false").lower() == "true"
app.config["FULL_BACKUP_EXPORT_ENABLED"] = os.environ.get("FULL_BACKUP_EXPORT_ENABLED", "false").lower() == "true"
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_BACKUP_UPLOAD_MB", "10")) * 1024 * 1024
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 86400
app.config["ALLOW_PASSWORDLESS_USER_LOGIN"] = os.environ.get("ALLOW_PASSWORDLESS_USER_LOGIN", "false").lower() == "true"
app.config["UNIFIED_THEME_ENABLED"] = os.environ.get("UNIFIED_THEME_ENABLED", "true").lower() == "true"
app.config["MODULE_MANAGEMENT_ENABLED"] = os.environ.get("MODULE_MANAGEMENT_ENABLED", "true").lower() == "true"
app.config["SECRETARY_TASKS_ENABLED"] = os.environ.get("SECRETARY_TASKS_ENABLED", "true").lower() == "true"
app.config["SECRETARY_CENTER_ENABLED"] = os.environ.get("SECRETARY_CENTER_ENABLED", "true").lower() == "true"
app.config["SECRETARY_AGENDA_ENABLED"] = os.environ.get("SECRETARY_AGENDA_ENABLED", "true").lower() == "true"
app.config["SUMMARY_CACHE_ENABLED"] = os.environ.get("SUMMARY_CACHE_ENABLED", "true").lower() == "true"
app.config["MEMBER_ORGANIZATION_ENABLED"] = os.environ.get("MEMBER_ORGANIZATION_ENABLED", "true").lower() == "true"
app.config["TEAM_ADMIN_INVITES_ENABLED"] = os.environ.get("TEAM_ADMIN_INVITES_ENABLED", "false").lower() == "true"
app.config["TEAM_HANDOFF_ENABLED"] = os.environ.get("TEAM_HANDOFF_ENABLED", "false").lower() == "true"
app.config["TEAM_HANDOFF_WRITES_ENABLED"] = os.environ.get("TEAM_HANDOFF_WRITES_ENABLED", "true").lower() == "true"
app.config["PRIVATE_WORKBENCH_ORIGIN"] = os.environ.get("PRIVATE_WORKBENCH_ORIGIN", "")
app.config["SYSTEM_STATUS_ENABLED"] = os.environ.get("SYSTEM_STATUS_ENABLED", "true").lower() == "true"
register_error_pages(app)
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=8)
app.config["SESSION_REFRESH_EACH_REQUEST"] = False
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", os.environ.get("RENDER", "false")).lower() == "true"
app.config["SINGLE_ACCOUNT_BROWSER_USERNAMES"] = frozenset(
    name.strip() for name in os.environ.get("SINGLE_ACCOUNT_BROWSER_USERNAMES", "").split(",") if name.strip()
)
app.config["SINGLE_ACCOUNT_BROWSER_MAX_AGE"] = 14 * 86400
if app.config["SESSION_COOKIE_SECURE"]:
    app.config["PREFERRED_URL_SCHEME"] = "https"
init_app_database(app)
csrf = CSRFProtect(app)
csrf.exempt(gateway_models)
csrf.exempt(gateway_chat_completions)

login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = "login"

limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["500 per day", "100 per hour"],
    storage_uri=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
)
app.register_blueprint(gateway_bp)
from secretary_web import create_blueprint as create_secretary_blueprint
app.register_blueprint(create_secretary_blueprint(limiter))
from ai_hub_web import create_blueprint as create_ai_hub_blueprint
app.register_blueprint(create_ai_hub_blueprint(limiter))
from system_status import create_blueprint as create_system_status_blueprint
app.register_blueprint(create_system_status_blueprint(limiter))

from codex_invite import create_codex_invite_blueprint

codex_invite_blueprint = create_codex_invite_blueprint(limiter)
csrf.exempt(codex_invite_blueprint)
app.register_blueprint(codex_invite_blueprint)

try:
    fetch_stream_max_concurrency = max(1, int(os.environ.get("FETCH_STREAM_MAX_CONCURRENCY", "2")))
except ValueError:
    fetch_stream_max_concurrency = 2
fetch_stream_slots = threading.BoundedSemaphore(fetch_stream_max_concurrency)
email_test_slot = threading.BoundedSemaphore(1)

mailbox_jobs = set()
mailbox_jobs_lock = threading.Lock()


def claim_mailbox(email_id):
    with mailbox_jobs_lock:
        if email_id in mailbox_jobs:
            return False
        mailbox_jobs.add(email_id)
        return True


def release_mailbox(email_id):
    with mailbox_jobs_lock:
        mailbox_jobs.discard(email_id)


def mailbox_busy_response():
    return jsonify(status="busy", message="该邮箱正在查询，完成后即可重新提取。"), 409


@app.before_request
def start_request_timer():
    request.environ["_request_started_at"] = time.monotonic()
    g.query_count = 0
    g.query_ms = 0.0


@app.before_request
def enforce_pending_team_admin_review():
    ep = request.endpoint or ""
    if request.path.startswith("/health/") or ep in {
        "logout",
        "static",
        "favicon_ico",
        "web_manifest",
        "service_worker_script",
        "signup_captcha_svg",
        "review_status",
        "formula_service.site_session",
        "health_live",
        "health_ready",
        "meeting_ready",
        "health_version",
    } or ep.startswith("ai_hub."):
        return None
    if not current_user.is_authenticated:
        return None
    if not (current_user.is_pending_team_admin or current_user.is_rejected_team_admin):
        return None
    if request.path.startswith("/api/"):
        return jsonify(error="团队管理员申请尚未审核通过，暂无法使用该接口。"), 403
    return redirect(url_for("review_status"))


def _should_skip_summary_cache_clear() -> bool:
    if getattr(request, "_qq_read_only", False):
        return True
    path = request.path or ""
    if path in {"/login", "/logout", "/api/formula/recognize", "/api/qqbot/events"}:
        return True
    if path.startswith("/api/secretary/") or path.startswith("/gateway/"):
        return True
    return False


def _notify_worker_lane(lane: str) -> None:
    try:
        from pg_notify import notify_lane
        notify_lane(lane)
    except ImportError:
        pass
    except Exception:
        app.logger.debug("pg_notify_emit_failed lane=%s", lane, exc_info=True)


@app.after_request
def log_slow_request(response):
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    if response.mimetype == 'text/html' and request.endpoint != 'static':
        # Login pages contain CSRF seeds; signed-in pages contain private data.
        # Apply at the origin so direct Nginx business routes retain this policy.
        response.headers['Cache-Control'] = 'private, no-store'
        response.vary.add('Cookie')
    if request.method in {"POST", "PUT", "PATCH", "DELETE"} and response.status_code < 400 and not _should_skip_summary_cache_clear():
        with _summary_cache_lock:
            _summary_cache.clear()
    started = request.environ.get("_request_started_at")
    if started is not None:
        try:
            slow_seconds = float(os.environ.get("SLOW_REQUEST_SECONDS", "1.0"))
        except ValueError:
            slow_seconds = 1.0
        elapsed = time.monotonic() - started
        if request.endpoint != "static" and request.path != "/health/live":
            path = request.url_rule.rule if request.url_rule else "unmatched"
            if path == "/admin":
                path += "?tab=" + (request.args.get("tab") or "users")
            with performance_lock:
                performance_samples.append({"path": path, "ms": elapsed * 1000,
                    "queries": g.get("query_count", 0), "sql_ms": g.get("query_ms", 0.0),
                    "at": datetime.now(BEIJING_TZ).strftime("%H:%M:%S")})
        if elapsed >= max(0.1, slow_seconds) and request.path != "/health/live":
            app.logger.warning(
                "slow_request method=%s path=%s status=%s elapsed_ms=%d",
                request.method,
                request.path,
                response.status_code,
                int(elapsed * 1000),
            )
    return response


performance_samples = deque(maxlen=200)
performance_lock = threading.Lock()


def performance_snapshot():
    with performance_lock:
        samples = list(performance_samples)
    paths = sorted({item["path"] for item in samples})
    routes = []
    for path in paths:
        items = [item for item in samples if item["path"] == path]
        times = sorted(item["ms"] for item in items)
        routes.append({"path": path, "count": len(items),
            "avg_ms": round(sum(times) / len(items), 1),
            "p95_ms": round(times[min(len(times) - 1, int(len(times) * .95))], 1),
            "avg_queries": round(sum(item["queries"] for item in items) / len(items), 1),
            "avg_sql_ms": round(sum(item["sql_ms"] for item in items) / len(items), 1)})
    return {"routes": routes, "samples": samples}


def before_query(conn, cursor, statement, parameters, context, executemany):
    context._query_started = time.monotonic()


def after_query(conn, cursor, statement, parameters, context, executemany):
    from database_health import record
    record(True)
    elapsed_ms = (time.monotonic() - context._query_started) * 1000
    if has_request_context():
        g.query_count = g.get("query_count", 0) + 1
        g.query_ms = g.get("query_ms", 0.0) + elapsed_ms
    if elapsed_ms >= 200:
        # Neither SQL text nor parameters are logged: both can contain secrets.
        operation = statement.lstrip().split(None, 1)[0].upper() if statement.strip() else "UNKNOWN"
        app.logger.warning("slow_query operation=%s elapsed_ms=%.1f", operation, elapsed_ms)


with app.app_context():
    event.listen(db.engine, "before_cursor_execute", before_query)
    event.listen(db.engine, "after_cursor_execute", after_query)
    def record_connection_failure(context):
        from sqlalchemy.exc import OperationalError, InterfaceError
        if context.is_disconnect or isinstance(context.sqlalchemy_exception, (OperationalError, InterfaceError)):
            from database_health import record
            record(False)
    event.listen(db.engine, "handle_error", record_connection_failure)


@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    if request.path in {"/api/meeting/bookings", "/api/meeting/instant", "/api/meeting/series"}:
        if request.method == "POST" and not current_user.is_authenticated:
            return jsonify(error="登录已过期。"), 401
    if request.path.startswith("/api/codex-invite/"):
        if not current_user.is_authenticated:
            return jsonify({
                "ok": False,
                "data": None,
                "error": {
                    "code": "AUTH_REQUIRED",
                    "message": "请先登录。",
                    "suggestion": "登录系统管理员账号后重试。",
                },
            }), 401
        if current_user.username != SYSTEM_ADMIN_USERNAME:
            return jsonify({
                "ok": False,
                "data": None,
                "error": {
                    "code": "NOT_FOUND",
                    "message": "请求的资源不存在。",
                    "suggestion": "检查地址后重试。",
                },
            }), 404
        return jsonify({
            "ok": False,
            "data": None,
            "error": {
                "code": "CSRF_INVALID",
                "message": "安全校验失败或页面已过期。",
                "suggestion": "刷新工作台后重试。",
            },
        }), 400
    if not app.config.get('FRIENDLY_ERROR_PAGES_ENABLED', True):
        return error.description, 400
    return render_http_error(error, csrf=True)


@app.errorhandler(429)
def handle_rate_limit(error):
    if request.path.startswith("/api/codex-invite/"):
        return jsonify({
            "ok": False,
            "data": None,
            "error": {
                "code": "RATE_LIMITED",
                "message": "操作过于频繁。",
                "suggestion": "稍后重试。",
            },
        }), 429
    return render_http_error(error)

BEIJING_TZ = ZoneInfo("Asia/Shanghai")


ADMIN_SECTIONS = {
    "members/accounts": ("users", "账号恢复与密码重置", "members"),
    "members/teams": ("hierarchy", "团队层级", "members"),
    "mail/settings": ("emails", "邮箱配置与授权码", "mail"),
    "mail/activity": ("logs", "提取记录与异常", "mail"),
    "mail/analytics": ("analytics", "使用统计", "mail"),
    "mail/follow-up": ("followup", "待跟进用户", "mail"),
    "operations/alerts": ("alerts", "告警邮箱", "operations"),
    "operations/backup": ("backup", "数据保护", "operations"),
    "operations/performance": ("performance", "性能诊断", "operations"),
}
ADMIN_TAB_PANELS = {tab: path for path, (tab, _, _) in ADMIN_SECTIONS.items()}


def admin_redirect(tab: str | None = None):
    return redirect(url_for("admin", tab=tab) if tab else url_for("admin"))


def passwordless_user_login_allowed(user):
    return bool(app.config.get("ALLOW_PASSWORDLESS_USER_LOGIN") and user
        and user.role == "user" and not user.is_admin and user.needs_password_setup
        and getattr(user, "registration_source", "legacy") == "legacy")


def single_account_browser_cookie():
    prefix = "__Host-" if app.config["SESSION_COOKIE_SECURE"] else ""
    return f"{prefix}login-browser-policy"


def single_account_browser_serializer():
    return URLSafeTimedSerializer(app.secret_key, salt="login-browser-policy-v1")


def single_account_browser_marker(username):
    return hmac.new(app.secret_key.encode(), f"login-browser-account:{username}".encode(), hashlib.sha256).hexdigest()


def browser_allows_login(username):
    restricted_usernames = app.config["SINGLE_ACCOUNT_BROWSER_USERNAMES"]
    token = request.cookies.get(single_account_browser_cookie())
    if not restricted_usernames or not token:
        return True
    try:
        marker = single_account_browser_serializer().loads(token, max_age=app.config["SINGLE_ACCOUNT_BROWSER_MAX_AGE"])
    except BadSignature:
        return True
    for restricted_username in restricted_usernames:
        if marker == single_account_browser_marker(restricted_username):
            return username == restricted_username
    return True


@app.after_request
def mark_single_account_browser(response):
    if username := g.get("mark_single_account_browser"):
        value = single_account_browser_serializer().dumps(single_account_browser_marker(username))
        response.set_cookie(single_account_browser_cookie(), value, max_age=app.config["SINGLE_ACCOUNT_BROWSER_MAX_AGE"],
                            httponly=True, secure=app.config["SESSION_COOKIE_SECURE"], samesite="Lax", path="/")
        response.headers["Cache-Control"] = "no-store"
    return response


@login_manager.user_loader
def load_user(session_id):
    expires_at = session.get("auth_expires_at")
    if expires_at is not None and expires_at <= time.time():
        return None
    try:
        uid, fingerprint = str(session_id).split(":", 1)
        has_qq_expr = exists().where(
            QQUserBinding.user_id == User.id,
            QQUserBinding.status == "active",
        )
        row = (
            db.session.query(User, has_qq_expr)
            .options(joinedload(User.team), joinedload(User.meeting_access))
            .filter(User.id == int(uid))
            .first()
        )
        if not row:
            return None
        user, has_qq = row
        user._cached_has_active_qq_binding = bool(has_qq)
    except (TypeError, ValueError):
        return None
    if not user or not user.is_active or (user.needs_password_setup and not passwordless_user_login_allowed(user)):
        return None
    if not hmac.compare_digest(user.get_id(), str(session_id)) or not browser_allows_login(user.username):
        return None
    return user


from formula_service import create_formula_blueprint
app.register_blueprint(create_formula_blueprint(limiter))


@app.context_processor
def inject_csrf():
    pending_apps = 0
    onboarding_banner = None
    credential_alerts = []
    pending_join_requests_count = 0
    if current_user.is_authenticated:
        if current_user.is_system_admin:
            try:
                pending_apps = TeamAdminApplication.query.filter_by(status="pending").count()
            except Exception:
                pending_apps = 0
        elif current_user.is_admin:
            try:
                team = current_user.effective_team
                if team is not None:
                    pending_join_requests_count = TeamJoinRequest.query.filter_by(team_id=team.id, status="pending").count()
            except Exception:
                pass
        elif not current_user.is_independent_user and user_has_permission(current_user, "team.invites.manage"):
            try:
                team = current_user.effective_team
                if team is not None:
                    pending_join_requests_count = TeamJoinRequest.query.filter_by(team_id=team.id, status="pending").count()
            except Exception:
                pass
    return dict(
        csrf_token=generate_csrf,
        pending_team_applications_count=pending_apps,
        pending_join_requests_count=pending_join_requests_count,
        team_onboarding_banner=onboarding_banner,
        team_credential_alerts=credential_alerts,
        user_has_permission=user_has_permission,
        audit_module_label=audit_module_label,
        audit_action_label=audit_action_label,
        format_role_label=format_role_label,
        meeting_nav_allowed=bool(current_user.is_authenticated and meeting_calendar_allowed(current_user)),
    )


@app.route("/health/version")
def health_version():
    return jsonify({"commit": os.environ.get("RENDER_GIT_COMMIT", "local"),
        "meeting_ui": "friendly-6", "features": ["history_clear", "team_recipients", "calendar", "auto_copy", "risk_guard"]})


@app.route("/health/live")
@limiter.exempt
def health_live():
    return jsonify({"status": "ok", "service": "email-web"}), 200


@app.get("/favicon.ico")
@limiter.exempt
def favicon_ico():
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="8" fill="#086ad4"/>'
        '<text x="16" y="22" font-family="sans-serif" font-size="18" font-weight="700" text-anchor="middle" fill="#fff">奥</text>'
        '</svg>'
    )
    resp = app.make_response((svg, 200))
    resp.content_type = "image/svg+xml; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/manifest.webmanifest")
@limiter.exempt
def web_manifest():
    manifest = {
        "name": "小奥工作台",
        "short_name": "小奥工作台",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#f5f5f7",
        "theme_color": "#086ad4",
        "icons": [{"src": "/favicon.ico", "sizes": "any", "type": "image/svg+xml"}],
    }
    resp = jsonify(manifest)
    resp.content_type = "application/manifest+json; charset=utf-8"
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.get("/sw.js")
@limiter.exempt
def service_worker_script():
    resp = app.send_static_file("sw.js")
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


def to_beijing_time(value):
    if not value:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(BEIJING_TZ)


@app.template_filter("bj_time")
def format_beijing_time(value, fmt="%m-%d %H:%M:%S"):
    local_value = to_beijing_time(value)
    return local_value.strftime(fmt) if local_value else ""


def client_ip() -> str:
    if os.environ.get("TRUST_PROXY_HEADERS", "false").lower() == "true" and request.remote_addr:
        return request.remote_addr[:80]
    forwarded = request.headers.get("X-Forwarded-For", "")
    parts = [part.strip() for part in forwarded.split(",") if part.strip()]
    return (parts[-1] if parts else (request.remote_addr or ""))[:80]


def client_device() -> str:
    return (request.headers.get("User-Agent") or "")[:1000]


from audit_catalog import (
    MODULE_LABELS,
    action_label as audit_action_label,
    format_role_label,
    infer_module as infer_audit_module,
    module_label as audit_module_label,
)


def log_action(action: str, status: str = "info", message: str = "", email_config=None, visible_to_admin: bool = True, module: str | None = None, target_object: str | None = None):
    return LogManager.add_log(
        current_user if current_user.is_authenticated else None,
        email_config=email_config,
        status=status,
        message=message,
        action=action,
        ip_address=client_ip(),
        device=client_device(),
        visible_to_admin=visible_to_admin and not (current_user.is_authenticated and current_user.is_system_admin),
        module=module,
        target_object=target_object,
    )


def process_fetch_alert(result: dict, email_config: EmailConfig, user: User) -> None:
    """Persist retrieval outcomes without waiting for SMTP."""
    try:
        record_fetch_result(user, email_config, result.get("status", "error"), reason_code=result.get("reason_code") or "unknown")
    except Exception:
        app.logger.exception("Failed to update verification-code failure alert state")
# Render's free instance has limited CPU and database connections. These
# short-lived caches avoid repeating the same aggregation several times while
# a user switches tabs or refreshes a page. They are process-local by design;
# stale data expires quickly and never affects permissions.
_summary_cache: dict[tuple, tuple[float, object]] = {}
_summary_cache_lock = threading.Lock()
_SUMMARY_CACHE_TTL = 30


def _cached_summary(key, loader):
    if not has_request_context() or not app.config.get('SUMMARY_CACHE_ENABLED', True):
        return loader()
    from summary_scope import fingerprint
    scope = fingerprint(current_user)
    if scope is None:
        return loader()
    key = ('authorization-scope-v1', scope, key)
    now = time.monotonic()
    with _summary_cache_lock:
        cached = _summary_cache.get(key)
        if cached and now - cached[0] < _SUMMARY_CACHE_TTL:
            return cached[1]
    value = loader()
    with _summary_cache_lock:
        if len(_summary_cache) >= 256:
            _summary_cache.clear()
        _summary_cache[key] = (now, value)
    return value



def record_fetch_outcome(
    result: dict,
    email_config: EmailConfig,
    user: User,
    *,
    ip_address: str,
    device: str,
    visible_to_admin: bool,
) -> None:
    if result.get("status") == "success" and not re.fullmatch(r"[0-9]{6}", str(result.get("code") or "")):
        result.update(status="error", reason_code="invalid_code", message="邮箱返回的验证码无效，请重新提取。")
    attach_guidance(result)
    if email_config is not None:
        if result.get("status") == "success":
            email_config.health_status = "ok"
            email_config.last_error_code = None
        elif result.get("reason_code") == "auth_error":
            email_config.health_status = "auth_failed"
            email_config.last_error_code = "AUTH_FAILED"
    with _summary_cache_lock:
        _summary_cache.clear()
    LogManager.add_log(
        user,
        email_config=email_config,
        status=result.get("status", "error"),
        message=result.get("message", ""),
        action="fetch_code",
        ip_address=ip_address,
        device=device,
        visible_to_admin=visible_to_admin,
        reason_code=result.get("reason_code"),
    )
    process_fetch_alert(result, email_config, user)


def require_admin():
    if not current_user.is_authenticated or not current_user.is_admin:
        flash("需要管理员权限。", "danger")
        return False
    return True


def can_manage_user(target: User) -> bool:
    if not current_user.is_authenticated or not current_user.is_admin or target.is_admin:
        return False
    if current_user.is_system_admin:
        return target.id != current_user.id and target.role == "user"
    if target.role != "user":
        return False
    if target.team_id:
        return can_manage_team(current_user, target.team) and target.team.status == "active"
    return target.parent_admin_id in managed_admin_ids(current_user)


def managed_admin_ids(actor: User) -> set[int]:
    """Return team owners for a primary or backup administrator."""
    return actor.managed_owner_ids()


def save_user_profile(target: User):
    if not can_manage_user(target):
        abort(403)
    display_name = (request.form.get("display_name") or "").strip()
    note = (request.form.get("note") or "").strip()
    if len(display_name) > 120 or len(note) > 255:
        abort(400, description="输入内容超过长度限制。")
    target.display_name = display_name or None
    target.note = note or None
    db.session.commit()
    log_action("edit_user_profile", "success", f"更新用户 {target.username} 的备注")
    flash("用户备注已保存。", "success")


def can_manage_permissions(target: User) -> bool:
    if current_user.is_system_admin:
        return not target.is_system_admin and target.role in {"user", "admin"}
    return can_manage_user(target)


def can_view_user_history(target: User) -> bool:
    if not current_user.is_authenticated:
        return False
    if current_user.is_system_admin or target.id == current_user.id:
        return True
    return can_manage_user(target)


def manageable_users_for(actor: User) -> list[User]:
    if not actor.is_admin:
        return []
    roles = ["user", "admin"] if actor.is_system_admin else ["user"]
    query = User.query.filter(User.role.in_(roles)).filter(User.username != SYSTEM_ADMIN_USERNAME)
    if not actor.is_system_admin:
        query = query.filter(User.id.in_(actor.managed_user_query().with_entities(User.id)))
    return query.order_by(User.username.asc()).all()


def parse_id_list(values) -> tuple[list[int], list[str]]:
    if not isinstance(values, (list, tuple)):
        return [], [str(values)]
    if len(values) > 1000:
        return [], ["单次编号数量不能超过 1000"]
    parsed = []
    invalid = []
    for raw_value in values or []:
        value = str(raw_value).strip()
        if not value:
            continue
        try:
            item_id = int(value)
        except (TypeError, ValueError):
            invalid.append(value)
            continue
        if item_id not in parsed:
            parsed.append(item_id)
    return parsed, invalid


def add_permission_audit(target: User, email: EmailConfig, action: str, status: str, message: str) -> None:
    db.session.add(AuditLog(
        user=target,
        email_config=email,
        action=action,
        status=status,
        message=f"操作人：{current_user.username}；{message}",
        ip_address=client_ip(),
        device=client_device(),
        visible_to_admin=not current_user.is_system_admin,
    ))


def validate_auth_code_format(auth_code: str) -> str | None:
    if not auth_code:
        return "授权码不能为空。"
    if len(auth_code) < 8 or len(auth_code) > 128:
        return "授权码长度应为 8 至 128 个字符。"
    if re.search(r"\s", auth_code):
        return "授权码不能包含空格或换行。"
    if not re.fullmatch(r"[A-Za-z0-9._-]+", auth_code):
        return "授权码包含不支持的字符。"
    return None


def verify_email_credentials(email_address: str, auth_code: str) -> tuple[bool, str]:
    pop3 = None
    try:
        pop3 = poplib.POP3_SSL("pop.qq.com", 995, timeout=15)
        pop3.user(email_address)
        pop3.pass_(auth_code)
        count, _ = pop3.stat()
        return True, f"授权码验证成功，邮箱中共有 {count} 封邮件。"
    except (TimeoutError, OSError):
        return False, "连接 QQ 邮箱超时或网络不可用，请稍后重试。"
    except poplib.error_proto:
        return False, "邮箱登录失败，请检查授权码是否正确以及 POP3 服务是否已开启。"
    except Exception:
        return False, "邮箱验证失败，请稍后重试。"
    finally:
        if pop3:
            try:
                pop3.quit()
            except Exception:
                pass


def delete_admin_tree(admin_user: User) -> dict:
    managed_users = admin_user.get_managed_users()
    owned_emails = EmailConfig.query.filter_by(owner_admin_id=admin_user.id).all()
    deleted_usernames = [user.username for user in managed_users]
    deleted_email_addresses = [email.email_address for email in owned_emails]

    # Validate the whole tree before removing any user's related rows.
    for user in [*managed_users, admin_user]:
        ensure_user_meetings_deletable(user.id)

    for user in managed_users:
        clear_user_related_records(user)
        clear_user_failure_state(user.id)
        AuditLog.query.filter_by(user_id=user.id).update({AuditLog.user_id: None})
        user.allowed_emails = []
        db.session.delete(user)

    for email in owned_emails:
        FetchFailureAlertState.query.filter_by(email_config_id=email.id).delete()
        AuditLog.query.filter_by(email_config_id=email.id).update({AuditLog.email_config_id: None})
        email.allowed_users = []
        db.session.delete(email)

    clear_user_related_records(admin_user)
    AuditLog.query.filter_by(user_id=admin_user.id).update({AuditLog.user_id: None})
    User.query.filter_by(parent_admin_id=admin_user.id).update({User.parent_admin_id: None})
    clear_user_failure_state(admin_user.id)
    admin_user.allowed_emails = []
    db.session.delete(admin_user)

    return {
        "users": deleted_usernames,
        "emails": deleted_email_addresses,
        "user_count": len(deleted_usernames),
        "email_count": len(deleted_email_addresses),
    }


def clear_user_failure_state(user_id: int) -> None:
    FetchFailureAlertState.query.filter_by(user_id=user_id).delete()
    UserFetchFailureState.query.filter_by(user_id=user_id).delete()


def ensure_user_meetings_deletable(user_id: int) -> None:
    """Never orphan an in-flight or uncertain remote meeting by deleting its owner."""
    now = datetime.utcnow()
    safe = or_(
        MeetingBooking.status == "cancelled",
        and_(MeetingBooking.status == "confirmed", MeetingBooking.end_time <= now),
        and_(MeetingBooking.status == "failed", MeetingBooking.provider_meeting_id.is_(None),
             MeetingBooking.invocation_started_at.is_(None)),
    )
    if MeetingBooking.query.filter(MeetingBooking.user_id == user_id, ~safe).first():
        raise ValueError("该用户还有未结束、处理中或状态待确认的会议，请先在会议管理中取消或核实会议，再删除用户。")


def clear_user_related_records(user: User) -> None:
    """Explicit child-first cleanup works with existing PostgreSQL constraints too."""
    from models import CodexInviteTask, CodexInviteEvent
    ensure_user_meetings_deletable(user.id)
    booking_ids = db.session.query(MeetingBooking.id).filter_by(user_id=user.id)
    series_ids = db.session.query(MeetingSeries.id).filter_by(user_id=user.id)
    if MeetingBooking.query.filter(MeetingBooking.series_id.in_(series_ids),
                                   MeetingBooking.user_id != user.id).first():
        raise ValueError("该用户的系列会议仍关联其他用户的会议，请先处理系列会议归属。")
    SecretaryDelivery.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    SecretaryMemo.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    SecretaryPreference.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    AccountActivation.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    binding_ids = db.session.query(QQUserBinding.id).filter_by(user_id=user.id)
    SecretaryRequest.query.filter(SecretaryRequest.binding_id.in_(binding_ids)).delete(synchronize_session=False)
    QQAssistantSession.query.filter(QQAssistantSession.binding_id.in_(binding_ids)).delete(synchronize_session=False)
    QQActionRequest.query.filter(or_(QQActionRequest.user_id == user.id, QQActionRequest.booking_id.in_(booking_ids))).delete(synchronize_session=False)
    QQNotificationDelivery.query.filter(QQNotificationDelivery.booking_id.in_(booking_ids)).delete(synchronize_session=False)
    QQNotificationDelivery.query.filter_by(user_id=user.id).update({'user_id': None}, synchronize_session=False)
    QQUserBinding.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    QQUserBinding.query.filter_by(approved_by_id=user.id).update({'approved_by_id': None}, synchronize_session=False)
    MeetingContactLink.query.filter(MeetingContactLink.booking_id.in_(booking_ids)).delete(synchronize_session=False)
    contact_ids = db.session.query(MeetingContact.id).filter_by(scope_admin_id=user.id)
    MeetingContactLink.query.filter(MeetingContactLink.contact_id.in_(contact_ids)).delete(synchronize_session=False)
    QQNotificationDelivery.query.filter(QQNotificationDelivery.contact_id.in_(contact_ids)).update({'contact_id': None}, synchronize_session=False)
    MeetingContact.query.filter_by(scope_admin_id=user.id).delete(synchronize_session=False)
    MeetingContact.query.filter_by(user_id=user.id).update({'user_id': None}, synchronize_session=False)
    MeetingNotification.query.filter(or_(MeetingNotification.user_id == user.id,
        MeetingNotification.booking_id.in_(booking_ids))).delete(synchronize_session=False)
    MeetingRecipient.query.filter(or_(MeetingRecipient.user_id == user.id,
        MeetingRecipient.booking_id.in_(booking_ids))).delete(synchronize_session=False)
    MeetingChange.query.filter(or_(MeetingChange.user_id == user.id,
        MeetingChange.booking_id.in_(booking_ids))).delete(synchronize_session=False)
    MeetingBooking.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    MeetingSeries.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    MeetingPreference.query.filter_by(user_id=user.id).delete(synchronize_session=False)
    for model in (MeetingAccess, MeetingAuthAccess):
        model.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        model.query.filter_by(granted_by_id=user.id).update({model.granted_by_id: None}, synchronize_session=False)
    CodexInviteTask.query.filter_by(created_by_id=user.id).update({CodexInviteTask.created_by_id: None}, synchronize_session=False)
    CodexInviteEvent.query.filter_by(user_id=user.id).update({CodexInviteEvent.user_id: None}, synchronize_session=False)
    # Clear cached backrefs after bulk deletes, otherwise ORM attempts to set
    # the deleted access rows' required user_id to NULL when deleting User.
    db.session.expire(user, ["meeting_access", "meeting_auth_access", "meeting_bookings", "qq_bindings"])


def form_id(name: str) -> int:
    value = request.form.get(name, type=int)
    if value is None or value <= 0 or value > 2**63 - 1:
        abort(400, description="编号格式无效。")
    return value


def request_json_object() -> dict:
    data = request.get_json(silent=True)
    if data is None:
        return {}
    if not isinstance(data, dict):
        abort(400, description="请求必须为 JSON 对象。")
    return data


def selected_form_emails() -> list[EmailConfig]:
    try:
        return select_accessible_emails(current_user, request.form.getlist("allowed_emails"))
    except ValueError:
        abort(403, description="邮箱编号无效或超出授权范围。")
def system_admin_required_response():
    if not current_user.is_authenticated or not current_user.is_system_admin:
        return "仅系统管理员可执行该操作。", 403
    return None


def accessible_email_or_403(email_id):
    try:
        if email_id is not None and not 0 < int(email_id) <= 2**63 - 1:
            raise ValueError("invalid email id")
        email = db_proxy.get_email(email_id)
    except (TypeError, ValueError):
        return None, (jsonify({"status": "error", "message": "邮箱编号格式无效。"}), 400)
    if not email:
        return None, (jsonify({"status": "error", "message": "邮箱配置不存在。"}), 404)
    allowed_ids = {str(email.id) for email in current_user.get_accessible_emails()}
    if str(email.id) not in allowed_ids:
        return None, (jsonify(status="error", reason_code="mailbox_forbidden", message="无权使用该邮箱。"), 403)
    return email, None


def elapsed_label(timestamp, now=None):
    now = now or datetime.utcnow()
    seconds = max(0, int((now - timestamp).total_seconds()))
    if seconds < 60:
        return "刚刚"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} 分钟前"
    hours = minutes // 60
    if hours < 48:
        return f"{hours} 小时前"
    return f"{hours // 24} 天前"


def parse_quota_refresh_at(feedback: AuditLog | None):
    if not feedback or not feedback.message:
        return None
    marker = "refresh_at="
    if marker not in feedback.message:
        return None
    value = feedback.message.split(marker, 1)[1].split()[0].strip("；;,.，。")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def quota_refresh_at(feedback: AuditLog | None):
    if not feedback:
        return None
    return parse_quota_refresh_at(feedback) or feedback.requested_at + timedelta(hours=5)


def requested_quota_refresh_at(data: dict, now=None):
    now = now or datetime.utcnow()
    date_value = (data.get("refresh_date") or "").strip()
    hour_value = data.get("refresh_hour")
    if hour_value not in (None, ""):
        try:
            hour = int(hour_value)
            minute = int(data.get("refresh_minute") or 0)
        except (TypeError, ValueError):
            hour, minute = None, None
        if hour is not None and 0 <= hour <= 23 and 0 <= minute <= 59:
            local_now = to_beijing_time(now)
            try:
                selected_date = datetime.strptime(date_value, "%Y-%m-%d").date() if date_value else local_now.date()
            except ValueError:
                raise ValueError("限额结束日期格式无效。") from None
            refresh_local = datetime.combine(selected_date, datetime.min.time(), tzinfo=BEIJING_TZ).replace(hour=hour, minute=minute)
            if refresh_local <= local_now:
                if date_value:
                    raise ValueError("限额结束时间必须晚于当前时间。")
                refresh_local += timedelta(days=1)
            if refresh_local > local_now + timedelta(days=31):
                raise ValueError("限额结束时间不能超过 31 天。")
            refresh_utc = refresh_local.astimezone(timezone.utc).replace(tzinfo=None)
            return refresh_utc, int((refresh_utc - now).total_seconds() // 60), "date_time" if date_value else "time"

    try:
        minutes = int(data.get("refresh_after_minutes") or 300)
    except (TypeError, ValueError):
        minutes = 300
    minutes = min(max(minutes, 10), 24 * 60)
    return now + timedelta(minutes=minutes), minutes, "duration"


def quota_hint_for_email(email: EmailConfig, now=None, signals=None) -> dict:
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    if signals is not None:
        limited, suspected, recent_activity = signals
        suspected = None
    else:
        quota_query = AuditLog.query.filter(or_(
            AuditLog.visible_to_admin.is_(True),
            and_(AuditLog.action == "quota_5h_limited", AuditLog.history_scoped.is_(True)),
        )) if not current_user.is_system_admin else AuditLog.query
        limited = quota_query.filter_by(
            email_config_id=email.id, action="quota_5h_limited", status="confirmed"
        ).filter(AuditLog.requested_at >= cutoff, AuditLog.requested_at < now).order_by(AuditLog.requested_at.desc()).first()
        suspected = quota_query.filter_by(
            email_config_id=email.id, action="quota_switch_suspected"
        ).filter(AuditLog.requested_at >= cutoff, AuditLog.requested_at < now).order_by(AuditLog.requested_at.desc()).first()
        recent_activity = LogManager.visible_query(current_user).filter(
            AuditLog.email_config_id == email.id,
            AuditLog.action == "fetch_code",
            AuditLog.status == "success",
            AuditLog.requested_at >= cutoff,
            AuditLog.requested_at < now,
        ).order_by(AuditLog.requested_at.desc()).first()
    suspected = None
    reset_at = quota_refresh_at(limited)
    suspected_reset_at = suspected.requested_at + timedelta(hours=5) if suspected else None
    latest_signal_at = max(
        (item.requested_at for item in (limited, suspected, recent_activity) if item),
        default=None,
    )
    detail = "暂无近期行为"
    limit_source = "none"
    can_revoke_feedback = False

    if reset_at and reset_at > now:
        state = "red"
        label = f"{elapsed_label(limited.requested_at, now)}有用户主动反馈已触发限额"
        detail = f"用户预计 {format_beijing_time(reset_at, '%H:%M')} 刷新额度"
        rank = 2
        limit_source = "confirmed"
        can_revoke_feedback = bool(limited.user_id == current_user.id)
    elif suspected_reset_at and suspected_reset_at > now:
        state = "red"
        label = f"{elapsed_label(suspected.requested_at, now)}有用户切换到其他账号，可能已限额"
        detail = f"按 5 小时窗口估算，{format_beijing_time(suspected_reset_at, '%H:%M')} 后更稳"
        reset_at = suspected_reset_at
        rank = 2
        limit_source = "inferred"
    elif limited:
        state = "yellow"
        label = f"{elapsed_label(limited.requested_at, now)}有用户反馈过限额"
        detail = f"预计刷新时间已过；额度可能正在被使用"
        rank = 1
    elif suspected:
        state = "yellow"
        label = f"{elapsed_label(suspected.requested_at, now)}曾有用户切换离开"
        detail = "额度可能正在被使用"
        rank = 1
    elif recent_activity and recent_activity.requested_at > now - timedelta(hours=5):
        state = "yellow"
        label = f"{elapsed_label(recent_activity.requested_at, now)}有人使用过"
        detail = "额度可能正在被使用"
        rank = 1
    elif recent_activity:
        state = "green"
        label = f"上次使用在 {elapsed_label(recent_activity.requested_at, now)}"
        detail = "优先尝试"
        rank = 0
    else:
        state = "green"
        label = "暂无近期使用记录"
        detail = "优先尝试"
        rank = 0

    return {
        "email_id": email.id,
        "display_name": email.display_name,
        "state": state,
        "label": label,
        "detail": detail,
        "rank": rank,
        "reset_at": reset_at,
        "limit_source": limit_source,
        "can_revoke_feedback": can_revoke_feedback,
        "latest_signal_at": latest_signal_at,
    }


def build_quota_hints(emails, now=None):
    emails = list(emails)
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    email_ids = [email.id for email in emails]
    signals = {}
    if email_ids:
        category = db.case((AuditLog.action.in_(("fetch_code", "account_copied")), "activity"), else_=AuditLog.action)
        signal_query = AuditLog.query if current_user.is_system_admin else AuditLog.query.filter(or_(
            AuditLog.visible_to_admin.is_(True),
            and_(AuditLog.action == "quota_5h_limited", AuditLog.history_scoped.is_(True)),
        ))
        ranked = signal_query.filter(
            AuditLog.email_config_id.in_(email_ids), AuditLog.requested_at >= cutoff,
            AuditLog.requested_at < now,
            or_((AuditLog.action == "quota_5h_limited") & (AuditLog.status == "confirmed"),
                ((AuditLog.action == "fetch_code") & (AuditLog.status == "success") & AuditLog.visible_to_admin.is_(True))),
        ).with_entities(AuditLog.id.label("id"), category.label("category"), db.func.row_number().over(
            partition_by=(AuditLog.email_config_id, category),
            order_by=(AuditLog.requested_at.desc(), AuditLog.id.desc()),
        ).label("position")).subquery()
        for log, kind in db.session.query(AuditLog, ranked.c.category).join(ranked, ranked.c.id == AuditLog.id).filter(ranked.c.position == 1).all():
            signals[(log.email_config_id, kind)] = log
    hints = [quota_hint_for_email(email, now=now, signals=(signals.get((email.id, "quota_5h_limited")),
        signals.get((email.id, "quota_switch_suspected")), signals.get((email.id, "activity")))) for email in emails]
    hints.sort(key=lambda item: (item["rank"], item["display_name"]))
    for index, hint in enumerate(hints):
        hint["recommended"] = index == 0 and hint["state"] == "green"
    return hints


def active_usage_counts(emails) -> dict[int, int]:
    """Count each user once, at their latest successful extraction mailbox.

    Rank before filtering mailbox IDs, so selecting a subset never resurrects
    a user who has since successfully switched to another mailbox.
    """
    email_ids = [email.id for email in emails]
    if not email_ids:
        return {}
    if not app.testing:
        return _cached_summary(("active-users", current_user.id, tuple(email_ids)), lambda: _active_usage_counts_query(email_ids))
    return _active_usage_counts_query(email_ids)


def _active_usage_counts_query(email_ids) -> dict[int, int]:
    signal_query = LogManager.visible_query(current_user).filter(
        AuditLog.email_config_id.isnot(None),
        AuditLog.user_id.isnot(None),
        AuditLog.action == "fetch_code",
        AuditLog.status == "success",
    )
    ranked = signal_query.with_entities(
        AuditLog.email_config_id.label("email_id"),
        AuditLog.user_id.label("user_id"),
        AuditLog.action.label("action"),
        db.func.row_number().over(
            partition_by=AuditLog.user_id,
            order_by=(AuditLog.requested_at.desc(), AuditLog.id.desc()),
        ).label("position"),
    ).subquery()
    rows = db.session.query(ranked.c.email_id, db.func.count()).filter(
        ranked.c.position == 1,
        ranked.c.email_id.in_(email_ids),
    ).group_by(ranked.c.email_id).all()
    return dict(rows)


def build_recent_quota_overview(emails, now=None) -> dict:
    now = now or datetime.utcnow()
    if not app.testing:
        return _cached_summary(("quota-overview", current_user.id, tuple(email.id for email in emails)), lambda: _build_recent_quota_overview(emails, now))
    return _build_recent_quota_overview(emails, now)


def _build_recent_quota_overview(emails, now=None) -> dict:
    now = now or datetime.utcnow()
    cutoff = now - timedelta(hours=24)
    hints = build_quota_hints(emails, now=now)
    email_ids = [email.id for email in emails]
    rows = []
    totals = {
        "usable": sum(1 for hint in hints if hint["state"] == "green"),
        "busy": sum(1 for hint in hints if hint["state"] == "yellow"),
        "limited": sum(1 for hint in hints if hint["state"] == "red"),
        "fetches": 0,
        "copies": 0,
        "confirmed": 0,
        "switches": 0,
    }
    base_query = LogManager.visible_query(current_user).filter(
        AuditLog.email_config_id.in_(email_ids),
        AuditLog.requested_at >= cutoff,
        AuditLog.requested_at < now,
    ) if email_ids else None
    action_counts = {}
    user_counts = {}
    if base_query is not None:
        for email_id, action, count in base_query.with_entities(
            AuditLog.email_config_id, AuditLog.action, db.func.count(AuditLog.id)
        ).group_by(AuditLog.email_config_id, AuditLog.action).all():
            action_counts[(email_id, action)] = count
        # A quota confirmation is an operational signal for every administrator
        # who can manage this mailbox, including feedback submitted by system admin.
        quota_counts = AuditLog.query if current_user.is_system_admin else AuditLog.query.filter(or_(
            AuditLog.visible_to_admin.is_(True),
            and_(AuditLog.action == "quota_5h_limited", AuditLog.history_scoped.is_(True)),
        ))
        for email_id, count in quota_counts.filter(
                AuditLog.email_config_id.in_(email_ids),
                AuditLog.requested_at >= cutoff, AuditLog.requested_at < now,
                AuditLog.action == "quota_5h_limited", AuditLog.status == "confirmed").with_entities(
                    AuditLog.email_config_id, db.func.count(AuditLog.id)).group_by(AuditLog.email_config_id).all():
            action_counts[(email_id, "quota_5h_limited")] = count
        user_counts = active_usage_counts(emails)
    for hint in hints:
        email_id = hint["email_id"]
        counts = Counter({action: action_counts.get((email_id, action), 0) for action in (
            "fetch_code", "account_copied", "quota_5h_limited", "quota_switch_suspected"
        )})
        estimated_users = user_counts.get(email_id, 0)
        totals["fetches"] += counts.get("fetch_code", 0)
        totals["copies"] += counts.get("account_copied", 0)
        totals["confirmed"] += counts.get("quota_5h_limited", 0)
        totals["switches"] += counts.get("quota_switch_suspected", 0)
        rows.append({
            **hint,
            "fetches": counts.get("fetch_code", 0),
            "copies": counts.get("account_copied", 0),
            "confirmed": counts.get("quota_5h_limited", 0),
            "switches": counts.get("quota_switch_suspected", 0),
            "estimated_users": estimated_users,
        })
    latest_log = None
    if email_ids:
        latest_log = LogManager.visible_query(current_user).filter(
            AuditLog.email_config_id.in_(email_ids),
            AuditLog.requested_at >= cutoff,
        ).order_by(AuditLog.requested_at.desc()).first()
    return {
        "hours": 24,
        "updated_at": now,
        "latest_at": latest_log.requested_at if latest_log else None,
        "totals": totals,
        "rows": rows,
    }


def is_login_anomaly(user: User, new_ip: str, new_device: str) -> tuple[bool, str]:
    reasons = []
    if user.last_ip and user.last_ip != new_ip:
        reasons.append(f"IP 从 {user.last_ip} 变为 {new_ip or '-'}")
    if user.last_device and user.last_device != new_device:
        reasons.append("登录设备与上次不同")
    return bool(reasons), "；".join(reasons)


def record_login(user: User, message: str):
    ip = client_ip()
    device = client_device()
    anomaly, anomaly_message = is_login_anomaly(user, ip, device)
    user.last_login = datetime.utcnow()
    user.last_ip = ip
    user.last_device = device
    LogManager.add_log(
        user,
        action="login",
        status="success",
        message=message,
        ip_address=ip,
        device=device,
        module="auth",
        target_object=f"用户:{user.username}",
        commit=False,
    )
    if anomaly:
        LogManager.add_log(
            user,
            status="warning",
            message=anomaly_message,
            action="login_anomaly",
            ip_address=ip,
            device=device,
            visible_to_admin=not user.is_system_admin,
            module="auth",
            target_object=f"用户:{user.username}",
            commit=False,
        )
    db.session.commit()
    login_user(user)
    if user.username in app.config["SINGLE_ACCOUNT_BROWSER_USERNAMES"]:
        g.mark_single_account_browser = user.username
    session.permanent = True
    session["auth_expires_at"] = int(time.time() + app.permanent_session_lifetime.total_seconds())


@app.route("/api/is_admin")
@csrf.exempt
@limiter.limit("120 per minute")
def api_is_admin():
    # Return only the UI decision, never account role or profile information.
    username = (request.args.get("username") or "").strip()
    user = None
    if app.config.get("ALLOW_PASSWORDLESS_USER_LOGIN") and 0 < len(username) <= 80 and not any(ord(c) < 32 for c in username):
        user = db_proxy.get_user_by_username(username)
    can_skip = bool(user and user.is_active and browser_allows_login(username) and passwordless_user_login_allowed(user))
    response = jsonify(password_required=not can_skip, can_login_without_password=can_skip)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/")
def index():
    if not current_user.is_authenticated:
        return redirect(url_for("login"))
    from registration_onboarding import workspace_next_step
    return render_template("workspace_home.html", next_step=workspace_next_step(current_user))


@app.route("/register", methods=["GET", "POST"])
@login_required
@limiter.limit("10 per hour")
def register():
    denied = system_admin_required_response()
    if denied:
        return denied
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        confirm = request.form.get("confirm_password") or ""
        display_name = (request.form.get("display_name") or "").strip()
        note = (request.form.get("note") or "").strip()
        if not username:
            flash("账号不能为空。", "danger")
        elif not password:
            flash("管理员必须设置初始密码。", "danger")
        elif (password or confirm) and password != confirm:
            flash("两次输入的密码不一致。", "danger")
        elif db_proxy.get_user_by_username(username):
            flash("该账号已存在。", "danger")
        else:
            user = User(username=username, role="admin", bound_email=None, display_name=display_name, note=note)
            if password:
                user.set_password(password)
            db.session.add(user)
            if app.config["TEAM_HANDOFF_ENABLED"]:
                db.session.flush()
                Team.create_for_owner(user)
            db.session.commit()
            flash("管理员创建成功，请使用初始密码登录。", "success")
            log_action("add_admin", "success", f"新增管理员 {username}", visible_to_admin=False)
            return admin_redirect()
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("20 per minute", error_message="登录请求过于频繁，请稍后再试。")
def login():
    # Keep the selected task across login, with a fixed local destination
    # allowlist. External URLs and arbitrary endpoints never become redirects.
    destination = request.args.get('next') or ''
    destination_path, _, destination_query = destination.partition('?')
    dashboard_paths = {url_for('dashboard'), '/apps/file-receiver/dashboard'}
    scoped_dashboard = destination_path in dashboard_paths and re.fullmatch(
        r'admin_id=[1-9][0-9]{0,18}', destination_query
    )
    member_detail = re.fullmatch(r'/admin/members/[1-9][0-9]{0,18}', destination)
    invite_join = re.fullmatch(r'/join/TEAM-[A-Fa-f0-9]{8}', destination)
    meeting_edit = re.fullmatch(r'/meeting/bookings/[1-9][0-9]{0,18}/edit', destination)
    admin_section = destination.startswith('/admin/sections/') and destination.removeprefix('/admin/sections/') in ADMIN_SECTIONS
    scoped_ai_hub = destination_path == '/ai-hub' and re.fullmatch(
        r'(?:tab=(?:resets|selected|all|hot|leaderboard)(?:&product=(?:antigravity|codex))?|product=(?:antigravity|codex))',
        destination_query,
    )
    if not scoped_dashboard and not scoped_ai_hub and not member_detail and not meeting_edit and not admin_section and not invite_join and destination not in {url_for('dashboard'), url_for('meeting_page'),
                           '/apps/file-receiver/dashboard', '/apps/file-receiver/meeting', '/',
                           '/secretary', '/ai-hub', '/account', '/admin', '/admin/members', '/admin/audit-logs',
                           '/admin/team-applications', '/onboarding/welcome', '/onboarding/team', '/onboarding/review-status',
                           '/system-status', '/system-status?view=failures',
                           '/admin/members/team-handoff',
                           '/admin/meeting-overview', '/admin/modules/mail', '/admin/modules/meetings', '/meeting/history', '/my-meetings',
                           '/admin/members/permission-templates',
                           '/admin/members/import',
                           '/apps/formula/', '/apps/nk/', '/apps/optics/',
                           '/apps/jv/', '/apps/solar/', '/apps/spectral/', '/apps/hadamard/',
                           '/apps/perovskite-db/', '/apps/research-toolkit/',
                           '/apps/drawing3d/', '/apps/drawing3d/perovskite/',
                           '/apps/drawing3d/nanospheres/', '/apps/drawing3d/molecule/'}:
        destination = url_for('dashboard' if destination else 'index')
    username = (request.form.get("username") or "").strip()
    if request.method == "POST" and username and not browser_allows_login(username):
        flash("请不要使用其他人的账号！", "danger")
        return render_template("login.html", next_path=destination,
                               allow_passwordless_user_login=app.config["ALLOW_PASSWORDLESS_USER_LOGIN"]), 403
    if current_user.is_authenticated:
        if passwordless_user_login_allowed(current_user) and current_user.should_show_password_notice():
            if request.method == "POST" and request.form.get("action") == "keep_passwordless":
                record_password_notice_dismissal()
            else:
                return render_template("login.html", next_path=destination, show_first_login_notice=True)
        return redirect(destination)
    if request.method == "POST":
        password = request.form.get("password", "")
        user = db_proxy.get_user_by_username(username)
        if not user or not user.is_active:
            if username:
                LogManager.add_log(
                    user if user and not user.is_system_admin else None,
                    action="login_failed",
                    status="failed",
                    message=f"账号 {username[:40]} 登录失败（账号不存在或已停用）",
                    ip_address=client_ip(),
                    device=client_device(),
                    visible_to_admin=False,
                    module="auth",
                    target_object=f"账号:{username[:40]}",
                )
            flash("账号或密码不正确，或账号已停用。", "danger")
        elif passwordless_user_login_allowed(user):
            record_login(user, "普通用户免密登录")
            if user.should_show_password_notice():
                return redirect(url_for("login", next=destination))
            return redirect(destination)
        elif user.check_password(password):
            record_login(user, "登录成功")
            if user.is_pending_team_admin or user.is_rejected_team_admin:
                return redirect(url_for("review_status"))
            if user.needs_first_login_onboarding:
                next_arg = destination if destination != url_for("index") else None
                return redirect(url_for("user_onboarding", next=next_arg))
            if destination == url_for("index") and user.is_admin and not user.is_system_admin:
                from team_admin_invites import invitations_enabled
                if invitations_enabled(app):
                    from models import TeamAdminInvite
                    if TeamAdminInvite.query.filter_by(accepted_by=user.id, onboarding_seen_at=None).first():
                        return redirect(url_for("module_members"))
            return redirect(destination)
        else:
            LogManager.add_log(
                user,
                action="login_failed",
                status="failed",
                message=f"账号 {username[:40]} 登录失败（密码错误）",
                ip_address=client_ip(),
                device=client_device(),
                visible_to_admin=False,
                module="auth",
                target_object=f"账号:{username[:40]}",
            )
            flash("账号或密码不正确，或账号已停用。", "danger")
    return render_template("login.html", next_path=destination, allow_passwordless_user_login=app.config["ALLOW_PASSWORDLESS_USER_LOGIN"])


@app.route("/activate", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def activate_account():
    error = None
    if request.method == "POST":
        token = request.form.get("token", "")
        password = request.form.get("password", "")
        if len(token) > 128 or not 12 <= len(password) <= 128 or password != request.form.get("confirm_password"):
            error = "密码请使用 12～128 个字符，并确保两次输入一致。"
        else:
            row = db.session.query(AccountActivation).filter_by(token_hash=hashlib.sha256(token.encode()).hexdigest()).with_for_update().first()
            user = User.query.filter_by(id=row.user_id).with_for_update().first() if row else None
            reset = token.startswith("reset.")
            if (not row or row.used_at or row.expires_at <= datetime.utcnow() or not user or not user.is_active
                    or user.is_system_admin or (not reset and (user.is_admin or not user.needs_password_setup))):
                error = "链接已失效或账号不可激活，请向管理员领取新链接。"
            else:
                user.set_password(password)
                row.used_at = datetime.utcnow()
                if reset:
                    LogManager.add_log(user, action="password_reset_completed", status="success",
                                       message=f"完成账号密码重置：{user.username}", module="auth", commit=False)
                db.session.commit()
                # No existing session is retained across enrollment.
                logout_user()
                flash("密码已设置，请使用账号和新密码登录。", "success")
                return redirect(url_for("login"))
        db.session.rollback()
    response = app.make_response((render_template("activate.html", error=error), 400 if error else 200))
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.post("/admin/account-activations")
@login_required
@limiter.limit("10 per minute")
def account_activations():
    if not current_user.is_admin:
        abort(403)
    ids = request.form.getlist("user_ids")
    if not ids or len(ids) > 1000 or any(not x.isdigit() for x in ids):
        abort(400)
    # Lock users in a fixed order; all links in the download are scoped to this admin.
    users = User.query.filter(User.id.in_([int(x) for x in ids])).order_by(User.id).with_for_update().all()
    if len(users) != len(set(ids)) or any(not can_manage_user(u) for u in users):
        abort(403)
    out = io.StringIO(); writer = csv.writer(out)
    writer.writerow(["账号", "姓名", "一次性激活链接（24小时有效，请仅私下交给本人）"])
    for user in users:
        if not user.is_active or not user.needs_password_setup:
            continue
        AccountActivation.query.filter_by(user_id=user.id, used_at=None).update({"used_at": datetime.utcnow()})
        token = secrets.token_urlsafe(32)
        db.session.add(AccountActivation(token_hash=hashlib.sha256(token.encode()).hexdigest(), user_id=user.id,
            expires_at=datetime.utcnow()+timedelta(hours=24)))
        # Fragment is never sent in access logs or Referer headers.
        link = url_for("activate_account", _external=True)+"#token="+token
        def cell(value):
            value = str(value or "")
            return "'"+value if value.startswith(("=", "+", "-", "@", "\t", "\r")) else value
        writer.writerow([cell(user.username), cell(user.display_name), link])
    db.session.commit()
    log_action("account_activation_export", "success", f"生成激活链接，所选账号数 {len(users)}")
    return Response("\ufeff"+out.getvalue(), content_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="account-activations.csv"', "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer"})


@app.post("/admin/members/<int:user_id>/password-reset")
@login_required
@limiter.limit("10 per minute")
def issue_password_reset(user_id):
    if not current_user.is_admin:
        abort(403)
    target = User.query.filter_by(id=user_id).with_for_update().first()
    if not target or not target.is_active or target.is_system_admin or not (can_manage_user(target) or current_user.is_system_admin):
        abort(403)
    now = datetime.utcnow()
    AccountActivation.query.filter_by(user_id=target.id, used_at=None).update({"used_at": now})
    token = "reset." + secrets.token_urlsafe(32)
    db.session.add(AccountActivation(token_hash=hashlib.sha256(token.encode()).hexdigest(),
                                    user_id=target.id, expires_at=now + timedelta(hours=1)))
    LogManager.add_log(current_user._get_current_object(), action="password_reset_issued", status="success",
                       message=f"为 {target.username} 签发一次性密码重置链接", module="auth",
                       target_object=f"账号:{target.id}", commit=False)
    db.session.commit()
    link = url_for("activate_account", _external=True) + "#token=" + token
    return render_template("password_reset_link.html", target=target, link=link), 200, {
        "Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
    }


@app.route("/logout", methods=["GET", "POST"])
@login_required
def logout():
    if request.method != "POST":
        return render_template("logout_confirm.html")
    try:
        from registration_onboarding import mark_onboarding_completed_if_started
        mark_onboarding_completed_if_started(current_user._get_current_object(), reason="用户引导中途退出后自动完成引导状态")
        log_action(
            "logout",
            "success",
            "用户主动退出登录",
            module="auth",
            target_object=f"用户:{current_user.username}",
        )
    except Exception:
        db.session.rollback()
    logout_user()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if session.get("onboarding_started") and current_user.needs_first_login_onboarding:
        from registration_onboarding import mark_onboarding_completed_if_started
        mark_onboarding_completed_if_started(current_user._get_current_object(), reason="用户进入个人中心自动结束首次引导")
    db.session.expire_all()
    user = db.session.get(User, current_user.id)
    if request.method == "POST":
        action = request.form.get("action") or "profile"
        if action == "profile":
            user.display_name = (request.form.get("display_name") or "").strip() or None
            user.note = (request.form.get("note") or "").strip() or None
            db.session.commit()
            log_action("update_profile", "success", "更新个人资料")
            flash("个人资料已保存。", "success")
        elif action == "password":
            old_password = request.form.get("old_password") or ""
            new_password = request.form.get("new_password") or ""
            confirm_password = request.form.get("confirm_password") or ""
            if user.password_hash and not user.check_password(old_password):
                flash("原密码错误。", "danger")
            elif not new_password or new_password != confirm_password:
                flash("新密码不能为空，且两次输入必须一致。", "danger")
            else:
                user.set_password(new_password)
                user.password_notice_shown_at = user.password_notice_shown_at or datetime.utcnow()
                db.session.commit()
                login_user(user)
                log_action("change_password", "success", "用户设置或修改密码")
                flash("密码设置成功。下次登录请使用新密码。", "success")
        return redirect(url_for("account"))

    logs = LogManager.visible_query(current_user).filter_by(user_id=user.id).order_by(AuditLog.requested_at.desc()).limit(10).all()
    email_count = len(user.get_accessible_emails(db_proxy.get_all_emails()))
    is_backup_admin = bool(
        user.role == "admin"
        and Team.query.filter_by(backup_admin_id=user.id, status="active").first() is not None
        and Team.query.filter_by(primary_admin_id=user.id, status="active").first() is None
    )
    team_label = user.effective_team_label
    personal_email = EmailConfig.query.filter_by(owner_scope="personal", owner_user_id=user.id).first() if user.is_independent_user else None
    personal_meeting = MeetingCredential.query.filter_by(scope_type="user", scope_id=user.id).first() if user.is_independent_user else None
    latest_application = (
        TeamAdminApplication.query.filter_by(user_id=user.id)
        .order_by(TeamAdminApplication.created_at.desc(), TeamAdminApplication.id.desc())
        .first()
        if user.is_independent_user
        else None
    )
    latest_join_request = (
        TeamJoinRequest.query.filter_by(user_id=user.id)
        .order_by(TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc())
        .first()
        if user.is_independent_user
        else None
    )
    latest_join_summary = None
    if latest_join_request is not None:
        from registration_onboarding import team_accessible_email_map
        req_team = db.session.get(Team, latest_join_request.team_id)
        req_emails = team_accessible_email_map(req_team)
        latest_join_summary = summarize_permissions(
            parse_invite_permissions_json(latest_join_request.requested_permissions_json),
            req_emails,
        )
    prefill_invite_code = (request.args.get("invite") or "").strip().upper()
    effective_formula_limit = 30 if user.formula_daily_limit is None else int(user.formula_daily_limit)
    return render_template(
        "account.html",
        account_user=user,
        logs=logs,
        email_count=email_count,
        requires_old_password=bool(user.password_hash),
        is_backup_admin=is_backup_admin,
        team_label=team_label,
        is_independent_user=user.is_independent_user,
        personal_email=personal_email.masked_summary() if personal_email else None,
        personal_meeting=personal_meeting.masked_summary() if personal_meeting else None,
        latest_application=latest_application,
        latest_join_request=latest_join_request,
        latest_join_summary=latest_join_summary,
        prefill_invite_code=prefill_invite_code,
        effective_formula_limit=effective_formula_limit,
    )


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def change_password():
    return redirect(url_for("account"))


@app.route("/dashboard")
@login_required
def dashboard():
    if session.get("onboarding_started") and current_user.needs_first_login_onboarding:
        from registration_onboarding import mark_onboarding_completed_if_started
        mark_onboarding_completed_if_started(current_user._get_current_object(), reason="用户进入工作台自动结束首次引导")
    device_key()
    can_view_mail = user_has_permission(current_user, "mail.mailbox.view")
    can_extract_mail = user_has_permission(current_user, "mail.code.use")
    emails = [] if (current_user.is_system_admin or not can_view_mail) else current_user.get_accessible_emails()
    admins = []
    selected_admin_id = request.args.get("admin_id", type=int)
    if current_user.is_system_admin:
        from meeting_scope import canonical_team_owners
        admins = canonical_team_owners(User.query.filter(User.role.in_(["admin", "system_admin"])).order_by(User.username).all())
        if selected_admin_id is None and "admin_id" not in request.args:
            default_admin = next(
                (a for a in admins if "陈超" in (a.display_name or "") or "陈超" in (a.username or "")),
                None,
            )
            if default_admin:
                selected_admin_id = default_admin.id
        if selected_admin_id is None:
            emails = []
        else:
            if not 0 < selected_admin_id <= 2**63 - 1:
                abort(400, description="请选择有效的管理员。")
            selected_admin = db.session.get(User, selected_admin_id)
            if not selected_admin or not selected_admin.is_admin:
                abort(400, description="请选择有效的管理员。")
            emails = EmailConfig.query.filter_by(owner_admin_id=selected_admin.id).order_by(EmailConfig.id).all()
    single_email = current_user.chatgpt_single_email and not current_user.is_admin
    locked = single_email and current_user.chatgpt_login_email_locked()
    email_choices = sorted(emails, key=lambda email: email.id) if single_email and not locked else []
    if single_email:
        emails = [email for email in emails if locked and email.id == current_user.chatgpt_login_email_id]
    cutoff = datetime.utcnow() - timedelta(hours=24)
    usage_counts = active_usage_counts(emails) if current_user.is_system_admin else {}
    usage_summary = sorted(
        [{"email": email, "users": usage_counts.get(email.id, 0)} for email in emails],
        key=lambda item: (-item["users"], item["email"].display_name.lower()),
    )
    user = current_user._get_current_object()
    show_password_notice = bool(user and user.should_show_password_notice())
    now = datetime.utcnow()
    quota_hints = build_quota_hints(emails, now=now)
    rank_by_email_id = {hint["email_id"]: hint["rank"] for hint in quota_hints}
    emails.sort(key=lambda email: (rank_by_email_id[email.id], email.display_name))
    default_refresh = to_beijing_time(now + timedelta(hours=5))
    minute_options = ["", "00", "05", "10", "15", "20", "25", "30", "35", "40", "45", "50", "55"]
    if f"{default_refresh.minute:02d}" not in minute_options:
        minute_options.append(f"{default_refresh.minute:02d}")
        minute_options.sort(key=lambda value: -1 if value == "" else int(value))
    latest_join_request = (
        TeamJoinRequest.query.filter_by(user_id=user.id)
        .order_by(TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc())
        .first()
        if user.is_independent_user
        else None
    )
    return render_template(
        "dashboard.html",
        emails=emails,
        quota_hints=quota_hints,
        show_password_notice=show_password_notice,
        admins=admins,
        selected_admin_id=selected_admin_id,
        extraction_notice=PROTECTION_NOTICE if user.extraction_rate_limit_enabled or single_email else "",
        extraction_message=PROTECTION_BLOCKED if extraction_disabled(user) else "",
        extraction_activity=recent_extraction_stats(user),
        recent_extractions=recent_extraction_records(user),
        single_chatgpt_email=single_email,
        chatgpt_email_locked=locked,
        chatgpt_email_until=user.chatgpt_login_email_until,
        chatgpt_email_choices=email_choices,
        usage_counts=usage_counts,
        usage_summary=usage_summary,
        default_refresh_hour=default_refresh.hour,
        default_refresh_date=default_refresh.date().isoformat(),
        default_refresh_minute=f"{default_refresh.minute:02d}",
        minute_options=minute_options,
        is_independent_user=user.is_independent_user,
        latest_join_request=latest_join_request,
        can_view_mail=can_view_mail,
        can_extract_mail=can_extract_mail,
    )


@app.post("/account/chatgpt-login-email")
@login_required
def choose_chatgpt_login_email():
    if current_user.is_admin or not current_user.chatgpt_single_email:
        abort(403)
    email_id = form_id("email_id")
    now = datetime.now(timezone.utc)
    uid = current_user.id
    authorized = select(user_email_permissions.c.email_id).where(
        user_email_permissions.c.user_id == uid, user_email_permissions.c.email_id == email_id,
    ).exists()
    changed = db.session.execute(
        update(User)
        .where(User.id == uid, User.is_active_flag.is_(True), User.role == "user",
               User.chatgpt_single_email.is_(True), authorized,
               or_(User.chatgpt_login_email_until.is_(None),
                   User.chatgpt_login_email_until <= now.replace(tzinfo=None)))
        .values(chatgpt_login_email_id=email_id, chatgpt_login_email_until=restriction_expiry(now))
        .execution_options(synchronize_session=False)
    ).rowcount
    if not changed:
        db.session.rollback()
        if current_user.chatgpt_login_email_locked():
            flash("所选登录邮箱已锁定，到期后才可重新选择。", "warning")
            return redirect(url_for("dashboard"))
        abort(403, description="该邮箱当前不可选择。")
    LogManager.add_log(current_user._get_current_object(), email_config=db.session.get(EmailConfig, email_id),
                       action="chatgpt_login_email_selected", status="success",
                       message="已选择14 天内使用该邮箱登录 ChatGPT", commit=False)
    db.session.commit()
    flash("已保存 ChatGPT 登录邮箱。到期后可重新选择。", "success")
    return redirect(url_for("dashboard"))


def meeting_enabled() -> bool:
    return bool(app.config.get("TENCENT_MEETING_ENABLED"))


from meeting_scope import active_credential_for, active_team, availability as meeting_availability, booking_scope, can_book_with, can_manage_team, canonical_team_owners, credential_for, matches_booking, resource_granted, settings_id, team_credentials, team_permission, team_users, teams_for, usable


def _cached_active_team(user: User):
    if not user or not user.is_active:
        return None
    if not has_request_context():
        return active_team(user)
    cache = getattr(request, "_meeting_team_cache", None)
    if cache is None:
        cache = {}
        request._meeting_team_cache = cache
    key = (user.id, session.get("meeting_team_user_id") == user.id, session.get("meeting_team_id"))
    if key not in cache:
        if session.get("meeting_team_user_id") == user.id:
            cache[key] = active_team(user)
        else:
            base = user.effective_team
            cache[key] = base if base and base.status == "active" else None
    return cache[key]


def _cached_credential_and_grant(user: User, team=None):
    if not user or not user.is_active:
        return None, False
    if team is None:
        team = _cached_active_team(user)
    if not has_request_context():
        cred = credential_for(user)
        return cred, resource_granted(user, cred)
    cache = getattr(request, "_meeting_cred_cache", None)
    if cache is None:
        cache = {}
        request._meeting_cred_cache = cache
    selected_cred_id = session.get("meeting_credential_id") if session.get("meeting_credential_user_id") == user.id else None
    key = (user.id, team.id if team else None, selected_cred_id, bool(user.is_independent_user))
    if key not in cache:
        cred = credential_for(user)
        cache[key] = (cred, resource_granted(user, cred))
    return cache[key]


def meeting_access_allowed(user: User) -> bool:
    if not user or not user.is_active:
        return False
    cache = None
    key = None
    if has_request_context():
        cache = getattr(request, "_meeting_perm_cache", None)
        if cache is None:
            cache = {}
            request._meeting_perm_cache = cache
        key = ("access", user.id, getattr(user, "team_id", None), session.get("meeting_team_id"))
        if key in cache:
            return cache[key]
    team = _cached_active_team(user)
    cred, granted = _cached_credential_and_grant(user, team)
    if team is not None:
        allowed = bool(usable(cred) and granted and (can_manage_team(user, team) or team_permission(user, team, "meeting.book.use")))
    elif user.is_independent_user:
        allowed = bool(usable(cred) and granted)
    elif user.is_system_admin:
        allowed = team is None
    else:
        allowed = bool(not user.is_admin and user.team_id is None and user.parent_admin_id is None
                       and user.registration_source == "legacy" and user.meeting_access and user.meeting_access.enabled)
    if cache is not None and key is not None:
        cache[key] = allowed
    return allowed


def meeting_calendar_allowed(user: User) -> bool:
    if meeting_access_allowed(user):
        return True
    if not user or not user.is_active or getattr(user, "is_independent_user", False):
        return False
    cache = None
    key = None
    if has_request_context():
        cache = getattr(request, "_meeting_perm_cache", None)
        if cache is None:
            cache = {}
            request._meeting_perm_cache = cache
        key = ("calendar", user.id, getattr(user, "team_id", None), session.get("meeting_team_id"))
        if key in cache:
            return cache[key]
    team = _cached_active_team(user)
    cred, granted = _cached_credential_and_grant(user, team)
    allowed = bool(team and usable(cred) and granted and team_permission(user, team, "meeting.calendar.view"))
    if cache is not None and key is not None:
        cache[key] = allowed
    return allowed


def meeting_series_allowed(user: User) -> bool:
    if not meeting_access_allowed(user):
        return False
    if user.is_admin or getattr(user, "is_independent_user", False):
        return True
    cache = None
    key = None
    if has_request_context():
        cache = getattr(request, "_meeting_perm_cache", None)
        if cache is None:
            cache = {}
            request._meeting_perm_cache = cache
        key = ("series", user.id, getattr(user, "team_id", None), session.get("meeting_team_id"))
        if key in cache:
            return cache[key]
    team = _cached_active_team(user)
    allowed = team_permission(user, team, "meeting.series.use") if team else user_has_permission(user, "meeting.series.use")
    if cache is not None and key is not None:
        cache[key] = allowed
    return allowed


def meeting_oauth_operator(user: User) -> bool:
    return bool(user and user.is_active and user.username == os.environ.get("MEETING_OAUTH_OPERATOR", ""))


def meeting_auth_access_allowed(user: User) -> bool:
    return bool(user and user.is_active and (
        user.is_system_admin or (
            meeting_oauth_operator(user) and session.get("meeting_oauth_verified_user") == user.get_id()
            and session.get("meeting_oauth_verified_until", 0) > time.time()
        )
    ))


def meeting_access_response():
    if not meeting_enabled():
        return jsonify({"error": "腾讯会议功能未启用"}), 404
    if not current_user.is_authenticated or not meeting_access_allowed(current_user):
        issue = meeting_availability(current_user, for_booking=True) if current_user.is_authenticated else None
        return jsonify(error=issue[1] if issue else "没有腾讯会议预约权限",
                       code=issue[0] if issue else "booking_forbidden"), 403
    return None


def meeting_scope_response(data):
    if "team_id" in data:
        team = active_team(current_user)
        if not team or str(data["team_id"]) != str(team.id):
            return jsonify(error="当前团队已变更，请刷新会议页面再提交。"), 403
    if "credential_id" in data and str(data["credential_id"]) != str(_active_meeting_credential_id()):
        return jsonify(error="当前会议账号已变更，请刷新会议页面再提交。"), 403
    return None


def meeting_calendar_response():
    if not meeting_enabled():
        return jsonify({"error": "腾讯会议功能未启用"}), 404
    if not current_user.is_authenticated or not meeting_calendar_allowed(current_user):
        issue = meeting_availability(current_user) if current_user.is_authenticated else None
        return jsonify(error=issue[1] if issue else "没有查看会议日历权限",
                       code=issue[0] if issue else "calendar_forbidden"), 403
    return None


def parse_meeting_time(value: str):
    try:
        if not isinstance(value, str):
            return None
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _active_meeting_credential_id(user=None):
    target = user or (current_user if current_user.is_authenticated else None)
    cred = credential_for(target)
    return cred.id if cred else None


def _apply_credential_scope(query, credential_id):
    if credential_id is not None:
        return query.filter(MeetingBooking.credential_id == credential_id)
    return query.filter(MeetingBooking.credential_id.is_(None))


def meeting_conflict(start_time, end_time, exclude_id=None, credential_id=None):
    buffer_minutes = 0
    if app.config.get("MEETING_V2_ENABLED"):
        credential = db.session.get(MeetingCredential, credential_id) if credential_id else None
        settings = db.session.get(MeetingSettings, settings_id(credential))
        buffer_minutes = max(0, min(int(settings.buffer_minutes if settings else 10), 30))
    occupied_start = start_time - timedelta(minutes=buffer_minutes)
    occupied_end = end_time + timedelta(minutes=buffer_minutes)
    query = _apply_credential_scope(
        MeetingBooking.query.filter(
            MeetingBooking.status.in_(["pending", "creating", "remote_unknown", "reconciling", "confirmed", "update_pending", "updating", "update_failed", "cancel_pending", "cancelling", "cancel_failed"]),
            or_(
                and_(MeetingBooking.start_time < occupied_end, MeetingBooking.end_time > occupied_start),
                and_(
                    MeetingBooking.previous_start_time.isnot(None),
                    MeetingBooking.previous_start_time < occupied_end,
                    MeetingBooking.previous_end_time > occupied_start,
                ),
            ),
        ),
        credential_id,
    )
    if exclude_id:
        query = query.filter(MeetingBooking.id != exclude_id)
    for booking in query.order_by(MeetingBooking.start_time).all():
        if (booking.start_time < occupied_end and booking.end_time + timedelta(minutes=buffer_minutes) > start_time) or (booking.previous_start_time and booking.previous_start_time < occupied_end and booking.previous_end_time + timedelta(minutes=buffer_minutes) > start_time):
            return booking
    return None


def _meeting_payload(booking):
    return {"id": booking.id, "user_id": booking.user_id, "title": booking.title,
            "start_time": booking.start_time.isoformat(), "end_time": booking.end_time.isoformat(),
            "status": booking.status, "meeting_id": booking.provider_meeting_id,
            "meeting_code": booking.provider_meeting_code, "join_url": booking.provider_join_url,
            "error_code": booking.error_code, "error_message": booking.error_message,
            "series_id": booking.series_id, "kind": booking.kind, "revision": booking.revision}


def _meeting_team_query(actor):
    team = active_team(actor)
    if team:
        return team_users(team).filter(User.is_active_flag.is_(True))
    if actor.is_system_admin:
        return User.query.filter(User.is_active_flag.is_(True))
    owner = actor.id if actor.is_admin else actor.parent_admin_id
    query = User.query.filter(User.is_active_flag.is_(True))
    if owner is None:
        return query.filter(User.id == actor.id)
    owners = managed_admin_ids(actor) if actor.is_admin else {owner}
    return query.filter(or_(User.id.in_(owners), User.parent_admin_id.in_(owners)))


def _meeting_conflict_response(booking, prefix="该时间段已有预约"):
    start, end = booking.start_time, booking.end_time
    credential = db.session.get(MeetingCredential, booking.credential_id) if booking.credential_id else None
    settings = db.session.get(MeetingSettings, settings_id(credential))
    buffer = int(settings.buffer_minutes if settings else 10) if app.config.get("MEETING_V2_ENABLED") else 0
    payload = {"error": f"{prefix}，请选择空闲时段。占用时间：{start + timedelta(hours=8):%Y-%m-%d %H:%M} 至 {end + timedelta(hours=8):%Y-%m-%d %H:%M}（北京时间；会后另保留 {buffer} 分钟缓冲）",
               "conflict_start": start.isoformat() + "Z", "conflict_end": end.isoformat() + "Z"}
    db.session.rollback()
    return jsonify(payload), 409


def _meeting_risk_guard(user_id, occurrences=1):
    """Apply conservative account protection before any remote create call.

    Idempotency is checked by the caller first. This guard then limits burst
    creation across all users and per user. It never retries or calls tmeet.
    Tests bypass operational throttles while retaining validation coverage.
    """
    if app.testing or os.environ.get("MEETING_RISK_GUARD", "true").lower() != "true":
        return None
    now = datetime.utcnow()
    actor = db.session.get(User, user_id)
    credential = credential_for(actor)
    if credential and credential.rate_limited_until and credential.rate_limited_until > now:
        retry_after = max(5, int((credential.rate_limited_until - now).total_seconds()))
        return jsonify({"error": f"腾讯会议账号触发保护性限流退避，请约 {retry_after} 秒后再预约", "retry_after": retry_after}), 429
    settings = db.session.get(MeetingSettings, settings_id(credential))
    query = _apply_credential_scope(MeetingBooking.query, credential.id if credential else None)
    cooldown = max(1, min(int(settings.risk_cooldown_seconds if settings else 5), 300))
    if query.filter(MeetingBooking.status == "remote_unknown",
            MeetingBooking.updated_at >= now - timedelta(minutes=10)).first():
        return jsonify({"error": "腾讯会议最近存在结果待核实的请求，系统暂缓新建以保护账号，请管理员先核实", "retry_after": 600}), 429
    daily_limit = max(1, min(int(settings.daily_create_limit if settings else 100), 500))
    recent = query.filter(
        MeetingBooking.created_at >= now - timedelta(seconds=cooldown),
        MeetingBooking.status.in_(["pending", "creating", "confirmed", "remote_unknown", "cancel_pending", "cancelling"]),
    ).count()
    if recent:
        return jsonify({"error": f"为保护腾讯会议账号，系统正在冷却，请约 {cooldown} 秒后再预约", "retry_after": cooldown}), 429
    local = now + timedelta(hours=8)
    day_start = datetime(local.year, local.month, local.day) - timedelta(hours=8)
    total = query.filter(MeetingBooking.created_at >= day_start).count()
    if total + max(1, occurrences) > daily_limit:
        return jsonify({"error": "今日系统预约次数已达到安全上限，请联系系统管理员", "retry_after": 86400}), 429
    return None


def _credential_health_payload(cred, now=None):
    now = now or datetime.utcnow()
    local = now + timedelta(hours=8)
    day_start = datetime(local.year, local.month, local.day) - timedelta(hours=8)
    base_q = _apply_credential_scope(MeetingBooking.query, cred.id if cred else None)
    pending_tasks = base_q.filter(MeetingBooking.status.in_(["pending", "creating", "cancel_pending", "cancelling", "update_pending", "updating", "reconciling"])).count()
    unknown_tasks = base_q.filter(MeetingBooking.status.in_(["remote_unknown", "cancel_failed", "update_failed"])).count()
    risk_24h = base_q.filter(
        MeetingBooking.status.in_(["failed", "cancel_failed", "update_failed", "remote_unknown"]),
        MeetingBooking.updated_at >= now - timedelta(hours=24),
    ).count()
    today_created = base_q.filter(MeetingBooking.created_at >= day_start).count()
    if cred is None:
        settings = db.session.get(MeetingSettings, 1)
        return {
            "id": None,
            "scope_type": "platform",
            "scope_id": 0,
            "account_label": "平台默认账号",
            "auth_status": "authenticated" if (settings and settings.auth_ok) else ("expired" if settings and settings.auth_ok is False else "unknown"),
            "is_default": True,
            "is_enabled": True,
            "last_success_at": None,
            "last_checked_at": settings.worker_seen_at.isoformat() + "Z" if settings and settings.worker_seen_at else None,
            "last_error_code": settings.worker_error if settings else None,
            "last_error_at": None,
            "last_error_message": "",
            "consecutive_failures": 0,
            "rate_limited_until": None,
            "pending_tasks": pending_tasks,
            "unknown_tasks": unknown_tasks,
            "last_24h_risk_events": risk_24h,
            "today_created_count": today_created,
        }
    summary = cred.masked_summary()
    summary.update({
        "pending_tasks": pending_tasks,
        "unknown_tasks": unknown_tasks,
        "last_24h_risk_events": risk_24h,
        "today_created_count": today_created,
    })
    return summary


@app.route("/admin/meeting-health")
@login_required
def meeting_health_api():
    team = active_team(current_user)
    can_team_manage = can_manage_team(current_user, team)
    if not current_user.is_system_admin and not can_team_manage:
        abort(403)
    now = datetime.utcnow()
    active_cred = credential_for(current_user)
    settings = db.session.get(MeetingSettings, settings_id(active_cred)) or db.session.get(MeetingSettings, 1)
    platform_settings = db.session.get(MeetingSettings, 1)
    if team:
        scoped_creds = team_credentials(team, include_disabled=True)
        accounts = [_credential_health_payload(c, now) for c in scoped_creds]
        active_summary = next((a for a in accounts if active_cred and a["id"] == active_cred.id), accounts[0] if accounts else None)
    elif current_user.is_system_admin:
        all_team_creds = MeetingCredential.query.filter_by(scope_type="team").order_by(MeetingCredential.scope_id, MeetingCredential.is_default.desc(), MeetingCredential.id).all()
        accounts = [_credential_health_payload(None, now)] + [_credential_health_payload(c, now) for c in all_team_creds]
        active_summary = accounts[0]
    else:
        accounts = [_credential_health_payload(active_cred, now)] if active_cred else []
        active_summary = accounts[0] if accounts else None
    scoped_booking_q = _apply_credential_scope(MeetingBooking.query, active_cred.id if active_cred else None) if team else MeetingBooking.query
    active = scoped_booking_q.filter(MeetingBooking.status.in_(["pending", "creating", "cancel_pending", "cancelling", "remote_unknown"])).count()
    failed = scoped_booking_q.filter(MeetingBooking.status.in_(["failed", "cancel_failed", "update_failed", "remote_unknown"]),
        MeetingBooking.updated_at >= now - timedelta(hours=24)).count()
    return jsonify({
        "protection_enabled": os.environ.get("MEETING_RISK_GUARD", "true").lower() == "true",
        "last_saved_auth_ok": (active_cred.auth_status == "authenticated") if active_cred else (platform_settings.auth_ok if platform_settings else None),
        "active_tasks": active,
        "last_24h_risk_events": failed,
        "active_account": active_summary,
        "accounts": accounts,
        "limits": {
            "cooldown_seconds": settings.risk_cooldown_seconds if settings else 5,
            "daily_create_limit": settings.daily_create_limit if settings else 100,
            "user_daily_create_limit": None,
            "max_concurrent_cli_tasks": 1,
            "unknown_pause_seconds": 600,
            "automatic_verify_max_attempts": 3,
            "automatic_verify_interval_seconds": 600,
            "stale_claim_seconds": 300,
        },
    })


@app.route("/api/meeting/history/clear", methods=["POST"])
@login_required
def clear_meeting_history():
    denied = meeting_access_response()
    if denied: return denied
    from meeting_management import current_meetings
    now = datetime.utcnow()
    query = booking_scope(MeetingBooking.query.filter_by(user_id=current_user.id, hidden_at=None), current_user)
    count = current_meetings(query, now)[1].update({"hidden_at": now}, synchronize_session=False)
    db.session.commit()
    if request.mimetype == "application/x-www-form-urlencoded" and request.headers.get("X-Requested-With") != "XMLHttpRequest":
        flash(f"已清除 {count} 条历史预约记录，管理员仍可查看", "success")
        if request.form.get("source") == "history":
            return redirect(url_for("personal_meeting_history"))
        return redirect(url_for("meeting_page"))
    return jsonify({"hidden_count": count})


@app.route("/api/meeting/calendar")
@login_required
def meeting_calendar_api():
    denied = meeting_calendar_response()
    if denied: return denied
    team = active_team(current_user)
    cred_id = _active_meeting_credential_id()
    req_team_id = request.args.get("team_id")
    if req_team_id is not None and req_team_id != "":
        if not team or str(team.id) != str(req_team_id):
            return jsonify({"error": "当前团队已变更，请刷新页面。", "code": "scope_changed"}), 409
    req_cred_id = request.args.get("credential_id")
    if req_cred_id is not None and req_cred_id != "":
        if str(cred_id or "") != str(req_cred_id):
            return jsonify({"error": "当前会议账号已变更，请刷新页面。", "code": "scope_changed"}), 409
    try:
        day = date.fromisoformat(request.args.get("date", ""))
    except ValueError:
        return jsonify({"error": "日期格式无效"}), 400
    start = datetime.combine(day, datetime.min.time()) - timedelta(hours=8)
    settings = db.session.get(MeetingSettings, settings_id(credential_for(current_user)))
    buffer = max(0, min(int(settings.buffer_minutes if settings else 10), 30)) if app.config.get("MEETING_V2_ENABLED") else 0
    # Include the following morning so late-night starts can be checked against the longest form duration.
    window_end = start + timedelta(days=1, hours=4, minutes=buffer)
    window_start = start - timedelta(minutes=buffer)
    rows = _apply_credential_scope(
        MeetingBooking.query.filter(
            MeetingBooking.status.in_([
                "pending", "creating", "confirmed", "cancel_pending", "cancelling", "cancel_failed",
                "remote_unknown", "reconciling", "update_pending", "updating", "update_failed",
            ]),
            or_(
                (MeetingBooking.start_time < window_end) & (MeetingBooking.end_time > window_start),
                (MeetingBooking.previous_start_time < window_end) & (MeetingBooking.previous_end_time > window_start),
            ),
        ),
        cred_id,
    ).all()
    windows = set()
    meeting_windows = set()
    buffer_windows = set()
    for booking in rows:
        for begin, end in [(booking.start_time, booking.end_time), (booking.previous_start_time, booking.previous_end_time)]:
            if begin and end and begin < window_end and end > window_start:
                windows.add((begin, end + timedelta(minutes=buffer)))
                meeting_windows.add((begin, end))
                if buffer > 0:
                    buffer_windows.add((end, end + timedelta(minutes=buffer)))
    response = jsonify({
        "date": day.isoformat(),
        "buffer_minutes": buffer,
        "team_id": team.id if team else None,
        "credential_id": cred_id,
        "busy": [{"start": begin.isoformat() + "Z", "end": end.isoformat() + "Z"} for begin, end in sorted(windows)],
        "meetings": [{"start": begin.isoformat() + "Z", "end": end.isoformat() + "Z"} for begin, end in sorted(meeting_windows)],
        "buffers": [{"start": begin.isoformat() + "Z", "end": end.isoformat() + "Z"} for begin, end in sorted(buffer_windows)],
    })
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/admin/meeting-history")
@login_required
def admin_meeting_history():
    if not current_user.is_admin: abort(403)
    return app.view_functions["meeting_overview"]()


@app.route("/admin/meeting-emails", methods=["GET", "POST"])
@app.route("/admin/meeting-notifications", methods=["GET", "POST"], endpoint="admin_meeting_notifications")
@login_required
def admin_meeting_emails():
    if not current_user.is_admin: abort(403)
    scope = current_user.managed_user_query()
    if not current_user.is_system_admin:
        scope = scope.filter(User.is_active_flag.is_(True))
    search = (request.args.get("q") or "").strip()[:120]
    page = max(1, request.args.get("page", 1, type=int))
    return_url = url_for("admin_meeting_notifications", q=search or None, page=page if page > 1 else None)
    if request.method == "POST":
        target = scope.filter(User.id == request.form.get("user_id", type=int)).first()
        if not target: abort(403)
        try:
            email = validate_alert_email(request.form.get("email", ""))
            if not email: raise ValueError("请填写有效邮箱")
        except ValueError as exc:
            flash(str(exc), "danger")
            return redirect(return_url)
        pref = db.session.get(MeetingPreference, target.id)
        if not pref:
            pref = MeetingPreference(user_id=target.id)
            db.session.add(pref)
        pref.email = email
        pref.email_enabled = request.form.get("email_enabled") == "1"
        db.session.commit()
        flash("会议通知邮箱已保存", "success")
        return redirect(return_url)
    if search:
        term = "%" + search + "%"
        scope = scope.filter(or_(User.username.ilike(term), User.display_name.ilike(term)))
    pagination = scope.order_by(User.username, User.id).paginate(page=page, per_page=30, error_out=False)
    users = pagination.items
    preferences = {p.user_id: p for p in MeetingPreference.query.filter(
        MeetingPreference.user_id.in_([u.id for u in users])).all()} if users else {}
    addresses = {
        u.id: (preferences[u.id].email if preferences.get(u.id) and preferences[u.id].email else
               u.username + "@qq.com" if u.username.isdigit() else u.alert_email or u.bound_email or "").strip()
        for u in users
    }
    qq_users = User.query.filter(User.is_active_flag.is_(True)).order_by(User.username).all() if current_user.is_system_admin else []
    return render_template("meeting_emails.html", users=users, addresses=addresses,
        preferences=preferences, qq_users=qq_users, search=search, pagination=pagination,
        show_team_account=can_manage_team(current_user, active_team(current_user)), qq_assistant_enabled=app.config.get("QQ_ASSISTANT_ENABLED", False))


def _meeting_recipients(data):
    ids = data.get("recipient_user_ids", data.get("recipients", []))
    if ids is None:
        return []
    if not isinstance(ids, list) or len(ids) > 50:
        raise ValueError("抄送人必须是系统用户列表")
    result = []
    for raw in ids:
        try:
            user_id = int(raw)
        except (TypeError, ValueError):
            raise ValueError("抄送人无效")
        user = db.session.get(User, user_id)
        if not user or not user.is_active or user.id == current_user.id or not _meeting_team_query(current_user).filter(User.id == user_id).first():
            raise ValueError("抄送人必须是有效的系统用户")
        result.append(user)
    return result


def _attach_recipients(booking, recipients):
    for user in recipients:
        db.session.add(MeetingRecipient(booking_id=booking.id, user_id=user.id))


def _lock_meeting_schedule(credential_id=None):
    if db.engine.dialect.name == "postgresql":
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(9127341, :cred_key)"),
            {"cred_key": int(credential_id or 0)},
        )


def meeting_settings():
    credential = credential_for(current_user) if current_user.is_authenticated else None
    key = settings_id(credential)
    team = active_team(current_user) if current_user.is_authenticated else None
    if team:
        key = -team.id
    settings = db.session.get(MeetingSettings, key)
    if not settings:
        if team:
            Team.query.filter_by(id=team.id).with_for_update().one()
            settings = db.session.get(MeetingSettings, key)
            if settings:
                return settings
        settings = MeetingSettings(id=key)
        db.session.add(settings)
        db.session.commit()
    return settings


@app.route("/api/meeting/settings", methods=["GET", "POST"])
@login_required
def meeting_settings_api():
    if not current_user.is_system_admin and not can_manage_team(current_user, active_team(current_user)):
        abort(403)
    if request.method == "POST":
        data = request.get_json(silent=True) or {}
        settings = meeting_settings()
        for key, lower, upper in (("buffer_minutes", 0, 30), ("reminder_minutes", 15, 60), ("instant_minutes", 15, 240), ("max_occurrences", 1, 50), ("max_future_days", 1, 366)):
            if key in data:
                try:
                    value = int(data[key])
                except (TypeError, ValueError):
                    return jsonify({"error": f"{key} 无效"}), 400
                if not lower <= value <= upper:
                    return jsonify({"error": f"{key} 超出范围"}), 400
                setattr(settings, key, value)
        settings.email_enabled = bool(data.get("email_enabled", settings.email_enabled))
        db.session.commit()
    settings = meeting_settings()
    return jsonify({key: getattr(settings, key) for key in ("buffer_minutes", "reminder_minutes", "instant_minutes", "max_occurrences", "max_future_days", "email_enabled")})


@app.route("/admin/meeting-auth", methods=["GET", "POST"])
@login_required
def admin_meeting_auth():
    """Start or inspect the short-lived official device-authorization flow."""
    payload = request.get_json(silent=True) if request.method == "POST" and request.is_json else None
    if isinstance(payload, dict) and "recovery_code" in payload:
        if not meeting_oauth_operator(current_user):
            abort(403)
        from meeting_auth_monitor import redeem_recovery_code
        if not redeem_recovery_code(payload["recovery_code"]):
            return jsonify(error="恢复码无效或已使用，请联系系统管理员。"), 403
        session["meeting_oauth_verified_user"] = current_user.get_id()
        session["meeting_oauth_verified_until"] = time.time() + 900
        return jsonify(verified=True)
    if not meeting_auth_access_allowed(current_user):
        abort(403)
    from meeting_auth import start as start_meeting_auth, status as meeting_auth_status
    if request.method == "POST":
        reauthorize = isinstance(payload, dict) and payload.get("reauthorize") is True
        result = start_meeting_auth(reauthorize=True) if reauthorize else start_meeting_auth()
    else:
        result = meeting_auth_status()
    response = jsonify(result)
    response.headers["Cache-Control"] = "private, no-store"
    return response


@app.route("/my-meetings")
@app.route("/meeting/list")
@login_required
def my_meetings_redirect():
    return redirect(url_for("meeting_page") + "#my-meetings")


@app.route("/meeting")
@login_required
def meeting_page():
    site_booking_enabled = meeting_enabled()
    booking_allowed = meeting_access_allowed(current_user)
    calendar_allowed = meeting_calendar_allowed(current_user)
    auth_allowed = meeting_auth_access_allowed(current_user)
    oauth_operator = meeting_oauth_operator(current_user)
    independent_needs_meeting = bool(current_user.is_independent_user and not active_team(current_user) and not booking_allowed)
    if not site_booking_enabled and not auth_allowed and not oauth_operator:
        abort(404)
    team = _cached_active_team(current_user)
    cred, granted = _cached_credential_and_grant(current_user, team)
    issue = None
    if team is None:
        owner = current_user if current_user.is_admin and not current_user.is_system_admin else current_user.parent_admin
        if owner and not current_user.effective_team:
            name = owner.display_name or owner.username
            issue = ("team_unbound", f"当前所属团队『{name}』尚未绑定腾讯会议账号，请联系团队管理员『{name}』绑定团队的腾讯会议专业版账号。")
    else:
        def _team_contact():
            admin = team.primary_admin
            return (admin.display_name or admin.username) if admin else "系统管理员"
        if not cred:
            issue = ("team_unbound", f"当前所属团队『{team.name}』尚未绑定腾讯会议账号，请联系团队管理员『{_team_contact()}』绑定团队的腾讯会议专业版账号。") if not team_credentials(team, include_disabled=True) else ("account_disabled", f"团队『{team.name}』当前的腾讯会议账号已停用，请联系团队管理员『{_team_contact()}』启用或切换账号。")
        elif cred.provider_mode == "openapi" or cred.auth_status in {"unconfigured", "idle"}:
            issue = ("team_unbound", f"当前所属团队『{team.name}』尚未绑定腾讯会议账号，请联系团队管理员『{_team_contact()}』绑定团队的腾讯会议专业版账号。")
        elif not usable(cred):
            issue = ("authorization_expired", f"团队『{team.name}』的腾讯会议账号授权不可用，请联系团队管理员『{_team_contact()}』重新授权。")
        elif not granted:
            issue = ("account_not_granted", f"你尚未获得团队『{team.name}』腾讯会议账号使用权限，请联系团队管理员『{_team_contact()}』分配。")
        elif not can_manage_team(current_user, team) and not team_permission(current_user, team, "meeting.book.use"):
            issue = ("booking_forbidden", f"你尚未获得团队『{team.name}』的会议预约权限，请联系团队管理员『{_team_contact()}』开启。")
    if not booking_allowed and not calendar_allowed and not auth_allowed and not oauth_operator and not independent_needs_meeting and not team and not issue:
        abort(403)
    try:
        now = datetime.utcnow()
        next_meeting = None
        bookings = []
        if calendar_allowed:
            from meeting_management import current_meetings, next_confirmed_meeting
            base_query = MeetingBooking.query.filter_by(user_id=current_user.id, hidden_at=None)
            if cred:
                query = base_query.filter(MeetingBooking.credential_id == cred.id)
            elif team or current_user.is_independent_user:
                query = base_query.filter(text("1 = 0"))
            elif current_user.is_system_admin:
                query = base_query.filter(MeetingBooking.credential_id.is_(None))
            else:
                query = base_query.filter(MeetingBooking.credential_id.is_(None), MeetingBooking.user_id == current_user.id)
            bookings = current_meetings(query, now)[0].order_by(MeetingBooking.start_time, MeetingBooking.id).limit(100).all()
            if len(bookings) < 100:
                next_meeting = next((b for b in bookings if b.status == "confirmed" and b.start_time >= now), None)
            else:
                next_meeting = next_confirmed_meeting(query, now)
    except SQLAlchemyError:
        # 历史部署可能尚未完成新增会议字段的迁移。预约入口仍应可打开，
        # 此时只隐藏历史列表，新的预约 API 会继续返回明确的迁移错误。
        db.session.rollback()
        app.logger.exception("meeting_bookings_history_unavailable")
        bookings = []
        next_meeting = None
    recipients = []
    recipient_users = []
    # 通知人员是预约页的可选增强项。线上旧数据库在迁移窗口内可能还没有
    # meeting_preferences 表，因此不能让这段查询阻断整个预约页面。
    try:
        if booking_allowed and app.config["MEETING_EMAIL_NOTIFICATION_ENABLED"]:
            user_pref_rows = (
                _meeting_team_query(current_user)
                .filter(User.id != current_user.id)
                .outerjoin(MeetingPreference, MeetingPreference.user_id == User.id)
                .add_entity(MeetingPreference)
                .order_by(User.username)
                .all()
            )
            for user, pref in user_pref_rows:
                recipient_users.append(user)
                if pref and not pref.email_enabled:
                    continue
                address = (
                    pref.email if pref and pref.email else
                    user.username + "@qq.com" if user.username.isdigit() else user.alert_email or user.bound_email or ""
                ).strip()
                if address:
                    recipients.append({"id": user.id, "label": user.display_name or user.username, "email": address, "parent_admin_id": user.parent_admin_id, "role": user.role})
    except SQLAlchemyError:
        db.session.rollback()
        app.logger.exception("meeting_recipients_unavailable")
    latest_join_request = (
        TeamJoinRequest.query.filter_by(user_id=current_user.id)
        .order_by(TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc())
        .first()
        if current_user.is_independent_user
        else None
    )
    meeting_admins = (
        canonical_team_owners([u for u in recipient_users if u.role == "admin"])
        if current_user.is_system_admin and app.config["MEETING_EMAIL_NOTIFICATION_ENABLED"] and booking_allowed
        else (
            canonical_team_owners(User.query.filter_by(role="admin", is_active_flag=True).order_by(User.username).all())
            if current_user.is_system_admin and app.config["MEETING_EMAIL_NOTIFICATION_ENABLED"]
            else []
        )
    )
    can_manage_current_team = can_manage_team(current_user, team)
    team_accounts = [
        c for c in team_credentials(team, include_disabled=False)
        if can_manage_current_team or resource_granted(current_user, c)
    ] if team else []
    if team:
        if not team_credentials(team, include_disabled=True) or (cred and cred.auth_status in {"unconfigured", "idle"}):
            auth_badge = ("pending", "待授权")
        elif cred is None:
            auth_badge = ("error", "已停用")
        elif cred.auth_status == "authenticated":
            auth_badge = ("ok", "正常")
        elif cred.auth_status in {"starting", "awaiting_authorization"}:
            auth_badge = ("checking", "检查中")
        else:
            auth_badge = ("error", "异常")
    elif current_user.is_independent_user:
        if not cred or cred.auth_status in {"unconfigured", "idle"}:
            auth_badge = ("pending", "待授权")
        elif cred.auth_status == "authenticated":
            auth_badge = ("ok", "正常")
        else:
            auth_badge = ("error", "异常")
    else:
        settings_row = db.session.get(MeetingSettings, 1)
        if settings_row and settings_row.auth_ok is True:
            auth_badge = ("ok", "正常")
        elif settings_row and settings_row.auth_ok is False:
            auth_badge = ("error", "异常")
        else:
            auth_badge = ("checking", "检查中")
    account_display = (
        (cred.account_label or f"账号 #{cred.id}")
        if cred
        else ("平台默认账号" if not team and current_user.is_system_admin else "未绑定")
    )
    return render_template("meeting.html", bookings=bookings, meeting_enabled=site_booking_enabled and booking_allowed,
        meeting_service_enabled=site_booking_enabled,
        meeting_calendar_enabled=site_booking_enabled and calendar_allowed,
        meeting_readonly_view=bool(site_booking_enabled and calendar_allowed and not booking_allowed),
        meeting_series_allowed=meeting_series_allowed(current_user),
        independent_needs_meeting=independent_needs_meeting,
        meeting_issue=issue, meeting_team=team, meeting_credential=cred, meeting_teams=teams_for(current_user).order_by(Team.name).all(),
        meeting_team_accounts=team_accounts,
        meeting_auth_badge=auth_badge,
        meeting_account_display=account_display,
        can_verify_remote=bool(current_user.is_system_admin or can_manage_current_team),
        can_bind_team=can_manage_current_team,
        can_initialize_team=bool(not team and current_user.is_admin and not current_user.is_system_admin and not current_user.effective_team),
        latest_join_request=latest_join_request,
        meeting_auth_manage_allowed=auth_allowed and not team, meeting_oauth_operator=oauth_operator and not team, meeting_recipients=recipients, meeting_now=now, next_meeting=next_meeting,
        meeting_admins=meeting_admins)


@app.post("/meeting/team")
@login_required
def switch_meeting_team():
    session.pop("meeting_credential_id", None)
    session.pop("meeting_credential_team_id", None)
    session.pop("meeting_credential_user_id", None)
    if request.form.get("team_id") == "platform" and current_user.is_system_admin:
        session.pop("meeting_team_id", None)
        session.pop("meeting_team_user_id", None)
        clear_request_permission_cache(current_user.id)
        return redirect(url_for("meeting_page"))
    team_id = request.form.get("team_id", type=int)
    if not team_id or not teams_for(current_user).filter_by(id=team_id).first():
        abort(403)
    session["meeting_team_id"] = team_id
    session["meeting_team_user_id"] = current_user.id
    clear_request_permission_cache(current_user.id)
    target = "module_members" if request.form.get("after") == "members" and current_user.is_admin else "meeting_page"
    return redirect(url_for(target))


@app.post("/meeting/credential")
@login_required
def switch_meeting_credential():
    team = active_team(current_user)
    credential_id = request.form.get("credential_id", type=int)
    if not team or not credential_id:
        abort(403)
    cred = MeetingCredential.query.filter_by(id=credential_id, scope_type="team", scope_id=team.id).first()
    if not cred or not cred.is_enabled or not resource_granted(current_user, cred):
        abort(403)
    session["meeting_credential_id"] = cred.id
    session["meeting_credential_team_id"] = team.id
    session["meeting_credential_user_id"] = current_user.id
    clear_request_permission_cache(current_user.id)
    return redirect(url_for("meeting_page"))


@app.post("/admin/teams/<int:team_id>/delete")
@login_required
def archive_team(team_id):
    team = Team.query.filter_by(id=team_id, status="active").with_for_update().first_or_404()
    if not current_user.is_system_admin and (not current_user.is_admin or team.primary_admin_id != current_user.id):
        abort(403)
    if request.form.get("confirmed") != "yes":
        abort(400, description="请确认删除团队。")
    team.status = "archived"
    team.updated_at = datetime.utcnow()
    LogManager.add_log(current_user._get_current_object(), action="team_archive", status="success",
                       message=f"删除团队 {team.name}（#{team.id}）", module="team", commit=False)
    db.session.commit()
    clear_request_permission_cache()
    flash("团队已删除，成员账号和历史记录已保留。", "success")
    return redirect(url_for("module_members"))


@app.post("/admin/members/delete-accounts")
@login_required
def delete_member_accounts():
    if not current_user.is_system_admin:
        abort(403)
    data = request_json_object()
    if data.get("confirmed") is not True or not isinstance(data.get("user_ids"), list):
        return jsonify(error="请确认永久删除所选账号。"), 400
    ids, invalid = parse_id_list(data["user_ids"])
    if invalid or not 1 <= len(ids) <= 200:
        return jsonify(error="请选择 1 至 200 个账号。"), 400
    targets = User.query.filter(User.id.in_(ids)).order_by(User.id).with_for_update().all()
    if len(targets) != len(ids) or any(not can_manage_user(target) for target in targets):
        abort(403)
    try:
        for target in targets:
            ensure_user_meetings_deletable(target.id)
        for target in targets:
            clear_user_related_records(target)
            clear_user_failure_state(target.id)
            AuditLog.query.filter_by(user_id=target.id).update({AuditLog.user_id: None})
            target.allowed_emails = []
            db.session.delete(target)
        LogManager.add_log(current_user._get_current_object(), action="delete_user", status="success",
                           message=f"永久删除用户账号：{sorted(ids)}", module="account", commit=False)
        db.session.commit()
    except ValueError as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 409
    return jsonify(deleted=ids)


@app.post("/admin/members/<int:user_id>/remove-from-team")
@login_required
def remove_member_from_team(user_id):
    from models import MeetingCredentialGrant, TeamMembership

    team_id = request.form.get("team_id", type=int)
    team = Team.query.filter_by(id=team_id, status="active").with_for_update().first_or_404()
    target = User.query.filter_by(id=user_id, role="user").with_for_update().first_or_404()
    if not can_manage_team(current_user, team) or not team_users(team).filter_by(id=target.id).first():
        abort(403)
    if request.form.get("confirmed") != "yes":
        abort(400, description="请确认移除成员。")
    membership = db.session.get(TeamMembership, (team.id, target.id))
    if membership:
        db.session.delete(membership)
    team_cred_ids = [c.id for c in team_credentials(team, include_disabled=True)]
    if team_cred_ids:
        MeetingCredentialGrant.query.filter(
            MeetingCredentialGrant.credential_id.in_(team_cred_ids),
            MeetingCredentialGrant.user_id == target.id,
        ).delete(synchronize_session=False)
    if target.effective_team == team:
        target.team = None
        target.parent_admin = None
        target.registration_source = "self_user"
        target.session_revision = (target.session_revision or 0) + 1
        target.allowed_emails = []
        for grant in list(target.fine_permissions):
            db.session.delete(grant)
        if target.meeting_access:
            target.meeting_access.enabled = False
        if target.meeting_auth_access:
            target.meeting_auth_access.enabled = False
    LogManager.add_log(current_user._get_current_object(), action="team_member_remove", status="success",
                       message=f"从团队 {team.id} 移除成员 {target.id}", module="team", commit=False)
    db.session.commit()
    clear_request_permission_cache(target.id)
    flash("成员已移出团队，登录账号已保留。", "success")
    return redirect(url_for("module_members"))


@app.post("/meeting/team/initialize")
@login_required
def initialize_meeting_team():
    if not current_user.is_admin or current_user.is_system_admin:
        abort(403)
    owner = User.query.filter_by(id=current_user.id).populate_existing().with_for_update().one()
    team = owner.effective_team
    if not team:
        team = Team.create_for_owner(owner)
        db.session.flush()
        LogManager.add_log(owner, action="team_initialize", status="success",
                           message=f"创建团队 {team.id} 的会议配置范围", module="team", commit=False)
        db.session.commit()
        clear_request_permission_cache(owner.id)
    if not can_manage_team(owner, team) or team.status != "active":
        abort(403)
    return redirect(url_for("meeting_team_account"))


@app.route("/meeting/team/account", methods=["GET", "POST"])
@login_required
def meeting_team_account():
    from models import MeetingCredentialGrant, TeamMembership
    from permissions_catalog import parse_invite_permissions_json, update_booking_permission

    team = active_team(current_user)
    if not can_manage_team(current_user, team):
        abort(403)
    all_creds = team_credentials(team, include_disabled=True)
    req_cred_id = request.values.get("credential_id", type=int)
    if req_cred_id is not None:
        cred = next((c for c in all_creds if c.id == req_cred_id), None)
        if cred is None:
            abort(403)
    else:
        cred = active_credential_for(current_user) or (all_creds[0] if all_creds else None)
    members = team_users(team).filter_by(role="user", is_active_flag=True).order_by(User.username)
    if request.method == "POST":
        if "team_id" in request.form and request.form.get("team_id", type=int) != team.id:
            abort(409, description="当前团队已切换，请刷新后核对成员及账号。")
        operation = request.form.get("operation")
        if operation in {"set_default", "disable_account", "enable_account"}:
            if not cred:
                abort(404)
            Team.query.filter_by(id=team.id, status="active").with_for_update().one()
            if operation == "set_default":
                if not cred.is_enabled:
                    abort(409, description="已停用的账号需先启用后才能设为默认。")
                for item in all_creds:
                    if item.id != cred.id and item.is_default:
                        item.is_default = False
                db.session.flush()
                cred.is_default = True
                session["meeting_credential_id"] = cred.id
                session["meeting_credential_team_id"] = team.id
                session["meeting_credential_user_id"] = current_user.id
                LogManager.add_log(current_user._get_current_object(), action="meeting_account_set_default",
                                   status="success", message=f"团队 {team.id} 将账号 #{cred.id}（{cred.account_label or ''}）设为默认",
                                   module="meeting", commit=False)
                db.session.commit()
                clear_request_permission_cache()
                flash("已更新团队默认腾讯会议账号。", "success")
                return redirect(url_for("meeting_team_account", credential_id=cred.id))
            if operation == "disable_account":
                if request.form.get("confirm_account_change") != "yes":
                    abort(400, description="请勾选确认停用所选腾讯会议账号。")
                cred.is_enabled = False
                cred.is_default = False
                db.session.flush()
                replacement = next((c for c in all_creds if c.id != cred.id and c.is_enabled), None)
                if replacement:
                    replacement.is_default = True
                LogManager.add_log(current_user._get_current_object(), action="meeting_account_disable",
                                   status="success", message=f"团队 {team.id} 停用账号 #{cred.id}（{cred.account_label or ''}），历史会议已保留",
                                   module="meeting", commit=False)
                db.session.commit()
                clear_request_permission_cache()
                flash("已停用该腾讯会议账号，原有历史会议记录已完整保留。", "success")
                return redirect(url_for("meeting_team_account", credential_id=cred.id))
            cred.is_enabled = True
            has_default = any(c.id != cred.id and c.is_enabled and c.is_default for c in all_creds)
            if not has_default:
                cred.is_default = True
            LogManager.add_log(current_user._get_current_object(), action="meeting_account_enable",
                               status="success", message=f"团队 {team.id} 启用账号 #{cred.id}（{cred.account_label or ''}）",
                               module="meeting", commit=False)
            db.session.commit()
            clear_request_permission_cache()
            flash("已启用该腾讯会议账号。", "success")
            return redirect(url_for("meeting_team_account", credential_id=cred.id))
        ids, invalid = parse_id_list(request.form.getlist("user_ids"))
        if invalid or not ids or len(ids) > 200 or operation not in {"grant", "revoke", "enable_booking", "disable_booking"}:
            abort(400)
        if operation in {"revoke", "disable_booking"} and request.form.get("confirm_revoke") != "yes":
            abort(400, description="请确认撤销所选成员的账号使用权限。")
        Team.query.filter_by(id=team.id, status="active").with_for_update().one()
        if operation in {"grant", "revoke"} and not cred:
            abort(409)
        selected = members.filter(User.id.in_(ids)).with_for_update().all()
        if len(selected) != len(set(ids)):
            abort(403)
        for member in selected:
            if operation in {"enable_booking", "disable_booking"}:
                enabled = operation == "enable_booking"
                membership = db.session.get(TeamMembership, (team.id, member.id))
                if member.effective_team == team:
                    update_booking_permission(member, enabled, current_user.id)
                elif membership:
                    payload = parse_invite_permissions_json(membership.permissions_json)
                    permissions = set(payload["permissions"])
                    if enabled:
                        permissions.update({"meeting.book.use", "meeting.calendar.view"})
                    else:
                        permissions.difference_update({"meeting.book.use", "meeting.series.use"})
                    payload["permissions"] = sorted(permissions)
                    membership.permissions_json = json.dumps(payload, ensure_ascii=False)
                continue
            grant = db.session.get(MeetingCredentialGrant, (cred.id, member.id))
            if operation == "grant" and grant is None:
                db.session.add(MeetingCredentialGrant(credential_id=cred.id, user_id=member.id))
            elif operation == "revoke" and grant is not None:
                db.session.delete(grant)
        LogManager.add_log(current_user._get_current_object(), action="meeting_account_" + operation,
                           status="success", message=f"团队 {team.id}，账号 {cred.id if cred else None}，成员 {sorted(ids)}",
                           module="meeting", commit=False)
        db.session.commit()
        clear_request_permission_cache()
        flash("所选成员的会议账号使用权限已更新。", "success")
        return redirect(url_for("meeting_team_account", credential_id=cred.id if cred else None))
    granted = {row.user_id for row in MeetingCredentialGrant.query.filter_by(credential_id=cred.id).all()} if cred else set()
    member_list = members.all()
    bookable = {member.id for member in member_list if team_permission(member, team, "meeting.book.use")}
    now = datetime.utcnow()
    account_health = [_credential_health_payload(c, now) for c in all_creds]
    return render_template("meeting_team_account.html", team=team, members=member_list, granted=granted, bookable=bookable,
                           personal_meeting=cred.masked_summary() if cred else None, can_grant=bool(cred),
                           team_accounts=account_health, selected_cred_id=cred.id if cred else None)


@app.route("/api/meeting/bookings", methods=["GET", "POST"])
@login_required
def meeting_bookings_api():
    denied = meeting_calendar_response() if request.method == "GET" else meeting_access_response()
    if denied:
        return denied
    if request.method == "GET":
        can_manage_records = current_user.is_system_admin or can_manage_team(current_user, active_team(current_user))
        query = MeetingBooking.query if can_manage_records and request.args.get("scope") != "mine" else MeetingBooking.query.filter_by(user_id=current_user.id, hidden_at=None)
        query = booking_scope(query, current_user)
        requested_ids = request.args.get("ids")
        if requested_ids is not None:
            parts = requested_ids.split(",")
            if len(parts) > 100 or any(not part.isdigit() or len(part) > 10 for part in parts):
                return jsonify({"error": "预约编号无效"}), 400
            query = query.filter(MeetingBooking.id.in_([int(part) for part in parts]))
        return jsonify({"bookings": [_meeting_payload(b) for b in query.order_by(MeetingBooking.start_time.desc()).limit(200).all()]})
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "请求必须是 JSON 对象"}), 400
    scoped_denial = meeting_scope_response(data)
    if scoped_denial:
        return scoped_denial
    request_id = str(data.get("request_id") or "").strip()
    try: title = meeting_title(data)
    except ValueError as exc: return jsonify(error=str(exc)),400
    start_time, end_time = parse_meeting_time(data.get("start_time")), parse_meeting_time(data.get("end_time"))
    if not request_id or len(request_id) > 64:
        return jsonify({"error": "request_id 必填"}), 400
    if not title or len(title) > 200 or not start_time or not end_time or end_time <= start_time:
        return jsonify({"error": "会议主题或时间无效"}), 400
    if start_time <= datetime.utcnow():
        return jsonify({"error": "开始时间必须晚于当前时间"}), 400
    existing = MeetingBooking.query.filter_by(request_id=request_id).first()
    if existing:
        if existing.user_id != current_user.id or not matches_booking(current_user, existing):
            return jsonify({"error": "预约请求标识不可用"}), 403
        if (existing.title, existing.start_time, existing.end_time) != (title, start_time, end_time):
            return jsonify({"error": "重复请求的内容不一致"}), 409
        return jsonify({"booking": {"id": existing.id, "status": existing.status}, "idempotent": True}), 200
    cred_id = _active_meeting_credential_id()
    if db.engine.dialect.name == "postgresql":
        _lock_meeting_schedule(cred_id)
        existing = MeetingBooking.query.filter_by(request_id=request_id).first()
        if existing:
            db.session.rollback()
            if existing.user_id != current_user.id or not matches_booking(current_user, existing):
                return jsonify({"error": "预约请求标识不可用"}), 403
            if (existing.title, existing.start_time, existing.end_time) != (title, start_time, end_time):
                return jsonify({"error": "重复请求的内容不一致"}), 409
            return jsonify({"booking": {"id": existing.id, "status": existing.status}, "idempotent": True})
    risk_denied = _meeting_risk_guard(current_user.id)
    if risk_denied: return risk_denied
    conflict = meeting_conflict(start_time, end_time, credential_id=cred_id)
    if conflict:
        return _meeting_conflict_response(conflict)
    try:
        recipients = _meeting_recipients(data)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    booking = MeetingBooking(user_id=current_user.id, request_id=request_id, title=title, start_time=start_time, end_time=end_time, status="pending", credential_id=cred_id)
    db.session.add(booking)
    try:
        db.session.flush()
        _attach_recipients(booking, recipients)
        LogManager.add_log(
            current_user._get_current_object(),
            action="meeting_book",
            status="success",
            message=f"发起会议预约「{title}」",
            ip_address=client_ip(),
            device=client_device(),
            module="meeting",
            target_object=f"会议:{title[:120]}",
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = MeetingBooking.query.filter_by(request_id=request_id).first()
        if existing:
            if existing.user_id != current_user.id or not matches_booking(current_user, existing):
                return jsonify({"error": "预约请求标识不可用"}), 403
            if (existing.title, existing.start_time, existing.end_time) != (title, start_time, end_time):
                return jsonify({"error": "重复请求的内容不一致"}), 409
            return jsonify({"booking": {"id": existing.id, "status": existing.status}, "idempotent": True}), 200
        raise
    _notify_worker_lane("meeting")
    _kick_inline_meeting_worker(booking.id)
    return jsonify({"booking": {"id": booking.id, "status": booking.status}}), 201


@app.route("/api/meeting/instant", methods=["POST"])
@login_required
def instant_meeting_api():
    denied = meeting_access_response()
    if denied:
        return denied
    data = request.get_json(silent=True) or {}
    scoped_denial = meeting_scope_response(data)
    if scoped_denial:
        return scoped_denial
    request_id = str(data.get("request_id") or "").strip()
    if not request_id or len(request_id) > 64:
        return jsonify({"error": "request_id 必填"}), 400
    try:
        minutes = int(data.get("duration_minutes", meeting_settings().instant_minutes))
    except (TypeError, ValueError):
        return jsonify({"error": "会议时长无效"}), 400
    if minutes not in {30, 60, 90, 120}:
        return jsonify({"error": "立即会议时长仅支持 30/60/90/120 分钟"}), 400
    existing = MeetingBooking.query.filter_by(request_id=request_id).first()
    if existing:
        if existing.user_id != current_user.id or not matches_booking(current_user, existing):
            return jsonify({"error": "预约请求标识不可用"}), 403
        return jsonify({"booking": _meeting_payload(existing), "idempotent": True})
    now = datetime.utcnow()
    start = now
    end = now + timedelta(minutes=minutes)
    try: title = meeting_title(data)
    except ValueError as exc: return jsonify(error=str(exc)),400
    cred_id = _active_meeting_credential_id()
    _lock_meeting_schedule(cred_id)
    risk_denied = _meeting_risk_guard(current_user.id)
    if risk_denied: return risk_denied
    conflict = meeting_conflict(start, end, credential_id=cred_id)
    if conflict:
        return _meeting_conflict_response(conflict)
    try:
        recipients = _meeting_recipients(data)
    except ValueError as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400
    booking = MeetingBooking(user_id=current_user.id, request_id=request_id, title=title,
                             start_time=start, end_time=end, status="pending", kind="instant", credential_id=cred_id)
    db.session.add(booking)
    try:
        db.session.flush(); _attach_recipients(booking, recipients)
        LogManager.add_log(
            current_user._get_current_object(),
            action="meeting_instant",
            status="success",
            message=f"发起立即会议「{title}」",
            ip_address=client_ip(),
            device=client_device(),
            module="meeting",
            target_object=f"会议:{title[:120]}",
            commit=False,
        )
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        existing = MeetingBooking.query.filter_by(request_id=request_id).first()
        if existing and existing.user_id == current_user.id:
            return jsonify({"booking": _meeting_payload(existing), "idempotent": True})
        return jsonify({"error": "预约请求标识不可用"}), 409
    _notify_worker_lane("meeting")
    _kick_inline_meeting_worker(booking.id)
    return jsonify({"booking": _meeting_payload(booking)}), 201


@app.route("/api/meeting/series", methods=["POST"])
@login_required
def meeting_series_api():
    if not app.config["MEETING_SERIES_ENABLED"]:
        return jsonify(error="周期会议功能暂时关闭"), 503
    denied = meeting_access_response()
    if denied:
        return denied
    if not meeting_series_allowed(current_user):
        return jsonify({"error": "没有周期会议创建权限"}), 403
    data = request.get_json(silent=True) or {}
    scoped_denial = meeting_scope_response(data)
    if scoped_denial:
        return scoped_denial
    request_id = str(data.get("request_id") or "").strip()
    if not request_id or len(request_id) > 64:
        return jsonify({"error": "request_id 必填"}), 400
    existing_series = MeetingSeries.query.filter_by(request_id=request_id).first()
    if existing_series:
        if existing_series.user_id != current_user.id or not existing_series.bookings or not all(matches_booking(current_user, b) for b in existing_series.bookings):
            return jsonify({"error": "预约请求标识不可用"}), 403
        return jsonify({"series_id": existing_series.id, "bookings": [_meeting_payload(b) for b in existing_series.bookings], "idempotent": True})
    start = parse_meeting_time(data.get("start_time"))
    if not start or start <= datetime.utcnow():
        return jsonify({"error": "开始时间无效"}), 400
    try:
        duration = int(data.get("duration_minutes", 120))
        if duration not in {30, 60, 90, 120, 150, 180, 210, 240}:
            raise ValueError
        from meeting_schedule import generate_occurrences
        until = data.get("until")
        until_date = date.fromisoformat(until) if until else None
        starts = generate_occurrences(start, frequency=data.get("frequency"), count=int(data["count"]) if data.get("count") is not None else None,
                                      until=until_date, max_occurrences=meeting_settings().max_occurrences)
        title = meeting_title(data)
        recipients = _meeting_recipients(data)
    except (ValueError, TypeError) as exc:
        return jsonify({"error": str(exc) or "周期参数无效"}), 400
    cred_id = _active_meeting_credential_id()
    _lock_meeting_schedule(cred_id)
    risk_denied = _meeting_risk_guard(current_user.id, len(starts))
    if risk_denied: return risk_denied
    end_delta = timedelta(minutes=duration)
    for occurrence in starts:
        conflict = meeting_conflict(occurrence, occurrence + end_delta, credential_id=cred_id)
        if conflict:
            return _meeting_conflict_response(conflict, "周期中存在冲突，整组未创建")
    series = MeetingSeries(user_id=current_user.id, request_id=request_id,
                           rule_json=json.dumps({"frequency": data.get("frequency"), "duration_minutes": duration,
                                                 "count": data.get("count"), "until": until}, ensure_ascii=False))
    db.session.add(series); db.session.flush()
    bookings = []
    for index, occurrence in enumerate(starts):
        booking = MeetingBooking(user_id=current_user.id, request_id=f"{request_id}:{index}", title=title,
                                 start_time=occurrence, end_time=occurrence + end_delta, status="pending", series_id=series.id, reminder_minutes=2880, credential_id=cred_id)
        db.session.add(booking); db.session.flush(); _attach_recipients(booking, recipients); bookings.append(booking)
    LogManager.add_log(
        current_user._get_current_object(),
        action="meeting_series_create",
        status="success",
        message=f"创建周期会议「{title}」（{len(bookings)} 场）",
        ip_address=client_ip(),
        device=client_device(),
        module="meeting",
        target_object=f"周期会议:{title[:110]}",
        commit=False,
    )
    db.session.commit()
    _notify_worker_lane("meeting")
    _kick_inline_meeting_worker(bookings[0].id if bookings else None)
    return jsonify({"series_id": series.id, "bookings": [_meeting_payload(b) for b in bookings]}), 201


@app.route("/api/meeting/series/<int:series_id>/cancel", methods=["POST"])
@login_required
def cancel_meeting_series(series_id):
    if not app.config["MEETING_SERIES_ENABLED"]:
        return jsonify(error="周期会议功能已关闭，请在会议列表中处理单场预约"), 503
    denied = meeting_access_response()
    if denied: return denied
    _lock_meeting_schedule()
    series = db.session.get(MeetingSeries, series_id)
    if not series or (not current_user.is_system_admin and series.user_id != current_user.id):
        return jsonify({"error": "无权操作该系列"}), 403
    bookings = MeetingBooking.query.filter_by(series_id=series.id).order_by(MeetingBooking.id).with_for_update().all()
    if not bookings or not all(matches_booking(current_user, b) for b in bookings):
        return jsonify(error="所选系列不属于当前会议账号"), 403
    if any(b.status in {"remote_unknown", "reconciling", "update_pending", "updating", "update_failed"} for b in bookings):
        return jsonify({"error": "系列中有远端状态待核实记录，请管理员核实后处理"}), 409
    if any(b.status == "cancel_failed" and b.error_code in {"TIMEOUT", "CLI_ERROR", "CANCEL_REMOTE_UNKNOWN"} for b in series.bookings):
        return jsonify({"error": "系列中有取消结果待核实的会议，请管理员先核实，避免重复远端调用"}), 409
    locally_cancelled = []
    for booking in bookings:
        if booking.status not in {"cancelled", "cancel_pending", "cancelling"}:
            booking.cancel_requested = True
            if booking.status == "creating":
                if booking.invocation_started_at is not None:
                    continue  # Retain the in-flight claim until its fenced completion.
                booking.status = "cancelled"
                booking.claim_token = None
                booking.cancelled_at = datetime.utcnow()
                locally_cancelled.append(booking)
                continue
            if booking.status in {"remote_unknown", "reconciling"} and not booking.provider_meeting_id:
                continue
            booking.status = "cancelled" if booking.status in {"pending", "failed"} else "cancel_pending"
            booking.cancelled_at = datetime.utcnow() if booking.status == "cancelled" else None
            if booking.status == "cancelled": locally_cancelled.append(booking)
    from qq_notifications import supersede as supersede_qq, enqueue as enqueue_qq
    for booking in bookings:
        supersede_qq(booking.id, commit=False)
    for booking in locally_cancelled: enqueue_qq(booking, 'booking_cancelled', commit=False)
    LogManager.add_log(
        current_user._get_current_object(),
        action="meeting_series_cancel",
        status="success",
        message=f"取消周期会议系列 #{series.id}",
        ip_address=client_ip(),
        device=client_device(),
        module="meeting",
        target_object=f"周期会议 #{series.id}",
        commit=False,
    )
    db.session.commit()
    from meeting_notifications import enqueue
    for booking in locally_cancelled: enqueue(booking, "booking_cancelled")
    _notify_worker_lane("meeting")
    if locally_cancelled:
        _notify_worker_lane("notifications")
    _kick_inline_meeting_worker()
    return jsonify({"series_id": series.id, "cancellation_requested": True,
                    "cancelled": all(b.status == "cancelled" for b in bookings)})


@app.route("/api/meeting/bookings/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_meeting_booking(booking_id):
    denied = meeting_access_response()
    if denied:
        return denied
    booking_cred_id = db.session.query(MeetingBooking.credential_id).filter_by(id=booking_id).scalar()
    _lock_meeting_schedule(booking_cred_id)
    booking = MeetingBooking.query.filter_by(id=booking_id).with_for_update().first()
    is_manager = current_user.is_system_admin or can_manage_team(current_user, active_team(current_user))
    if not matches_booking(current_user, booking, allow_team_credentials=is_manager) or (booking.user_id != current_user.id and not is_manager):
        return jsonify({"error": "无权操作该预约"}), 403
    if booking.status in {"remote_unknown", "reconciling", "update_pending", "updating", "update_failed"} and booking.error_code != "CREATE_SAFETY_BLOCKED":
        return jsonify({"error": "远端状态待核实，请管理员确认腾讯会议端状态后处理"}), 409
    if booking.status == "cancel_failed" and booking.error_code in {"TIMEOUT", "CLI_ERROR", "CANCEL_REMOTE_UNKNOWN"}:
        return jsonify({"error": "上次取消结果待核实，请管理员检查腾讯会议端状态，避免重复取消"}), 409
    if booking.status in {"cancelled", "cancel_pending", "cancelling"}:
        return jsonify({"booking": {"id": booking.id, "status": booking.status}})
    booking.cancel_requested = True
    if booking.status == "pending" or (booking.status == "failed" and not booking.invocation_started_at):
        booking.status = "cancelled"
        booking.cancelled_at = datetime.utcnow()
    elif booking.status == "creating":
        # invocation_started_at 是远端调用的 durable boundary。边界前可安全
        # 直接取消；边界后必须保留 claim，等待 Worker 完成后再取消远端会议。
        if booking.invocation_started_at is None:
            booking.status = "cancelled"
            booking.claim_token = None
            booking.cancelled_at = datetime.utcnow()
        # otherwise the Worker observes cancel_requested and finishes safely.
    elif booking.status in {"remote_unknown", "reconciling"} and not booking.provider_meeting_id:
        # A safety gate can reject the create before any remote request is
        # made.  Such a booking has no remote meeting to reconcile and must
        # be cancellable from the website like other local-only failures.
        if booking.error_code == "CREATE_SAFETY_BLOCKED":
            booking.status = "cancelled"
            booking.cancelled_at = datetime.utcnow()
        else:
            booking.error_code = "REMOTE_UNKNOWN"
    else:
        booking.status = "cancel_pending"
    booking.updated_at = datetime.utcnow()
    from qq_notifications import supersede as supersede_qq, enqueue as enqueue_qq
    supersede_qq(booking.id, commit=False)
    if booking.status == 'cancelled': enqueue_qq(booking, 'booking_cancelled', commit=False)
    LogManager.add_log(
        current_user._get_current_object(),
        action="meeting_cancel",
        status="success",
        message=f"取消会议预约 #{booking.id}「{booking.title}」",
        ip_address=client_ip(),
        device=client_device(),
        module="meeting",
        target_object=f"会议:{booking.title[:120]}",
        commit=False,
    )
    db.session.commit()
    _notify_worker_lane("meeting")
    _kick_inline_meeting_worker(booking.id)
    try:
        from meeting_notifications import enqueue
        if booking.status == "cancelled":
            enqueue(booking, "booking_cancelled")
            _notify_worker_lane("notifications")
    except Exception:
        db.session.rollback()
    return jsonify({"booking": {"id": booking.id, "status": booking.status}})


@app.route("/api/meeting/stats")
@login_required
def meeting_stats_api():
    if not current_user.is_system_admin:
        abort(403)
    from meeting_management import statistics
    try:
        key = ("meeting-stats", tuple(sorted((k, tuple(v)) for k, v in request.args.lists())))
        return jsonify(_cached_summary(key, lambda: statistics(request.args)))
    except ValueError as exc:
        return jsonify(error=str(exc)),400


@app.route("/admin/meeting-stats")
@login_required
def meeting_stats_page():
    if not current_user.is_system_admin:
        abort(403)
    from meeting_management import statistics_period
    try:
        _, start, end = statistics_period(request.args)
    except ValueError:
        abort(400)
    filters = {key: request.args[key] for key in ('kind', 'status', 'user_id') if request.args.get(key)}
    if start:
        filters.update({'from': start.isoformat(), 'to': (end - timedelta(days=1)).isoformat()})
    return redirect(url_for("meeting_overview", **filters))


@app.route("/admin/meeting-auth-access", methods=["POST"])
@login_required
def admin_meeting_auth_access():
    from module_management import change_meeting_access
    return change_meeting_access(globals(), authorization=True)


@app.route("/admin/meeting-access/bulk", methods=["POST"])
@login_required
def admin_meeting_access_bulk():
    from module_management import change_meeting_access
    return change_meeting_access(globals(), bulk=True)


@app.route("/admin/meeting-auth-access/bulk", methods=["POST"])
@login_required
def admin_meeting_auth_access_bulk():
    from module_management import change_meeting_access
    return change_meeting_access(globals(), authorization=True, bulk=True)


@app.route("/admin/meeting-access", methods=["POST"])
@login_required
def admin_meeting_access():
    from module_management import change_meeting_access
    return change_meeting_access(globals())


@app.route("/admin/users/template")
@login_required
def user_import_template():
    if not current_user.is_admin:
        abort(403)
    body = "\ufeff姓名,账号,备注,支持访问邮箱\n张三,12345678,示例用户,member@example.com、member@example.com\n"
    return Response(body, mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=user-import-template.csv"})


@app.route("/api/quota/mark-5h-limited", methods=["POST"])
@login_required
def mark_quota_5h_limited():
    data = request_json_object()
    email, error = accessible_email_or_403(data.get("email_id"))
    if error:
        return error
    latest_feedback = AuditLog.query.filter_by(
        email_config_id=email.id, action="quota_5h_limited"
    ).order_by(AuditLog.requested_at.desc()).first()
    now = datetime.utcnow()
    latest_refresh_at = quota_refresh_at(latest_feedback)
    if latest_refresh_at and latest_refresh_at > now:
        remaining_minutes = max(1, int((latest_refresh_at - now).total_seconds() // 60))
        return jsonify({
            "status": "already_marked",
            "message": f"系统已经知道该账号已达到 5 小时限额，感谢你的反馈。预计 {format_beijing_time(latest_refresh_at, '%H:%M')} 刷新，约 {remaining_minutes} 分钟后可再尝试。",
        }), 409
    try:
        refresh_at, refresh_minutes, refresh_mode = requested_quota_refresh_at(data, now=now)
    except ValueError as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400
    log_action(
        "quota_5h_limited",
        "confirmed",
        f"用户确认该账号已触发 5 小时限额；预计刷新时间 {format_beijing_time(refresh_at, '%m-%d %H:%M')} refresh_at={refresh_at.isoformat()} refresh_minutes={refresh_minutes} refresh_mode={refresh_mode}",
        email,
    )
    return jsonify({
        "status": "success",
        "message": f"已记录该账号触发 5 小时限额；系统会按 {format_beijing_time(refresh_at, '%H:%M')} 作为预计刷新时间。",
    })


@app.route("/api/quota/revoke-5h-limited", methods=["POST"])
@login_required
def revoke_quota_5h_limited():
    data = request_json_object()
    email, error = accessible_email_or_403(data.get("email_id"))
    if error:
        return error
    feedback = AuditLog.query.filter_by(
        user_id=current_user.id,
        email_config_id=email.id,
        action="quota_5h_limited",
    ).order_by(AuditLog.requested_at.desc()).first()
    if feedback is None:
        return jsonify({"status": "not_found", "message": "没有找到你可撤销的限额反馈。"}), 404
    latest_feedback = AuditLog.query.filter_by(
        email_config_id=email.id, action="quota_5h_limited"
    ).order_by(AuditLog.requested_at.desc()).first()
    if latest_feedback is None or latest_feedback.id != feedback.id:
        return jsonify({"status": "superseded", "message": "已有其他用户的更新反馈，不能撤销。"}), 409
    db.session.delete(feedback)
    db.session.commit()
    return jsonify({"status": "success", "message": "已撤销你的限额反馈，系统会重新给出建议。"})


@app.route("/api/quota/account-copied", methods=["POST"])
@login_required
@limiter.limit("20 per minute")
def record_account_copied():
    data = request_json_object()
    email, error = accessible_email_or_403(data.get("email_id"))
    if error:
        return error
    log_action("account_copied", "info", "用户复制邮箱账号准备登录", email)
    return jsonify({"status": "success"})


def record_password_notice_dismissal():
    db.session.expire_all()
    user = db.session.get(User, current_user.id)
    if user and user.should_show_password_notice():
        user.password_notice_shown_at = datetime.utcnow()
        db.session.commit()
        log_action("password_notice_dismiss", "info", "用户关闭密码安全提醒")


@app.route("/api/password_notice/dismiss", methods=["POST"])
@login_required
def dismiss_password_notice():
    record_password_notice_dismissal()
    return jsonify({"status": "success"})


@app.after_request
def attach_extraction_device(response):
    return set_device_cookie(response)


def extraction_rate_key():
    if current_user.is_authenticated:
        return f"user:{current_user.id}"
    return f"ip:{get_remote_address()}"


extraction_request_limit = limiter.shared_limit(
    "60 per minute", scope="verification_code_extraction", key_func=extraction_rate_key,
)


def admit_extraction(email):
    email_id = email.id
    if not claim_mailbox(email_id):
        log_action("fetch_blocked", "busy", "邮箱查询占用拦截", email)
        return mailbox_busy_response()
    if not fetch_stream_slots.acquire(blocking=False):
        release_mailbox(email_id)
        log_action("fetch_blocked", "busy", "全局查询容量拦截", email)
        return jsonify(status="busy", message="当前邮箱查询较多，请稍后重试。"), 429
    admitted = False
    try:
        rejection = deny_extraction(current_user, log_action, email_id=email_id)
        admitted = rejection is None
        return rejection
    finally:
        if not admitted:
            release_mailbox(email_id)
            fetch_stream_slots.release()


@app.route("/api/fetch_code", methods=["POST"])
@login_required
@extraction_request_limit
def fetch_code():
    if not user_has_permission(current_user, "mail.code.use"):
        return jsonify({"status": "error", "reason_code": "permission_denied", "message": "你的账号未开通验证码提取权限，请联系团队管理员。"}), 403
    if rejection := deny_extraction(current_user, log_action):
        return rejection
    data = request_json_object()
    email, error = accessible_email_or_403(data.get("email_id"))
    if error:
        return error
    email_id = email.id
    if rejection := admit_extraction(email):
        return rejection
    try:
        result = fetch_latest_verification_code(
            email.email_address,
            email.password_b64,
            pop_host=getattr(email, "pop_host", "pop.qq.com") or "pop.qq.com",
            pop_port=getattr(email, "pop_port", 995) or 995,
        )
        record_fetch_outcome(
            result,
            email,
            current_user._get_current_object(),
            ip_address=client_ip(),
            device=client_device(),
            visible_to_admin=not current_user.is_system_admin,
        )
        result["activity"] = recent_extraction_stats(current_user)
        return jsonify(result)
    finally:
        release_mailbox(email_id)
        fetch_stream_slots.release()


@app.route("/api/fetch_code_stream", methods=["POST"])
@login_required
@extraction_request_limit
def fetch_code_stream():
    if not user_has_permission(current_user, "mail.code.use"):
        return jsonify({"status": "error", "reason_code": "permission_denied", "message": "你的账号未开通验证码提取权限，请联系团队管理员。"}), 403
    if rejection := deny_extraction(current_user, log_action):
        return rejection
    data = request_json_object()
    email, error = accessible_email_or_403(data.get("email_id"))
    if error:
        return error
    email_address = email.email_address
    password_b64 = email.password_b64
    pop_host = getattr(email, "pop_host", "pop.qq.com") or "pop.qq.com"
    pop_port = getattr(email, "pop_port", 995) or 995
    email_id = email.id
    user_id = current_user.id
    request_ip = client_ip()
    request_device = client_device()
    visible_to_admin = not current_user.is_system_admin
    if rejection := admit_extraction(email):
        return rejection

    def event_payload(payload: dict) -> str:
        return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"

    worker_started = threading.Event()

    @stream_with_context
    def generate():
        started = time.monotonic()
        events: queue.Queue[dict] = queue.Queue(maxsize=16)

        def elapsed_ms() -> int:
            return int((time.monotonic() - started) * 1000)

        def status_callback(stage: str, message: str):
            try:
                events.put_nowait({"stage": stage, "message": message, "elapsed_ms": elapsed_ms()})
            except queue.Full:
                pass

        def worker():
            try:
                result = fetch_latest_verification_code(
                    email_address,
                    password_b64,
                    status_callback=status_callback,
                    pop_host=pop_host,
                    pop_port=pop_port,
                )
            except Exception as exc:
                result = {"status": "error", "message": "提取失败，请稍后重试。"}
            try:
                try:
                    with app.app_context():
                        persisted_user = db.session.get(User, user_id)
                        persisted_email = db.session.get(EmailConfig, email_id)
                        if persisted_user and persisted_email:
                            record_fetch_outcome(
                                result,
                                persisted_email,
                                persisted_user,
                                ip_address=request_ip,
                                device=request_device,
                                visible_to_admin=visible_to_admin,
                            )
                            result["activity"] = recent_extraction_stats(persisted_user)
                        else:
                            app.logger.warning(
                                "Fetch outcome could not be recorded because its user or email was deleted"
                            )
                except Exception:
                    app.logger.exception("Failed to persist completed verification-code fetch")
            finally:
                with performance_lock:
                    performance_samples.append({"path": "/api/fetch_code_stream [完整提取]", "ms": elapsed_ms(),
                        "queries": 0, "sql_ms": 0, "at": datetime.now(BEIJING_TZ).strftime("%H:%M:%S")})
                release_mailbox(email_id)
                fetch_stream_slots.release()
            result["stage"] = "done"
            result["elapsed_ms"] = elapsed_ms()
            try:
                events.put_nowait(result)
            except queue.Full:
                try:
                    events.get_nowait()
                except queue.Empty:
                    pass
                events.put_nowait(result)

        try:
            worker_started.set()
            threading.Thread(target=worker, daemon=True, name="verification-code-fetch").start()
        except Exception:
            release_mailbox(email_id)
            fetch_stream_slots.release()
            raise
        yield event_payload({"stage": "start", "message": "已收到请求，准备连接邮箱", "elapsed_ms": 0})

        result = None
        while True:
            try:
                event = events.get(timeout=2)
            except queue.Empty:
                event = {"stage": "heartbeat", "message": "仍在等待 QQ 邮箱响应，请保持页面打开", "elapsed_ms": elapsed_ms()}
            yield event_payload(event)
            if event.get("stage") == "done":
                result = event
                break

        result = result or {"status": "error", "message": "请求中断，请稍后重试。", "stage": "done"}

    response = Response(
        generate(),
        mimetype="text/event-stream; charset=utf-8",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )

    # If the generator is never consumed, no worker exists to release its lease.
    def close_unstarted_stream():
        if not worker_started.is_set():
            release_mailbox(email_id)
            fetch_stream_slots.release()
            worker_started.set()
    response.call_on_close(close_unstarted_stream)
    return response


def analytics_scope():
    if not current_user.is_system_admin:
        abort(403)
    owner_id = request.args.get("admin_id", type=int)
    if owner_id:
        owner = db.session.get(User, owner_id)
        if not owner or not owner.is_admin:
            abort(400)
        owner_ids = {owner_id}
    else:
        owner_ids = set()
    user_query = User.query
    email_query = EmailConfig.query
    if owner_ids:
        user_query = user_query.filter(or_(User.id.in_(owner_ids), User.parent_admin_id.in_(owner_ids)))
        email_query = email_query.filter(EmailConfig.owner_admin_id.in_(owner_ids))
    username = (request.args.get("username") or "").strip()[:80]
    email_address = (request.args.get("email_address") or "").strip()[:255]
    target_user = user_query.filter_by(username=username).first() if username else None
    target_email = email_query.filter_by(email_address=email_address).first() if email_address else None
    if (username and not target_user) or (email_address and not target_email):
        abort(403)
    user_id = target_user.id if target_user else request.args.get("user_id", type=int)
    email_id = target_email.id if target_email else request.args.get("email_id", type=int)
    if user_id and not user_query.filter(User.id == user_id).first():
        abort(403)
    if email_id and not email_query.filter(EmailConfig.id == email_id).first():
        abort(403)
    return owner_id, user_id, email_id, user_query, email_query


@app.route("/api/analytics")
@login_required
def analytics_data():
    owner_id, user_id, email_id, user_query, email_query = analytics_scope()
    mode = request.args.get("mode", "recent")
    if mode not in ("recent", "all", "year", "months"):
        abort(400)
    if mode != "recent":
        from historical_analytics import monthly_analytics
        from reporting import enrich_report
        # Effective scope and role also change when an administrator is demoted.
        return jsonify(_cached_summary(("history", current_user.id, current_user.is_system_admin,
            owner_id, user_id, email_id, tuple(sorted(request.args.items()))),
            lambda: enrich_report(monthly_analytics(current_user, owner_id, user_id, email_id), current_user, owner_id, user_id, email_id)))
    days = request.args.get("days", 7, type=int)
    if days not in (7, 14, 30):
        abort(400)
    def load():
        now = datetime.now(BEIJING_TZ)
        first_date = now.date() - timedelta(days=days - 1)
        start = datetime.combine(first_date, datetime.min.time(), tzinfo=BEIJING_TZ).astimezone(timezone.utc).replace(tzinfo=None)
        end = now.astimezone(timezone.utc).replace(tzinfo=None)
        query = AuditLog.query.filter(AuditLog.requested_at >= start, AuditLog.requested_at <= end)
        if not current_user.is_system_admin:
            query = query.filter(AuditLog.visible_to_admin.is_(True), ~AuditLog.action.in_(["permission_grant", "permission_revoke"]))
        if owner_id:
            query = query.filter(AuditLog.history_scoped.is_(True), AuditLog.history_owner_id == owner_id,
                or_(AuditLog.history_email_id.is_(None), AuditLog.history_email_owner_id == owner_id))
        if user_id:
            query = query.filter(db.func.coalesce(AuditLog.history_user_id, AuditLog.user_id) == user_id)
        if email_id:
            query = query.filter(db.func.coalesce(AuditLog.history_email_id, AuditLog.email_config_id) == email_id)
        # Audit timestamps are UTC; charts group by Beijing calendar days.
        day = (db.func.date(AuditLog.requested_at + db.text("INTERVAL '8 hours'"))
               if db.engine.dialect.name == "postgresql" else db.func.date(AuditLog.requested_at, "+8 hours"))
        rows = query.with_entities(day, AuditLog.action, AuditLog.status, db.func.count(AuditLog.id)).group_by(day, AuditLog.action, AuditLog.status).all()
        keys = ("attempts", "success", "not_found", "failure", "busy", "cooldown", "anomaly", "test_success", "test_failure")
        series = {str(first_date + timedelta(days=i)): {key: 0 for key in keys} for i in range(days)}
        for date_value, action, status, count in rows:
            item = series.get(str(date_value))
            if item is None:
                continue
            if action == "fetch_code":
                item["attempts"] += count
                item["success" if status == "success" else "not_found" if status == "not_found" else "failure"] += count
            elif action == "fetch_blocked" and status in ("busy", "cooldown"):
                item[status] += count
            elif action == "login_anomaly":
                item["anomaly"] += count
            elif action == "test_email":
                item["test_success" if status == "success" else "test_failure"] += count
        totals = {key: sum(item[key] for item in series.values()) for key in keys}
        identity = db.func.coalesce(AuditLog.history_user_id, AuditLog.user_id)
        active = dict(query.filter(identity.isnot(None)).with_entities(day, db.func.count(db.func.distinct(identity))).group_by(day).all())
        for date_value, item in series.items():
            item["active_users"] = active.get(date_value, active.get(date.fromisoformat(date_value), 0))
        totals["active_users"] = query.with_entities(db.func.count(db.func.distinct(identity))).scalar()
        history_mailbox = db.func.coalesce(AuditLog.history_email_id, AuditLog.email_config_id)
        mailbox_rows = query.filter(AuditLog.action == "fetch_code", AuditLog.status == "success").with_entities(
            history_mailbox, db.func.count(AuditLog.id), db.func.count(db.func.distinct(identity))).group_by(history_mailbox).all()
        ids = [row[0] for row in mailbox_rows if row[0] is not None]
        labels = {item.id: item for item in email_query.filter(EmailConfig.id.in_(ids)).all()}
        mailboxes = [{"id": mid, "name": labels[mid].display_name if mid in labels else f"历史邮箱 #{mid}",
                      "address": labels[mid].email_address if mid in labels else "",
                      "success": count, "users": users} for mid, count, users in mailbox_rows if mid is not None]
        payload = {"days": days, "from": str(first_date), "to": str(now.date()), "updated_at": now.isoformat(),
            "totals": totals, "series": [{"date": d, **item} for d, item in series.items()],
            "mailboxes": sorted(mailboxes, key=lambda item: -item["success"]), "has_data": bool(rows)}
        from reporting import enrich_report
        return enrich_report(payload, current_user, owner_id, user_id, email_id)
    return jsonify(_cached_summary(("analytics", current_user.id, current_user.is_system_admin, owner_id, user_id, email_id, days), load))


@app.route("/api/analytics/export")
@login_required
@limiter.limit("10 per minute")
def analytics_export():
    payload = analytics_data().get_json()
    output = io.StringIO()
    writer = csv.writer(output)
    keys = ("attempts", "success", "not_found", "failure", "busy", "cooldown", "anomaly", "test_success", "test_failure")
    writer.writerow(["统计起始", payload["from"], "统计结束", payload["to"], "更新", payload["updated_at"]])
    scope = payload["scope"]
    writer.writerow(["管理员范围", f"管理员 #{scope['owner_id']}" if scope["owner_id"] else "全站",
        "用户编号", scope["user_id"] or "全部", "邮箱编号", scope["email_id"] or "全部"])
    writer.writerow(["成功率仅按已记录尝试计算；缺失不代表零；环比仅比较完整相邻月份"])
    writer.writerow(["日期/月", "提取尝试", "成功", "未找到", "失败", "并发拦截", "冷却拦截", "异常登录", "测试成功", "测试失败", "已记录成功率(%)", "尝试环比(%)", "覆盖说明"])
    for item in payload["series"]:
        writer.writerow([item["date"], *[item.get(key) if item.get(key) is not None else "无数据" for key in keys],
            item["success_rate"] if item["success_rate"] is not None else "暂无数据",
            item["attempts_mom"] if item["attempts_mom"] is not None else item["mom_note"],
            "；".join(flag for flag in ("截至目前" if item.get("current") else "",
                "历史数据不完整" if item.get("complete") is False else "") if flag) or "按已保存记录"])
    writer.writerow([])
    writer.writerow(["未找到/失败原因", "结果分类", "已记录次数"])
    for item in payload["failure_reasons"]:
        writer.writerow([item["label"], "未找到" if item["outcome"] == "not_found" else "失败", item["count"]])
    writer.writerow([])
    writer.writerow(["邮箱表现（尝试次数前 100 个）", "邮箱地址", "尝试", "成功", "未找到", "失败", "已记录成功率(%)"])
    def safe_cell(value):
        return "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
    for item in payload["mailboxes"]:
        writer.writerow([safe_cell(item["name"]), safe_cell(item["address"]), item["attempts"], item["success"], item["not_found"], item["failure"],
            item["success_rate"] if item["success_rate"] is not None else "暂无数据"])
    if payload.get("legacy_unassigned_totals"):
        writer.writerow([])
        writer.writerow(["跨月待归属次数，不计入月度趋势；包含范围边界附近记录"])
        writer.writerow(list(keys))
        writer.writerow([payload["legacy_unassigned_totals"][key] for key in keys])
    return Response("\ufeff" + output.getvalue(), mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="analytics-report.csv"', "Cache-Control": "no-store"})


@app.route("/api/test_emails/scope")
@login_required
def test_emails_scope():
    if not current_user.is_system_admin:
        abort(403)
    owner_id = request.args.get("admin_id", type=int)
    owner = db.session.get(User, owner_id) if owner_id else None
    if not owner or not owner.is_admin:
        abort(400, description="请先选择管理员。")
    query = EmailConfig.query.filter_by(owner_admin_id=owner_id)
    items = query.with_entities(EmailConfig.id, EmailConfig.display_name, EmailConfig.email_address).order_by(EmailConfig.id).all()
    return jsonify(emails=[{"id": item.id, "name": item.display_name, "address": item.email_address} for item in items], count=len(items))


@app.route("/api/test_email", methods=["POST"])
@login_required
def test_email():
    from registration_onboarding import test_pop3_connection

    if not current_user.is_admin or not current_user.is_active:
        return jsonify(status="error", message="仅管理员可执行邮箱连通性测试。"), 403
    raw_id = request_json_object().get("email_id")
    if isinstance(raw_id, bool) or not str(raw_id).isascii() or not str(raw_id).isdigit() or len(str(raw_id)) > 19 or not 0 < int(raw_id) <= 2**63 - 1:
        return jsonify(status="error", message="请选择有效的邮箱。"), 400
    email = next((item for item in current_user.get_accessible_emails() if item.id == int(raw_id)), None)
    if email is None:
        return jsonify(status="error", message="无权测试该邮箱。"), 403
    email_id = email.id
    if not claim_mailbox(email_id):
        return mailbox_busy_response()
    if not email_test_slot.acquire(blocking=False):
        release_mailbox(email_id)
        return jsonify(status="busy", message="已有邮箱连通性测试正在进行，请稍后重试。"), 429
    try:
        address = email.email_address
        configuration = (address, email.encrypted_auth_code, email.pop_host, email.pop_port)
        try:
            secret = email.auth_code
        except Exception:
            secret = ""
        ok, code, message = test_pop3_connection(
            address, secret, pop_host=email.pop_host, pop_port=email.pop_port,
        )
        if ok:
            status = "success"
        elif code in {"AUTH_FAILED", "INVALID_USER"}:
            status = "auth_failed"
        elif code == "TIMEOUT":
            status = "timeout"
        elif code == "CONFIG_ERROR":
            status = "config_error"
        else:
            status = "unreachable"
        tested_at = datetime.utcnow()
        recorded = EmailConfig.query.filter_by(
            id=email_id, email_address=configuration[0], encrypted_auth_code=configuration[1],
            pop_host=configuration[2], pop_port=configuration[3],
        ).update({
            "health_status": "ok" if ok else status,
            "last_error_code": None if ok else code,
            "last_tested_at": tested_at,
        }, synchronize_session=False)
        LogManager.add_log(
            current_user._get_current_object(), action="test_email",
            status="success" if ok else "error", email_config=email if recorded else None,
            message=f"邮箱 {address} 测试结果：{code}。{message}",
            module="mail", target_object=address, commit=False,
        )
        db.session.commit()
        return jsonify(status=status, code=code, message=message,
                       email_address=address, tested_at=tested_at.isoformat() + "Z")
    finally:
        release_mailbox(email_id)
        email_test_slot.release()


@app.route("/api/export_logs")
@login_required
def export_logs():
    if not current_user.is_system_admin:
        return "仅系统管理员可导出完整日志。", 403
    scope = (request.args.get("scope") or "").strip().lower()
    def generate():
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(["时间", "用户", "邮箱", "动作", "状态", "说明", "IP", "设备", "管理员可见"])
        yield "\ufeff" + output.getvalue()
        q = db.session.query(
            AuditLog.requested_at,
            User.username,
            EmailConfig.email_address,
            AuditLog.action,
            AuditLog.status,
            AuditLog.message,
            AuditLog.ip_address,
            AuditLog.device,
            AuditLog.visible_to_admin,
        ).outerjoin(User, User.id == AuditLog.user_id).outerjoin(
            EmailConfig, EmailConfig.id == AuditLog.email_config_id
        )
        if scope == "mail":
            q = LogManager.mail_only_filter(q)
        rows = q.order_by(AuditLog.requested_at.desc()).yield_per(500)
        for requested_at, username, email_address, action, status, message, ip_address, device, visible_to_admin in rows:
            requested_at = to_beijing_time(requested_at)
            output.seek(0)
            output.truncate(0)
            writer.writerow([
                requested_at.strftime("%Y-%m-%d %H:%M:%S") if requested_at else "",
                username or "-",
                email_address or "-",
                action,
                status,
                message or "",
                ip_address or "",
                device or "",
                "是" if visible_to_admin else "否",
            ])
            yield output.getvalue()

    return Response(stream_with_context(generate()), mimetype="text/csv", headers={"Content-Disposition": "attachment; filename=usage_logs.csv"})


@app.route("/admin/backup/export")
@login_required
def export_backup():
    denied = system_admin_required_response()
    if denied:
        return denied
    if not app.config["FULL_BACKUP_EXPORT_ENABLED"]:
        abort(404)
    payload = make_backup_payload(include_auth_code=False)
    filename = backup_filename()
    content = dumps_backup(payload)
    log_action("export_backup", "success", f"导出完整敏感数据备份 {filename}，授权码为密文")
    return Response(content, mimetype="application/json; charset=utf-8", headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/admin/backup/export/compact")
@login_required
def export_compact_backup():
    denied = system_admin_required_response()
    if denied:
        return denied
    try:
        limit = int(os.environ.get("COMPACT_BACKUP_LOG_LIMIT", "500"))
    except ValueError:
        limit = 500
    limit = max(limit, 0)
    payload = make_backup_payload(include_auth_code=False, audit_log_limit=limit, backup_mode="compact")
    filename = compact_backup_filename()
    content = dumps_backup(payload)
    log_action("export_compact_backup", "success", f"导出精简敏感数据备份 {filename}，保留最近 {limit} 条日志，授权码为密文")
    return Response(content, mimetype="application/json; charset=utf-8", headers={"Content-Disposition": f"attachment; filename={filename}"})


@app.route("/admin/backup/restore/preview", methods=["POST"])
@login_required
def restore_backup_preview():
    denied = system_admin_required_response()
    if denied:
        return denied
    try:
        payload = load_backup_file(request.files.get("backup_file"))
        preview = validate_backup_payload(payload)
        return jsonify({"status": "success", "preview": preview})
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 400


@app.route("/admin/backup/restore", methods=["POST"])
@login_required
def restore_backup():
    denied = system_admin_required_response()
    if denied:
        return denied
    if request.form.get("confirm_restore") != "RESTORE":
        flash("请输入 RESTORE 确认全量恢复。", "danger")
        return redirect(url_for("admin"))
    try:
        payload = load_backup_file(request.files.get("backup_file"))
        preview = restore_backup_payload(payload)
        restored_user = User.query.filter_by(username=SYSTEM_ADMIN_USERNAME).first()
        LogManager.add_log(restored_user, status="success", message=f"从备份恢复完成：{preview['counts']}", action="restore_backup", ip_address=client_ip(), device=client_device(), visible_to_admin=False)
        flash("备份已恢复完成。请重新检查用户、邮箱和日志。", "success")
    except Exception as exc:
        db.session.rollback()
        flash(str(exc), "danger")
    return redirect(url_for("admin"))


@app.route("/admin/permissions/bulk", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def bulk_permissions():
    if not require_admin():
        return jsonify({"status": "error", "message": "需要管理员权限。"}), 403

    data = request_json_object()
    if not isinstance(data, dict) or not isinstance(data.get("operation"), str):
        return jsonify({"status": "error", "message": "请求格式无效。"}), 400
    operation = (data.get("operation") or "").strip().lower()
    if operation not in {"grant", "revoke"}:
        return jsonify({"status": "error", "message": "请选择授权或取消授权。"}), 400

    user_ids, invalid_user_values = parse_id_list(data.get("user_ids"))
    email_ids, invalid_email_values = parse_id_list(data.get("email_ids"))
    preview = data.get("preview", False)
    token = data.get("preview_token")
    retry_token = data.get("retry_token")
    if type(preview) is not bool or (token is not None and (not isinstance(token, str) or len(token) > 4096)):
        return jsonify(status="error", message="授权预览请求无效。"), 400
    actor = hashlib.sha256(current_user.get_id().encode()).hexdigest()
    retry_signer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="bulk-mail-permission-retry")
    retry_mask = None
    if retry_token is not None:
        if not isinstance(retry_token, str) or len(retry_token) > 32768 or not (preview or token):
            return jsonify(status="error", message="请先预览失败项。"), 400
        try:
            retry_actor, retry_operation, user_ids, email_ids, mask = retry_signer.loads(retry_token, max_age=1800)
            if retry_actor != actor or retry_operation != operation:
                raise BadSignature("retry scope changed")
            retry_mask = int(mask, 16)
        except (BadSignature, ValueError):
            return jsonify(status="error", message="重试范围已失效，请重新选择。"), 409
        invalid_user_values, invalid_email_values = [], []
    if not user_ids or not email_ids:
        return jsonify({"status": "error", "message": "请至少选择一名用户和一个邮箱。"}), 400

    if len(user_ids) > 1000 or len(email_ids) > 100 or len(user_ids) * len(email_ids) > 5000:
        return jsonify(status="error", message="单次最多 1000 人、100 个邮箱、5000 项权限关系，请分批操作。"), 400
    roles = ["user", "admin"] if current_user.is_system_admin else ["user"]
    query = User.query.filter(User.id.in_(user_ids), User.role.in_(roles), User.username != SYSTEM_ADMIN_USERNAME)
    if not current_user.is_system_admin:
        query = query.filter(User.id.in_(current_user.managed_user_query().with_entities(User.id)))
    allowed_users = {user.id: user for user in query.options(selectinload(User.allowed_emails)).all()}
    email_scope = EmailConfig.query.filter(EmailConfig.id.in_(email_ids))
    if not current_user.is_system_admin:
        email_scope = email_scope.filter(EmailConfig.id.in_([int(eid) for eid in current_user.allowed_email_ids]))
    allowed_emails = {email.id: email for email in email_scope.all()}
    results = []
    failures = [
        {"type": "user", "id": value, "reason": "用户编号格式无效"}
        for value in invalid_user_values
    ] + [
        {"type": "email", "id": value, "reason": "邮箱编号格式无效"}
        for value in invalid_email_values
    ]

    blocked_users = set(user_ids) - allowed_users.keys()
    blocked_emails = set(email_ids) - allowed_emails.keys()
    pair_index = {(uid, eid): row * len(email_ids) + column
        for row, uid in enumerate(user_ids) for column, eid in enumerate(email_ids)}
    def selected_pair(user_id, email_id):
        return retry_mask is None or bool(retry_mask & (1 << pair_index[user_id, email_id]))
    failed_pairs = {(uid, eid): index for (uid, eid), index in pair_index.items()
        if (uid in blocked_users or eid in blocked_emails) and selected_pair(uid, eid)}
    blocked_users &= {uid for uid, _ in failed_pairs}
    blocked_emails &= {eid for _, eid in failed_pairs}
    next_retry = None
    if failed_pairs:
        mask = sum(1 << index for index in failed_pairs.values())
        next_retry = retry_signer.dumps([actor, operation, user_ids, email_ids, format(mask, "x")])
    for user_id in user_ids:
        if user_id in blocked_users:
            failures.append({"type": "user", "id": user_id, "reason": "用户不存在或不在管理范围内"})
    for email_id in email_ids:
        if email_id in blocked_emails:
            failures.append({"type": "email", "id": email_id, "reason": "邮箱不存在或不在管理范围内"})

    valid_users = [allowed_users[user_id] for user_id in user_ids if user_id in allowed_users]
    valid_emails = [allowed_emails[email_id] for email_id in email_ids if email_id in allowed_emails]
    if preview or token:
        plan = []
        for user in valid_users:
            current_ids = {item.id for item in user.allowed_emails}
            plan.extend((user.id, email.id, email.id in current_ids) for email in valid_emails
                if selected_pair(user.id, email.id))
        signature = hashlib.sha256(json.dumps([operation, sorted(user_ids), sorted(email_ids), plan, failures, retry_token],
            sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        signer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="bulk-mail-permission-preview")
        if preview:
            rows = {user.id: {"username": user.username, "changed": [], "unchanged": 0} for user in valid_users}
            for user_id, email_id, before in plan:
                if before != (operation == "grant"):
                    rows[user_id]["changed"].append(allowed_emails[email_id].display_name)
                else:
                    rows[user_id]["unchanged"] += 1
            changed = sum(len(row["changed"]) for row in rows.values())
            return jsonify(status="preview", changed_count=changed, unchanged_count=len(plan)-changed,
                failures=failures, results=[row for row in rows.values() if row["changed"] or row["unchanged"]],
                retry_token=next_retry if not changed else None,
                preview_token=signer.dumps([actor, signature]) if changed else None)
        try:
            if signer.loads(token, max_age=300) != [actor, signature]:
                raise BadSignature("permission plan changed")
        except BadSignature:
            return jsonify(status="error", message="预览已失效或权限发生变化，请重新预览。"), 409
    changed_pairs = 0
    unchanged_pairs = 0
    try:
        for target in valid_users:
            current_ids = {email.id for email in target.allowed_emails}
            changed_names = []
            unchanged_names = []
            for email in valid_emails:
                if not selected_pair(target.id, email.id):
                    continue
                has_permission = email.id in current_ids
                should_change = (operation == "grant" and not has_permission) or (operation == "revoke" and has_permission)
                if should_change:
                    if operation == "grant":
                        target.allowed_emails.append(email)
                        audit_action = "permission_grant"
                        audit_message = "批量授予邮箱访问权限"
                    else:
                        target.allowed_emails.remove(email)
                        audit_action = "permission_revoke"
                        audit_message = "批量取消邮箱访问权限"
                    add_permission_audit(target, email, audit_action, "success", audit_message)
                    changed_names.append(email.display_name)
                    changed_pairs += 1
                else:
                    unchanged_names.append(email.display_name)
                    unchanged_pairs += 1
            if changed_names or unchanged_names:
                results.append({"user_id": target.id, "username": target.username,
                    "changed": changed_names, "unchanged": unchanged_names})

        summary_action = "bulk_permission_grant" if operation == "grant" else "bulk_permission_revoke"
        db.session.add(AuditLog(
            user=current_user,
            action=summary_action,
            status="success" if not failures else "partial",
            message=f"涉及 {len(valid_users)} 名用户、{len(valid_emails)} 个邮箱；变更 {changed_pairs} 项，未变更 {unchanged_pairs} 项，失败 {len(failures)} 项",
            ip_address=client_ip(),
            device=client_device(),
            visible_to_admin=not current_user.is_system_admin,
        ))
        db.session.commit()
    except Exception:
        db.session.rollback()
        log_action(
            "bulk_permission_grant" if operation == "grant" else "bulk_permission_revoke",
            "error",
            "批量权限操作保存失败",
            visible_to_admin=not current_user.is_system_admin,
        )
        return jsonify({"status": "error", "message": "批量权限操作保存失败，请重试。"}), 500

    status = "success" if not failures else "partial"
    return jsonify({
        "status": status,
        "message": f"已变更 {changed_pairs} 项，跳过 {unchanged_pairs} 项，失败 {len(failures)} 项。",
        "changed_count": changed_pairs,
        "unchanged_count": unchanged_pairs,
        "failure_count": len(failures),
        "results": results,
        "failures": failures,
        "retry_token": next_retry,
    })


@app.route("/admin/users/bulk", methods=["POST"])
@login_required
@limiter.limit("30 per minute")
def bulk_users():
    if not current_user.is_admin:
        abort(403)
    data = request_json_object()
    operation = data.get("operation")
    ids, invalid = parse_id_list(data.get("user_ids"))
    preview = data.get("preview")
    note = data.get("note", "")
    if operation not in ("enable", "disable", "note") or type(preview) is not bool or not ids or len(ids) > 1000:
        return jsonify(message="请选择操作和 1 至 1000 名普通用户。"), 400
    if not isinstance(note, str) or len(note) > 255:
        return jsonify(message="说明备注最多 255 字。"), 400
    note = note.strip() if operation == "note" else ""
    query = User.query.filter(User.id.in_(ids), User.role == "user", User.username != SYSTEM_ADMIN_USERNAME)
    if not current_user.is_system_admin:
        query = query.filter(User.id.in_(current_user.managed_user_query().with_entities(User.id)))
    if not preview:
        query = query.with_for_update().populate_existing()
    users = query.order_by(User.id).all()
    allowed = {user.id: user for user in users}
    failures = [{"id": value, "reason": "编号格式无效"} for value in invalid]
    failures += [{"id": uid, "reason": "不是可管理的普通用户"} for uid in ids if uid not in allowed]
    versions = {str(user.id): hashlib.sha256(json.dumps([user.username, user.parent_admin_id,
        user.role, user.is_active_flag, user.note, user.display_name], ensure_ascii=False).encode()).hexdigest() for user in users}
    signed = {"actor": current_user.id, "operation": operation, "ids": ids, "note": note, "versions": versions}
    serializer = URLSafeTimedSerializer(app.config["SECRET_KEY"], salt="bulk-user-preview-v1")
    if not preview:
        try:
            expected = serializer.loads(data.get("preview_token", ""), max_age=300)
        except (BadSignature, SignatureExpired, TypeError):
            db.session.rollback()
            return jsonify(message="预览已失效，请重新预览。"), 409
        if expected != signed:
            db.session.rollback()
            return jsonify(message="选择、权限或用户状态已变化，请重新预览。"), 409
    results = []
    changed = 0
    for user in users:
        field = "note" if operation == "note" else "is_active_flag"
        value = note if operation == "note" else operation == "enable"
        old = getattr(user, field)
        different = old != value
        results.append({"id": user.id, "account": user.username, "name": user.display_name or user.username,
            "before": old, "after": value, "changed": different})
        if different:
            changed += 1
            if not preview:
                setattr(user, field, value)
    if preview:
        return jsonify(status="preview", results=results, failures=failures, changed_count=changed,
            preview_token=serializer.dumps(signed), message="仅预览，尚未修改。预览 5 分钟内有效。")
    try:
        LogManager.add_log(current_user._get_current_object(), action="bulk_users_" + operation, status="success" if not failures else "partial",
            message=f"批量普通用户操作：变更 {changed} 人，跳过 {len(users)-changed} 人，失败 {len(failures)} 人", commit=False)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return jsonify(message="保存失败，请重新预览后重试。"), 500
    return jsonify(status="partial" if failures else "success", results=results, failures=failures, changed_count=changed,
        message=f"已变更 {changed} 人，跳过 {len(users)-changed} 人，失败 {len(failures)} 人。")


@app.route("/admin/emails/<int:email_id>/auth-code", methods=["POST"])
@login_required
@limiter.limit("20 per hour")
def update_email_auth_code(email_id: int):
    if not current_user.is_system_admin:
        abort(403)
    email = db.session.get(EmailConfig, email_id)
    if not email:
        abort(404)

    auth_code = request.form.get("auth_code") or ""
    format_error = validate_auth_code_format(auth_code)
    if format_error:
        log_action("update_email_auth_code", "error", f"更新授权码失败：{format_error}", email)
        flash(format_error, "danger")
        return admin_redirect("emails")

    if request.form.get("verify_connection") == "1":
        verified, verification_message = verify_email_credentials(email.email_address, auth_code)
        if not verified:
            log_action("update_email_auth_code", "error", f"更新授权码失败：{verification_message}", email)
            flash(verification_message + " 原授权码未被修改。", "danger")
            return admin_redirect("emails")

    try:
        email.set_auth_code(auth_code)
        db.session.commit()
        log_action("update_email_auth_code", "success", "邮箱授权码已安全更新", email)
        flash("邮箱授权码已更新，原有用户权限和历史记录均已保留。", "success")
    except Exception:
        db.session.rollback()
        log_action("update_email_auth_code", "error", "邮箱授权码写入失败", email)
        flash("授权码更新失败，请稍后重试。", "danger")
    return admin_redirect("emails")


def parse_history_date(value: str | None, *, end_of_day: bool = False) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None
    return parsed + timedelta(days=1) if end_of_day else parsed


@app.route("/users/<int:user_id>/history")
@login_required
def user_history(user_id: int):
    target = db.session.get(User, user_id)
    if not target or not can_view_user_history(target):
        abort(403)

    start_text = (request.args.get("start_date") or "").strip()
    end_text = (request.args.get("end_date") or "").strip()
    action_filter = (request.args.get("action") or "").strip()
    status_filter = (request.args.get("status") or "").strip()
    email_filter = (request.args.get("email_id") or "").strip()
    start_at = parse_history_date(start_text)
    end_before = parse_history_date(end_text, end_of_day=True)

    base_query = LogManager.visible_query(current_user).filter(AuditLog.user_id == target.id)
    if current_user.is_admin and not current_user.is_system_admin and target.id != current_user.id:
        base_query = base_query.filter(AuditLog.visible_to_admin.is_(True))
        accessible_email_ids = [email.id for email in current_user.get_accessible_emails()]
        base_query = base_query.filter(or_(
            AuditLog.email_config_id.is_(None),
            AuditLog.email_config_id.in_(accessible_email_ids),
        ))
    if start_at:
        base_query = base_query.filter(AuditLog.requested_at >= start_at)
    if end_before:
        base_query = base_query.filter(AuditLog.requested_at < end_before)

    history_query = base_query
    if action_filter:
        history_query = history_query.filter(AuditLog.action == action_filter)
    if status_filter:
        history_query = history_query.filter(AuditLog.status == status_filter)
    if email_filter.isdigit():
        history_query = history_query.filter(AuditLog.email_config_id == int(email_filter))

    try:
        page = max(int(request.args.get("page") or 1), 1)
        per_page = min(max(int(request.args.get("per_page") or 25), 10), 100)
    except ValueError:
        page, per_page = 1, 25
    total_rows = history_query.count()
    total_pages = max((total_rows + per_page - 1) // per_page, 1)
    if page > total_pages:
        page = total_pages
    logs = history_query.order_by(AuditLog.requested_at.desc(), AuditLog.id.desc()).offset((page - 1) * per_page).limit(per_page).all()

    metric_query = base_query.filter(AuditLog.action == "fetch_code")
    if email_filter.isdigit():
        metric_query = metric_query.filter(AuditLog.email_config_id == int(email_filter))
    fetch_total = metric_query.count()
    fetch_success = metric_query.filter(AuditLog.status == "success").count()
    latest_fetch = metric_query.order_by(AuditLog.requested_at.desc()).first()
    latest_success = metric_query.filter(AuditLog.status == "success").order_by(AuditLog.requested_at.desc()).first()
    latest_failure = metric_query.filter(AuditLog.status != "success").order_by(AuditLog.requested_at.desc()).first()
    visited_email_count = metric_query.with_entities(AuditLog.email_config_id).filter(AuditLog.email_config_id.isnot(None)).distinct().count()

    daily_query = AuditDailyStat.query.filter_by(username=target.username)
    if start_at:
        daily_query = daily_query.filter(AuditDailyStat.stat_date >= start_at.date())
    if end_before:
        daily_query = daily_query.filter(AuditDailyStat.stat_date < end_before.date())
    if action_filter:
        daily_query = daily_query.filter(AuditDailyStat.action == action_filter)
    if status_filter:
        daily_query = daily_query.filter(AuditDailyStat.status == status_filter)
    archived_rows = [] if email_filter.isdigit() or not current_user.is_system_admin else daily_query.all()
    archived_total = sum(row.count for row in archived_rows)

    archived_metric_query = AuditDailyStat.query.filter_by(username=target.username, action="fetch_code")
    if start_at:
        archived_metric_query = archived_metric_query.filter(AuditDailyStat.stat_date >= start_at.date())
    if end_before:
        archived_metric_query = archived_metric_query.filter(AuditDailyStat.stat_date < end_before.date())
    archived_metric_rows = [] if email_filter.isdigit() or not current_user.is_system_admin else archived_metric_query.all()
    fetch_total += sum(row.count for row in archived_metric_rows)
    fetch_success += sum(row.count for row in archived_metric_rows if row.status == "success")
    fetch_failure = fetch_total - fetch_success

    raw_trend = history_query.with_entities(
        db.func.date(AuditLog.requested_at).label("day"), db.func.count(AuditLog.id)
    ).group_by(db.func.date(AuditLog.requested_at)).all()
    trend = {}
    for raw_day, count in raw_trend:
        trend[str(raw_day)] = trend.get(str(raw_day), 0) + int(count)
    for row in archived_rows:
        trend[row.stat_date.isoformat()] = trend.get(row.stat_date.isoformat(), 0) + int(row.count)

    if current_user.is_system_admin:
        email_options = EmailConfig.query.order_by(EmailConfig.display_name.asc()).all()
    else:
        email_options = current_user.get_accessible_emails()
    action_options = [row[0] for row in base_query.with_entities(AuditLog.action).distinct().order_by(AuditLog.action).all()]
    status_options = [row[0] for row in base_query.with_entities(AuditLog.status).distinct().order_by(AuditLog.status).all()]

    if request.args.get("format") == "csv":
        if not current_user.is_admin:
            abort(403)
        filename = f"user-history-{target.username}-{date.today().isoformat()}.csv"

        def generate_history_csv():
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["时间", "用户", "邮箱", "操作", "结果", "说明"])
            yield "\ufeff" + output.getvalue()
            rows = history_query.with_entities(
                AuditLog.requested_at,
                EmailConfig.email_address,
                AuditLog.action,
                AuditLog.status,
                AuditLog.message,
            ).outerjoin(
                EmailConfig, EmailConfig.id == AuditLog.email_config_id
            ).order_by(AuditLog.requested_at.desc()).yield_per(500)
            for requested_at, email_address, action, status, message in rows:
                requested_at = to_beijing_time(requested_at)
                output.seek(0)
                output.truncate(0)
                writer.writerow([
                    requested_at.strftime("%Y-%m-%d %H:%M:%S") if requested_at else "",
                    target.username,
                    email_address or "-",
                    action,
                    status,
                    message or "",
                ])
                yield output.getvalue()

        return Response(
            stream_with_context(generate_history_csv()),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    return render_template(
        "user_history.html",
        target_user=target,
        logs=logs,
        total_rows=total_rows,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
        email_options=email_options,
        action_options=action_options,
        status_options=status_options,
        filters={
            "start_date": start_text,
            "end_date": end_text,
            "action": action_filter,
            "status": status_filter,
            "email_id": email_filter,
        },
        stats={
            "fetch_total": fetch_total,
            "fetch_success": fetch_success,
            "fetch_failure": fetch_failure,
            "success_rate": round(fetch_success * 100 / fetch_total, 1) if fetch_total else 0,
            "latest_fetch": latest_fetch.requested_at if latest_fetch else None,
            "latest_success": latest_success.requested_at if latest_success else None,
            "latest_failure": latest_failure.requested_at if latest_failure else None,
            "visited_email_count": visited_email_count,
            "archived_total": archived_total,
        },
        trend=sorted(trend.items()),
        trend_max=max(trend.values(), default=1),
    )


def _audit_logs_filtered_query():
    user_q = (request.args.get("user") or "").strip()[:80]
    module_filter = (request.args.get("module") or "").strip().lower()
    action_filter = (request.args.get("action") or "").strip()[:80]
    status_filter = (request.args.get("status") or "").strip()[:40]
    keyword = (request.args.get("q") or "").strip()[:120]
    start_text = (request.args.get("start_date") or "").strip()
    end_text = (request.args.get("end_date") or "").strip()
    start_at = parse_history_date(start_text)
    end_before = parse_history_date(end_text, end_of_day=True)

    query = AuditLog.query
    if user_q:
        pattern = f"%{user_q}%"
        matched_user_ids = db.session.query(User.id).filter(
            or_(
                User.username.ilike(pattern),
                User.display_name.ilike(pattern),
                User.note.ilike(pattern),
                User.admin_note.ilike(pattern),
            )
        )
        query = query.filter(AuditLog.user_id.in_(matched_user_ids))
    if module_filter and module_filter in MODULE_LABELS:
        matching_actions = [k for k in set(ACTION_LABELS_FOR_FILTER) if infer_audit_module(k) == module_filter]
        if matching_actions:
            query = query.filter(
                or_(
                    AuditLog.module == module_filter,
                    and_(AuditLog.module.is_(None), AuditLog.action.in_(matching_actions)),
                )
            )
        else:
            query = query.filter(AuditLog.module == module_filter)
    if action_filter:
        query = query.filter(AuditLog.action == action_filter)
    if status_filter:
        query = query.filter(AuditLog.status == status_filter)
    if keyword:
        pattern = f"%{keyword}%"
        query = query.filter(
            or_(
                AuditLog.message.ilike(pattern),
                AuditLog.target_object.ilike(pattern),
                AuditLog.action.ilike(pattern),
            )
        )
    if start_at:
        query = query.filter(AuditLog.requested_at >= start_at)
    if end_before:
        query = query.filter(AuditLog.requested_at < end_before)
    return query, {
        "user": user_q,
        "module": module_filter,
        "action": action_filter,
        "status": status_filter,
        "q": keyword,
        "start_date": start_text,
        "end_date": end_text,
    }


from audit_catalog import ACTION_LABELS as ACTION_LABELS_FOR_FILTER


@app.get("/admin/audit-logs")
@login_required
def admin_audit_logs():
    if not current_user.is_system_admin:
        abort(403)
    query, filters = _audit_logs_filtered_query()
    page = max(1, min(request.args.get("page", 1, type=int) or 1, 10000))
    per_page = min(100, max(10, request.args.get("per_page", 30, type=int) or 30))
    pagination = (
        query.options(joinedload(AuditLog.user), joinedload(AuditLog.email_config))
        .order_by(AuditLog.requested_at.desc(), AuditLog.id.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    action_options = [
        row[0]
        for row in db.session.query(AuditLog.action).distinct().order_by(AuditLog.action.asc()).all()
        if row[0]
    ]
    status_options = [
        row[0]
        for row in db.session.query(AuditLog.status).distinct().order_by(AuditLog.status.asc()).all()
        if row[0]
    ]
    return render_template(
        "admin_audit_logs.html",
        logs=pagination.items,
        pagination=pagination,
        filters=filters,
        per_page=per_page,
        module_labels=MODULE_LABELS,
        action_options=action_options,
        status_options=status_options,
        retention_days=os.environ.get("AUDIT_LOG_RETENTION_DAYS", "30"),
        max_rows=os.environ.get("AUDIT_LOG_MAX_ROWS", "100000"),
    )


@app.get("/api/admin/audit-logs")
@login_required
def api_admin_audit_logs():
    if not current_user.is_system_admin:
        return jsonify(ok=False, error="仅系统管理员可查询全平台操作审计日志。"), 403
    query, filters = _audit_logs_filtered_query()
    page = max(1, min(request.args.get("page", 1, type=int) or 1, 10000))
    per_page = min(100, max(10, request.args.get("per_page", 30, type=int) or 30))
    pagination = (
        query.options(joinedload(AuditLog.user), joinedload(AuditLog.email_config))
        .order_by(AuditLog.requested_at.desc(), AuditLog.id.desc())
        .paginate(page=page, per_page=per_page, error_out=False)
    )
    items = []
    for row in pagination.items:
        resolved_module = row.module or infer_audit_module(row.action)
        items.append({
            "id": row.id,
            "requested_at": row.requested_at.isoformat() + "Z" if row.requested_at else None,
            "user_id": row.user_id,
            "username": row.user.username if row.user else None,
            "user_display_name": row.user.display_name if row.user else None,
            "user_role": format_role_label(row.user),
            "module": resolved_module,
            "module_label": audit_module_label(resolved_module, row.action),
            "action": row.action,
            "action_label": audit_action_label(row.action),
            "target_object": row.target_object or (row.email_config.display_name if row.email_config else "-"),
            "status": row.status,
            "message": row.message or "",
            "ip_address": row.ip_address or "",
        })
    return jsonify(
        ok=True,
        items=items,
        page=pagination.page,
        pages=pagination.pages,
        per_page=per_page,
        total=pagination.total,
        filters=filters,
    )


@app.post("/admin/extraction-access")
@login_required
def admin_extraction_access():
    if not current_user.is_admin:
        abort(403)
    user_id = form_id("user_id")
    mode = request.form.get("mode")
    if mode not in {"apply_preset", "suspend_two_weeks", "enable", "choose_one", "remove_choice_limit",
                    "review_rate_limit", "enable_rate_limit", "disable_rate_limit"}:
        abort(400)
    target_query = select(User).where(User.id == user_id)
    if mode != "review_rate_limit":
        target_query = target_query.with_for_update()
    target = db.session.execute(target_query).scalar_one_or_none()
    if target is None or target.is_admin or not can_manage_user(target):
        abort(403)
    if mode == "apply_preset":
        preset = request.form.get("preset")
        if preset not in {"normal", "single_email"}:
            abort(400)
        target.extraction_disabled_until = None
        target.extraction_rate_limit_enabled = False
        target.chatgpt_single_email = preset == "single_email"
        if not target.chatgpt_single_email:
            target.chatgpt_login_email_id = None
            target.chatgpt_login_email_until = None
        message = "已设为仅限 1 个常用邮箱" if preset == "single_email" else "已设为正常使用"
    elif mode == "review_rate_limit":
        if target.extraction_rate_limit_enabled:
            abort(409, description="该用户的提取限额已开启。")
        token = secrets.token_urlsafe(24)
        session["extraction_rate_confirmation"] = {
            "actor_id": current_user.id, "user_id": target.id, "token": token, "issued_at": time.time(),
        }
        return render_template("extraction_rate_confirmation.html", target=target,
                               token=token, extraction_policy=EXTRACTION_POLICY)
    elif mode == "enable_rate_limit":
        preview = session.get("extraction_rate_confirmation", {})
        token = request.form.get("review_token", "")
        if (preview.get("actor_id") != current_user.id or preview.get("user_id") != target.id
                or not token or not token.isascii() or not hmac.compare_digest(preview.get("token", ""), token)
                or not 0 <= time.time() - preview.get("issued_at", 0) <= 600
                or request.form.get("confirm") != "yes"):
            abort(400, description="请在用户列表重新打开限额确认页，核对后勾选并确认开启。")
        session.pop("extraction_rate_confirmation", None)
        if target.extraction_rate_limit_enabled:
            abort(409, description="该用户的提取限额已开启。")
        target.extraction_rate_limit_enabled = True
        message = "已开启账号和浏览器提取限额"
    elif mode == "disable_rate_limit":
        target.extraction_rate_limit_enabled = False
        message = "已关闭额外提取限额"
    elif mode in {"choose_one", "remove_choice_limit"}:
        target.chatgpt_single_email = mode == "choose_one"
        if target.chatgpt_single_email:
            target.extraction_disabled_until = None
        else:
            target.chatgpt_login_email_id = None
            target.chatgpt_login_email_until = None
        message = "已设为用户自选 1 个 ChatGPT 登录邮箱" if target.chatgpt_single_email else "已取消单邮箱限制"
    else:
        target.extraction_disabled_until = restriction_expiry() if mode == "suspend_two_weeks" else None
        message = "已暂停验证码提取 2 周" if mode == "suspend_two_weeks" else "已恢复验证码提取"
    LogManager.add_log(
        current_user._get_current_object(), action="extraction_access_update", status="success",
        message=f"{target.username}：{message}", ip_address=client_ip(),
        device=client_device(), visible_to_admin=not current_user.is_system_admin, commit=False,
    )
    target_id = target.id
    db.session.commit()
    flash(message, "success")
    return redirect(url_for("module_member_detail", user_id=target_id))


def _cached_meeting_auth_status():
    settings = db.session.get(MeetingSettings, 1)
    if not settings:
        return {"status": "idle", "auth_ok": None, "checked_at": None, "account": None}
    checked_at = getattr(settings, "auth_checked_at", None) or settings.worker_seen_at
    status = "authenticated" if settings.auth_ok is True else ("idle" if settings.auth_ok is False else "unknown")
    return {
        "status": status,
        "auth_ok": settings.auth_ok,
        "checked_at": checked_at.isoformat() + "Z" if checked_at else None,
        "worker_error": settings.worker_error,
        "account": None,
    }


@app.route("/admin", methods=["GET", "POST"])
@app.get("/admin/sections/<path:panel>", endpoint="admin_panel")
@login_required
def admin(panel=None):
    delegated_overview = bool(
        request.method == "GET"
        and panel in {"mail/activity", "mail/follow-up"}
        and not current_user.is_independent_user
        and user_has_permission(current_user, "team.overview.view")
    )
    if (panel == "mail/analytics" or request.args.get("tab") == "analytics") and not current_user.is_system_admin:
        abort(403)
    if not current_user.is_admin and not delegated_overview:
        if not require_admin():
            abort(403)

    if request.method == "GET" and request.args.get("tab") == "codex-invite":
        if app.config.get("CODEX_INVITE_ENABLED") and current_user.username == SYSTEM_ADMIN_USERNAME:
            return redirect(url_for("codex_invite.workbench"))
        abort(404)

    if request.method == "POST":
        action = request.form.get("action") or ""
        if not current_user.is_admin:
            abort(403)
        if action == "import_users":
            parent_id = request.form.get("parent_admin_id", type=int)
            if not current_user.is_system_admin and parent_id is not None and parent_id not in managed_admin_ids(current_user):
                abort(403)
            if current_user.is_system_admin:
                parent = db.session.get(User, parent_id) if parent_id else current_user
            else:
                owner_id = parent_id or current_user.primary_owner_id or current_user.id
                parent = db.session.get(User, owner_id)
            if not parent or not parent.is_admin:
                abort(400, description="请选择有效的所属管理员。")
            try:
                result = import_user_rows(read_user_rows(request.files.get("user_file")), current_user, parent)
                db.session.commit()
            except ValueError as exc:
                db.session.rollback()
                return render_template("user_import_result.html", error=str(exc)), 400
            log_action("import_users", "success", f"批量导入用户：新增 {result['created']}，跳过 {result['skipped']}，失败 {result['failed']}")
            return render_template("user_import_result.html", result=result)
        if action == "assign_email_owner":
            if not current_user.is_system_admin:
                abort(403)
            email = db.session.get(EmailConfig, form_id("email_id"))
            owner = db.session.get(User, form_id("owner_admin_id"))
            if not email or not owner or not owner.is_admin or not owner.is_active:
                abort(400, description="请选择有效的邮箱和管理员。")
            previous_owner = email.owner_admin.username if email.owner_admin else "未分配"
            email.owner_admin = owner
            if email not in owner.allowed_emails:
                owner.allowed_emails.append(email)
            db.session.commit()
            log_action("assign_email_owner", "success", f"将邮箱 {email.email_address} 从 {previous_owner} 划分给 {owner.username}", email, visible_to_admin=False)
            flash(f"邮箱已划分给管理员 {owner.username}。", "success")
            return admin_redirect("emails")
        for field, maximum in (("username", 80), ("display_name", 120), ("note", 255)):
            if len(request.form.get(field) or "") > maximum:
                abort(400, description="输入内容超过长度限制。")
        if action in {"add_admin", "delete_admin", "set_alert_email", "set_admin_active", "set_admin_password", "add_email", "delete_email", "assign_email_owner"} and not current_user.is_system_admin:
            abort(403)
        if action in {"add_user", "edit_user_profile", "edit_permissions"}:
            if any(request.form.get(field) for field in ("role", "is_system_admin", "is_admin")):
                abort(403, description="不能修改用户角色。")
        if action in {"edit_user_profile", "edit_permissions", "delete_user"}:
            target = db.session.get(User, form_id("user_id"))
            if not target or not (can_manage_permissions(target) if action == "edit_permissions" else can_manage_user(target)):
                abort(403)
            if request.form.get("parent_admin_id") and request.form.get("parent_admin_id", type=int) != target.parent_admin_id:
                abort(403, description="此操作不能修改用户归属。")
        if action == "set_alert_email":
            target = db.session.get(User, form_id("admin_id"))
            if not target or not target.is_admin:
                abort(400, description="请选择有效的管理员。")
            try:
                target.alert_email = validate_alert_email(request.form.get("alert_email") or "") or None
            except ValueError as exc:
                abort(400, description=str(exc))
            db.session.commit()
            log_action("set_alert_email", "success", f"更新管理员 {target.username} 的告警邮箱", visible_to_admin=False)
            flash("告警邮箱已保存。", "success")
            return admin_redirect("alerts")
        if action == "set_admin_active":
            target = db.session.get(User, form_id("admin_id"))
            if not target or not target.is_admin or target.is_system_admin:
                abort(403)
            if request.form.get("active") not in {"0", "1"}:
                abort(400)
            enabling = request.form["active"] == "1"
            if not enabling and app.config["TEAM_HANDOFF_ENABLED"]:
                if Team.active_for_admin(target.id).first():
                    abort(409, description="请先完成团队交接或撤销备用管理员权限，再停用账号。")
                if target.is_active_flag:
                    target.session_revision = (target.session_revision or 0) + 1
            target.is_active_flag = enabling
            db.session.commit()
            log_action("set_admin_active", "success", f"更新管理员 {target.username} 的账号状态", visible_to_admin=False)
            return admin_redirect()
        if action == "set_admin_password":
            target = db.session.get(User, form_id("admin_id"))
            if not target or not target.is_admin or target.is_system_admin or not target.needs_password_setup:
                abort(403, description="仅能为尚未设置密码的普通管理员设置初始密码。")
            password = request.form.get("password") or ""
            if not password or password != request.form.get("confirm_password"):
                abort(400, description="密码不能为空，且两次输入必须一致。")
            target.set_password(password)
            db.session.commit()
            log_action("set_admin_password", "success", f"设置管理员 {target.username} 的初始密码", visible_to_admin=False)
            flash("管理员初始密码已设置。", "success")
            return admin_redirect()
        codex_actions = {"generate_codex_cards", "import_codex_cards", "import_codex_outlook_accounts"}
        if action in codex_actions:
            abort(404)

        if action == "add_user":
            from module_management import add_member
            try:
                add_member(globals())
            except ValueError as exc:
                flash(str(exc), "danger")
            else:
                if app.config['ALLOW_PASSWORDLESS_USER_LOGIN']:
                    flash("普通用户已新增，可直接用账号登录；登录后可在个人中心设置密码。", "success")
                else:
                    flash("普通用户已新增。请在用户管理中生成激活链接，交给本人设置密码。", "success")

        elif action == "add_admin" and current_user.is_system_admin:
            username = (request.form.get("username") or "").strip()
            password = request.form.get("password") or ""
            confirm = request.form.get("confirm_password") or ""
            if not username:
                flash("管理员账号不能为空。", "danger")
            elif not password:
                flash("管理员必须设置初始密码。", "danger")
            elif (password or confirm) and password != confirm:
                flash("两次输入的密码不一致。", "danger")
            elif db_proxy.get_user_by_username(username):
                flash("管理员账号已存在。", "danger")
            else:
                admin_user = User(username=username, role="admin", bound_email=None, display_name=(request.form.get("display_name") or "").strip() or None, note=(request.form.get("note") or "").strip() or None)
                if password:
                    admin_user.set_password(password)
                db.session.add(admin_user)
                if app.config["TEAM_HANDOFF_ENABLED"]:
                    db.session.flush()
                    Team.create_for_owner(admin_user)
                db.session.commit()
                log_action("add_admin", "success", f"新增管理员 {username}")
                flash("管理员已新增，请使用初始密码登录。", "success")

        elif action == "delete_admin" and current_user.is_system_admin:
            admin_user = db.session.get(User, form_id("admin_id"))
            if not admin_user or not admin_user.is_admin or admin_user.is_system_admin or admin_user.id == current_user.id:
                flash("只能删除普通管理员，系统管理员不可删除。", "danger")
            else:
                if app.config["TEAM_HANDOFF_ENABLED"] and Team.active_for_admin(admin_user.id).first():
                    abort(409, description="请先完成团队交接或撤销备用管理员权限，再删除账号。")
                username = admin_user.username
                try:
                    summary = delete_admin_tree(admin_user)
                    LogManager.add_log(
                        current_user._get_current_object(), action="delete_admin", status="success",
                        message=f"删除管理员 {username}，同时删除普通用户 {summary['user_count']} 个、邮箱 {summary['email_count']} 个",
                        visible_to_admin=False, commit=False,
                    )
                    db.session.commit()
                    flash(f"管理员 {username} 及其绑定的邮箱、普通用户已删除。", "success")
                except ValueError as exc:
                    db.session.rollback()
                    flash(str(exc), "danger")
                except SQLAlchemyError:
                    db.session.rollback()
                    app.logger.exception("Failed to delete admin tree")
                    flash("删除未完成，数据已回滚。请稍后重试；仍失败请联系系统管理员检查日志。", "danger")

        elif action == "edit_user_profile":
            user = db.session.get(User, form_id("user_id"))
            if not user or not can_manage_user(user):
                flash("无权编辑该用户备注。", "danger")
            else:
                save_user_profile(user)

        elif action == "edit_admin_note":
            if not current_user.is_system_admin:
                abort(403)
            user = db.session.get(User, form_id("user_id"))
            if not user:
                flash("目标用户不存在。", "danger")
            else:
                raw_note = (request.form.get("admin_note") or "").strip()
                if len(raw_note) > 500:
                    flash("内部备注不能超过 500 个字符。", "danger")
                else:
                    user.admin_note = raw_note or None
                    LogManager.add_log(
                        current_user._get_current_object(),
                        action="update_admin_note",
                        status="success",
                        message=f"更新账号 {user.username} 的系统管理员内部备注",
                        module="admin",
                        target_object=user.username,
                        visible_to_admin=False,
                        commit=False,
                    )
                    db.session.commit()
                    flash("系统管理员内部备注已保存。", "success")

        elif action == "edit_permissions":
            user = db.session.get(User, form_id("user_id"))
            if not user or not can_manage_permissions(user):
                flash("无权设置该用户。", "danger")
            else:
                selected_emails = selected_form_emails()
                owned_emails = EmailConfig.query.filter_by(owner_admin_id=user.id).all() if user.is_admin else []
                if not current_user.is_system_admin:
                    editable_ids = {email.id for email in current_user.get_accessible_emails()}
                    selected_emails += [email for email in user.allowed_emails if email.id not in editable_ids]
                previous = {email.id: email for email in user.allowed_emails}
                selected = {email.id: email for email in selected_emails}
                for email_id in sorted(selected.keys() - previous.keys()):
                    add_permission_audit(user, selected[email_id], "permission_grant", "success", "单用户授予邮箱访问权限")
                for email_id in sorted(previous.keys() - selected.keys()):
                    add_permission_audit(user, previous[email_id], "permission_revoke", "success", "单用户取消邮箱访问权限")
                user.allowed_emails = list({email.id: email for email in [*selected_emails, *owned_emails]}.values())
                db.session.commit()
                log_action("edit_permissions", "success", f"更新用户 {user.username} 的邮箱权限")
                flash("用户权限已更新。", "success")

        elif action == "delete_user":
            from models import TeamMembership
            user = db.session.get(User, form_id("user_id"))
            if user and not current_user.is_system_admin and TeamMembership.query.filter_by(user_id=user.id).first():
                abort(403, description="请移除团队成员。多团队账号只能由系统管理员永久删除。")
            if not user or not can_manage_user(user):
                flash("无权删除该用户。", "danger")
            else:
                username = user.username
                try:
                    clear_user_related_records(user)
                    clear_user_failure_state(user.id)
                    AuditLog.query.filter_by(user_id=user.id).update({AuditLog.user_id: None})
                    user.allowed_emails = []
                    db.session.delete(user)
                    LogManager.add_log(current_user._get_current_object(), action="delete_user",
                        status="success", message=f"删除用户 {username}", commit=False)
                    db.session.commit()
                    flash("用户及其已结束的会议记录已删除。", "success")
                except ValueError as exc:
                    db.session.rollback()
                    flash(str(exc), "danger")
                except SQLAlchemyError:
                    db.session.rollback()
                    app.logger.exception("Failed to delete user")
                    flash("删除未完成，数据已回滚。请稍后重试；仍失败请联系系统管理员检查日志。", "danger")

        elif action == "add_email":
            from registration_onboarding import normalize_email_input

            display_name = (request.form.get("display_name") or "").strip()
            email_address, email_err = normalize_email_input(request.form.get("email_address") or "")
            auth_code = request.form.get("auth_code") or ""
            if not display_name or not auth_code:
                flash("邮箱备注和授权码不能为空。", "danger")
            elif email_err:
                flash(email_err, "danger")
            elif EmailConfig.query.filter_by(email_address=email_address).first():
                flash("该邮箱已存在。", "danger")
            else:
                owner = db.session.get(User, current_user.primary_owner_id or current_user.id) or current_user
                if current_user.is_system_admin and request.form.get("owner_admin_id"):
                    owner = db.session.get(User, form_id("owner_admin_id"))
                    if not owner or not owner.is_admin or not owner.is_active:
                        abort(400, description="请选择有效的邮箱归属管理员。")
                elif request.form.get("owner_admin_id"):
                    req_owner = request.form.get("owner_admin_id", type=int)
                    if req_owner not in managed_admin_ids(current_user):
                        abort(403)
                    owner = db.session.get(User, req_owner) or owner
                email = EmailConfig(display_name=display_name, email_address=email_address, owner_admin=owner)
                email.set_auth_code(auth_code)
                db.session.add(email)
                db.session.commit()
                if owner.is_admin and email not in owner.allowed_emails:
                    owner.allowed_emails.append(email)
                    db.session.commit()
                log_action("add_email", "success", f"新增邮箱 {email_address}", email)
                flash("邮箱已新增。", "success")

        elif action == "delete_email":
            email = db.session.get(EmailConfig, form_id("email_id"))
            if not email or (not current_user.is_system_admin and email.owner_admin_id not in managed_admin_ids(current_user)):
                abort(403)
            else:
                addr = email.email_address
                FetchFailureAlertState.query.filter_by(email_config_id=email.id).delete()
                AuditLog.query.filter_by(email_config_id=email.id).update({AuditLog.email_config_id: None})
                email.allowed_users = []
                db.session.delete(email)
                db.session.commit()
                log_action("delete_email", "success", f"删除邮箱 {addr}")
                flash("邮箱已删除。", "success")

        else:
            abort(400, description="不支持的管理员操作。")
        return admin_redirect("emails" if action in {"add_email", "delete_email"} else None)

    section = ADMIN_SECTIONS.get(panel)
    if panel and (not section or not app.config["MODULE_MANAGEMENT_ENABLED"]):
        abort(404)
    active_tab = section[0] if section else (request.args.get("tab") or "users")
    if active_tab not in ADMIN_TAB_PANELS:
        abort(400, description="无效的管理标签。")
    if active_tab in {"emails", "backup", "performance"} and not current_user.is_system_admin:
        abort(403)
    if not panel and app.config["MODULE_MANAGEMENT_ENABLED"]:
        query = {key: request.args[key] for key in ("q", "admin_id", "page", "per_page") if request.args.get(key)}
        if active_tab == "users":
            account = (query.get("q") or "").strip()[:120]
            user = User.query.filter_by(username=account).first() if account else None
            team = request.args.get("admin_id", type=int)
            if user and can_manage_permissions(user) and (team is None or team in (user.id, user.parent_admin_id)):
                return redirect(url_for("module_member_detail", user_id=user.id))
            if "per_page" in query:
                return redirect(url_for("admin_panel", panel="members/accounts", **query))
            filters = {key: query[key] for key in ("q", "page") if key in query}
            if "admin_id" in query:
                filters["team"] = query["admin_id"]
            if current_user.is_system_admin and account:
                filters["role"] = "all"
            return redirect(url_for("module_members", **filters))
        return redirect(url_for("admin_panel", panel=ADMIN_TAB_PANELS[active_tab], **query))

    focused_user = None
    if panel == "members/accounts" and "member_id" in request.args:
        member_id = request.args.get("member_id", type=int)
        focused_user = db.session.get(User, member_id) if member_id and 0 < member_id <= 2**63 - 1 else None
        if not focused_user or not can_manage_permissions(focused_user):
            abort(404)
    page = max(1, request.args.get("page", 1, type=int) or 1)
    per_page = min(100, max(10, request.args.get("per_page", 100, type=int) or 100))
    search = (request.args.get("q") or "").strip()[:120]
    selected_admin_id = request.args.get("admin_id", type=int)
    active_teams = Team.query.filter_by(status="active").all() if current_user.is_system_admin else []
    backup_admin_ids = {t.backup_admin_id for t in active_teams if t.backup_admin_id}
    primary_admin_ids = {t.primary_admin_id for t in active_teams if t.primary_admin_id}
    all_admins = (User.query.filter(or_(User.role.in_(["admin", "system_admin"]), User.username == SYSTEM_ADMIN_USERNAME))
              .order_by(User.username).all()) if current_user.is_system_admin else [current_user]
    admins = [a for a in all_admins if not (a.id in backup_admin_ids and a.id not in primary_admin_ids)]
    managed_owners = managed_admin_ids(current_user) if (current_user.is_admin and not current_user.is_system_admin) else set()
    if not current_user.is_admin:
        team_obj = current_user.effective_team
        owner = team_obj.primary_admin if (team_obj and team_obj.primary_admin) else current_user.parent_admin
        managed_owners = set(team_obj.admin_ids()) if team_obj else ({owner.id} if owner else set())
    else:
        owner = db.session.get(User, current_user.primary_owner_id or current_user.id) if not current_user.is_system_admin else None
    if current_user.is_system_admin:
        owner = db.session.get(User, selected_admin_id) if selected_admin_id else None
        if selected_admin_id and (not owner or not owner.is_admin):
            abort(400, description="请选择有效的管理员。")
    users, emails, logs, hierarchy = [], [], [], []
    followup_rows = []
    stats = Counter()
    login_anomaly_user_ids = set()
    admin_overview = None
    data_protection = None
    maintenance_runs = []
    activity_summary = None
    quota_overview = None
    usage_counts = {}
    pagination = None
    email_query = EmailConfig.query.filter_by(owner_admin_id=owner.id) if owner else (
        EmailConfig.query.filter(db.false())
    )
    if owner and not current_user.is_system_admin:
        email_query = EmailConfig.query.filter(or_(EmailConfig.owner_admin_id.in_(managed_owners),
                                                   EmailConfig.allowed_users.any(User.id == current_user.id)))
    owner_team = (Team.for_owner(owner) or (owner.team if owner.team_id else None)) if owner else None
    if active_tab == "users":
        # Complete scoped email choices are needed to safely edit permissions.
        emails = email_query.order_by(EmailConfig.id).all()
        if owner:
            clauses = [User.id == owner.id, User.parent_admin_id == owner.id]
            if owner_team is not None:
                clauses.append(User.team_id == owner_team.id)
                if owner_team.backup_admin_id:
                    clauses.append(User.id == owner_team.backup_admin_id)
            user_query = User.query.filter(or_(*clauses))
        else:
            user_query = User.query if search and current_user.is_system_admin else User.query.filter(db.false())
        if focused_user:
            user_query = User.query.filter_by(id=focused_user.id)
            if current_user.is_system_admin:
                emails = EmailConfig.query.order_by(EmailConfig.id).all()
        elif search:
            pattern = "%" + search + "%"
            search_clauses = [User.username.ilike(pattern), User.display_name.ilike(pattern), User.note.ilike(pattern)]
            if current_user.is_system_admin:
                search_clauses.append(User.admin_note.ilike(pattern))
            user_query = user_query.filter(or_(*search_clauses))
        pagination = user_query.options(selectinload(User.allowed_emails), joinedload(User.parent_admin), joinedload(User.team)).order_by(User.username, User.id).paginate(page=page, per_page=per_page, error_out=False)
        users = pagination.items
        visible_ids = [user.id for user in users]
        login_anomaly_user_ids = {row[0] for row in LogManager.visible_query(current_user).with_entities(AuditLog.user_id)
            .filter(AuditLog.action == "login_anomaly", AuditLog.user_id.in_(visible_ids)).distinct().all()} if visible_ids else set()
    elif active_tab == "emails":
        if search:
            pattern = "%" + search + "%"
            email_query = email_query.filter(or_(EmailConfig.display_name.ilike(pattern), EmailConfig.email_address.ilike(pattern)))
        pagination = email_query.options(joinedload(EmailConfig.owner_admin)).order_by(EmailConfig.id).paginate(page=page, per_page=per_page, error_out=False)
        emails = pagination.items
    elif active_tab == "followup":
        from followup import pending_users_query
        from types import SimpleNamespace
        query = pending_users_query(current_user, owner.id if owner else None, search)
        total = query.order_by(None).count()
        pages = (total + per_page - 1) // per_page
        pagination = SimpleNamespace(total=total, page=page, pages=pages,
            has_prev=page > 1, has_next=page < pages, prev_num=page-1, next_num=page+1)
        followup_rows = query.limit(per_page).offset((page-1)*per_page).all()
    elif active_tab == "hierarchy":
        # Fetch team admins and members cleanly without empty standalone backup admin cards.
        hierarchy_admins = admins if current_user.is_system_admin else ([owner] if owner else [])
        admin_ids = [item.id for item in hierarchy_admins if item]
        children_by_admin = {admin_id: [] for admin_id in admin_ids}
        team_ids_for_owners = [
            tid for (tid,) in Team.query.with_entities(Team.id).filter(
                Team.status == "active", Team.primary_admin_id.in_(admin_ids)
            ).all()
        ] if admin_ids else []
        team_backup_ids = {
            bid for (bid,) in Team.query.with_entities(Team.backup_admin_id).filter(
                Team.status == "active", Team.primary_admin_id.in_(admin_ids),
                Team.backup_admin_id.isnot(None),
            ).all()
        } if admin_ids else set()
        clauses = [User.parent_admin_id.in_(admin_ids)]
        if team_ids_for_owners:
            clauses.append(User.team_id.in_(team_ids_for_owners))
        if team_backup_ids:
            clauses.append(User.id.in_(team_backup_ids))
        children = User.query.filter(or_(*clauses)).filter(User.id.notin_(admin_ids)).order_by(User.role, User.username, User.id).all()
        for child in children:
            parent_key = child.primary_owner_id if child.is_admin else (
                child.team.primary_admin_id if (child.team and child.team.primary_admin_id) else child.parent_admin_id
            )
            if parent_key in children_by_admin:
                children_by_admin[parent_key].append(child)
        hierarchy = [(item, children_by_admin[item.id]) for item in hierarchy_admins if item]
    elif active_tab == "logs":
        emails = email_query.order_by(EmailConfig.id).limit(50).all()
        log_query = LogManager.mail_only_filter(LogManager.visible_query(current_user))
        if not search:
            log_query = log_query.filter(AuditLog.requested_at >= datetime.utcnow() - timedelta(days=30))
        if owner:
            log_clauses = [User.id == owner.id, User.parent_admin_id == owner.id]
            if owner_team is not None:
                log_clauses.append(User.team_id == owner_team.id)
                if owner_team.backup_admin_id:
                    log_clauses.append(User.id == owner_team.backup_admin_id)
            scoped_ids = db.session.query(User.id).filter(or_(*log_clauses))
            log_query = log_query.filter(AuditLog.user_id.in_(scoped_ids))
        if search:
            pattern = "%" + search + "%"
            matching_users = db.session.query(User.id).filter(or_(
                User.username.ilike(pattern), User.display_name.ilike(pattern), User.note.ilike(pattern)))
            log_query = log_query.filter(or_(AuditLog.message.ilike(pattern), AuditLog.user_id.in_(matching_users)))
        fetch_status_counts = dict(log_query.filter(AuditLog.action == "fetch_code").with_entities(
            AuditLog.status, db.func.count(AuditLog.id)).group_by(AuditLog.status).all())
        fetch_metrics = {"attempts": sum(fetch_status_counts.values()), "success": fetch_status_counts.get("success", 0),
            "not_found": fetch_status_counts.get("not_found", 0),
            "failures": sum(n for status, n in fetch_status_counts.items() if status not in {"success", "not_found"})}
        pagination = log_query.options(joinedload(AuditLog.user), joinedload(AuditLog.email_config)).order_by(AuditLog.requested_at.desc(), AuditLog.id.desc()).paginate(page=page, per_page=per_page, error_out=False)
        logs = pagination.items
        stats = Counter((log.user.display_name or log.user.note or log.user.username, log.user.username) for log in logs if log.user)
        activity_summary = _cached_summary(("activity", current_user.id, owner.id if owner else None), lambda: LogManager.get_recent_activity_summary(current_user=current_user, days=30, scope_admin_id=owner.id if owner else None))
        quota_overview = build_recent_quota_overview(emails)
    if active_tab == "analytics":
        analytics_scope()
    if current_user.is_system_admin and active_tab == "backup":
        maintenance_runs = MaintenanceRun.query.order_by(MaintenanceRun.started_at.desc()).limit(30).all()
        latest_run = maintenance_runs[0] if maintenance_runs else None
        latest_success = MaintenanceRun.query.filter(
            MaintenanceRun.status.in_(["success", "warning"]),
            MaintenanceRun.backup_path.isnot(None),
        ).order_by(MaintenanceRun.finished_at.desc()).first()
        now = datetime.utcnow()
        health, health_message = calculate_protection_health(latest_run, latest_success, now)
        from system_status import runtime_snapshot
        rt_snapshot = runtime_snapshot()
        runtime_backup = rt_snapshot.get("backup") if isinstance(rt_snapshot, dict) else None
        if isinstance(runtime_backup, dict):
            rb_state = runtime_backup.get("state")
            if rb_state == "failed":
                health = "red"
                err_code = runtime_backup.get("last_error_code") or "STACK_BACKUP_FAILED"
                health_message = f"本地云端加密备份异常（{err_code}）"
            elif rb_state in {"stale", "unverified"} and health == "green":
                health = "yellow"
                health_message = "本地加密备份超过 26 小时或尚待校验"
        backup_counts = {}
        if latest_success and latest_success.backup_counts:
            try:
                backup_counts = json.loads(latest_success.backup_counts)
            except (TypeError, ValueError):
                backup_counts = {}
        actions_url = os.environ.get("BACKUP_ACTIONS_URL", "")
        backup_repository_url = github_repository_url(
            latest_success.backup_repository if latest_success else None
        )
        try:
            database_metrics = get_database_metrics()
        except Exception:
            db.session.rollback()
            database_metrics = {"available": False, "provider": "postgresql"}
        data_protection = {
            "health": health,
            "health_message": health_message,
            "latest_run": latest_run,
            "latest_success": latest_success,
            "runtime_backup": runtime_backup,
            "backup_counts": backup_counts,
            "raw_log_count": AuditLog.query.count(),
            "daily_stat_count": AuditDailyStat.query.count(),
            "retention_days": os.environ.get("AUDIT_LOG_RETENTION_DAYS", "30"),
            "max_rows": os.environ.get("AUDIT_LOG_MAX_ROWS", "100000"),
            "next_scheduled_run": next_scheduled_run(now, hour=19, minute=20),
            "actions_url": actions_url,
            "backup_repository_url": backup_repository_url,
            "github_login_url": github_login_url(actions_url),
            "database_metrics": database_metrics,
            "neon_console_url": os.environ.get("NEON_CONSOLE_URL", "https://console.neon.tech/app/projects"),
        }
    return render_template(
        "admin.html",
        users=users,
        followup_rows=followup_rows,
        all_emails=emails,
        logs=logs,
        stats=stats.most_common(),
        admins=admins,
        managed_owner_ids=managed_owners,
        backup_admin_ids=backup_admin_ids,
        selected_admin_id=selected_admin_id,
        usage_counts=usage_counts,
        hierarchy=hierarchy,
        audit_retention_days=os.environ.get("AUDIT_LOG_RETENTION_DAYS", "30"),
        audit_max_rows=os.environ.get("AUDIT_LOG_MAX_ROWS", "100000"),
        compact_backup_log_limit=os.environ.get("COMPACT_BACKUP_LOG_LIMIT", "500"),
        login_anomaly_user_ids=login_anomaly_user_ids,
        admin_overview=admin_overview,
        data_protection=data_protection,
        maintenance_runs=maintenance_runs,
        activity_summary=activity_summary,
        quota_overview=quota_overview,
        active_tab=active_tab,
        admin_panel=panel,
        panel_title=section[1] if section else None,
        panel_group=section[2] if section else None,
        focused_user=focused_user,
        pagination=pagination,
        search=search,
        per_page=per_page,
        fetch_metrics=fetch_metrics if active_tab == "logs" else None,
        performance_snapshot=performance_snapshot() if active_tab == "performance" else None,
        gateway_console_visible=is_gateway_operator(),
        system_alert_fallback=os.environ.get("ALERT_EMAIL_TO", "") if current_user.is_system_admin else "",
        meeting_access_by_user={item.user_id: item.enabled for item in MeetingAccess.query.all()},
        meeting_auth_access_by_user={item.user_id: item.enabled for item in MeetingAuthAccess.query.all()},
        meeting_enabled=meeting_enabled(),
        meeting_auth_status=_cached_meeting_auth_status() if current_user.is_system_admin else None,
    )


def _start_inline_meeting_worker():
    if not meeting_enabled() or os.environ.get("MEETING_INLINE_WORKER", "true").lower() != "true":
        return
    def run():
        from meeting_worker import main as worker_main
        worker_main(app)
    threading.Thread(target=run, name="meeting-worker", daemon=True).start()


_meeting_kick_lock = threading.Lock()
def _kick_inline_meeting_worker(booking_id=None):
    if not meeting_enabled() or os.environ.get("MEETING_INLINE_WORKER", "true").lower() != "true":
        return
    if not _meeting_kick_lock.acquire(blocking=False):
        return
    def run_once_in_background():
        try:
            from meeting_worker import run_once
            run_once(app, allow_create=True, preferred_id=booking_id)
        except Exception:
            app.logger.exception("meeting_worker_kick_failed")
        finally:
            _meeting_kick_lock.release()
            # A series or another request may still be queued. Resume its
            # normal fast polling even if the main loop was idle for a while.
            from meeting_worker import wake_worker
            wake_worker()
    threading.Thread(target=run_once_in_background, name="meeting-worker-kick", daemon=True).start()


from module_management import register as register_module_management
register_module_management(app, globals())
from member_organization import register as register_member_organization
register_member_organization(app, globals())
from team_admin_invites import register as register_team_admin_invites
register_team_admin_invites(app, limiter)
from formula_management import create_blueprint as create_formula_management
app.register_blueprint(create_formula_management(limiter))

from meeting_management import register as register_meeting_management
register_meeting_management(app, globals())
from meeting_operations import register as register_meeting_operations
register_meeting_operations(app, globals())
from qq_assistant import register as register_qq_assistant
register_qq_assistant(app, globals())
from assistant_web import register as register_web_assistant
register_web_assistant(app, globals())
from assistant_admin import register as register_assistant_admin
register_assistant_admin(app, globals())
from registration_onboarding import register as register_onboarding
register_onboarding(app, limiter)

from local_setup import register as register_local_setup
register_local_setup(app, limiter)

@app.before_request
def disable_legacy_admin_provisioning():
    if request.endpoint in {
        "register", "team_admin_invitations", "team_admin_accept", "team_handoff",
        "team_admin_onboarding_seen", "api_personal_upgrade_team_admin", "admin_team_applications",
        "member_organization",
    }:
        abort(404)
    if request.method == "POST" and request.form.get("action") == "add_admin":
        abort(404)


_start_inline_meeting_worker()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=49707, debug=False)
