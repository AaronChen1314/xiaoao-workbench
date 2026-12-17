"""Public registration, team-admin approval workflow, stepper onboarding wizard, and personal resource isolation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import poplib
import ssl
import re
import secrets
import threading
from zoneinfo import ZoneInfo

from flask import (
    has_request_context,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from flask_login import current_user, login_required, login_user
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError

from alerting import send_team_application_notice
from captcha_utils import generate_captcha_svg, verify_captcha
from error_translator import translate_mail_error, translate_meeting_error
from permissions_catalog import (
    PERMISSION_PRESETS,
    apply_member_permissions,
    normalize_permission_payload,
    parse_invite_permissions_json,
    summarize_permissions,
    user_has_permission,
)
from models import (
    EmailConfig,
    LogManager,
    MeetingAccess,
    MeetingCredential,
    SYSTEM_ADMIN_USERNAME,
    Team,
    TeamAdminApplication,
    TeamInviteCode,
    TeamJoinRequest,
    TeamOnboardingState,
    User,
    db,
    is_secret_mask,
)

_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,32}$")
_RESERVED_USERNAMES = {"admin", "system", "root", "administrator", "support", "system_admin"}
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_POP_HOST_BY_DOMAIN = {
    "qq.com": "pop.qq.com",
    "vip.qq.com": "pop.qq.com",
    "foxmail.com": "pop.qq.com",
    "163.com": "pop.163.com",
    "vip.163.com": "pop.163.com",
    "126.com": "pop.126.com",
    "yeah.net": "pop.yeah.net",
    "sina.com": "pop.sina.com",
    "sina.cn": "pop.sina.com",
    "sohu.com": "pop3.sohu.com",
    "aliyun.com": "pop3.aliyun.com",
    "outlook.com": "outlook.office365.com",
    "hotmail.com": "outlook.office365.com",
    "live.com": "outlook.office365.com",
    "gmail.com": "pop.gmail.com",
    "icloud.com": "pop.mail.me.com",
    "me.com": "pop.mail.me.com",
}


def infer_pop_host(email_address: str) -> str:
    """Resolve default POP3 server host from any valid email domain without forcing QQ."""
    cleaned = re.sub(r"\s+", "", email_address or "").lower()
    if "@" not in cleaned:
        return "pop.qq.com"
    domain = cleaned.split("@", 1)[1]
    if domain in _POP_HOST_BY_DOMAIN:
        return _POP_HOST_BY_DOMAIN[domain]
    return f"pop.{domain}"


def normalize_email_input(raw: str | None) -> tuple[str, str | None]:
    """Normalize complete email address without ever auto-appending a domain suffix."""
    cleaned = re.sub(r"\s+", "", raw or "").lower()
    if not cleaned:
        return "", "请输入完整邮箱地址，包含 @ 及域名（例如：member@example.com）。"
    if cleaned.count("@") > 1:
        return "", "邮箱地址格式不正确（包含多个 @，请勿重复输入）。"
    if "@" not in cleaned:
        return "", "请填写完整邮箱地址，包含 @ 及域名（例如：member@example.com）。"
    local, domain = cleaned.split("@", 1)
    if (
        not local
        or not domain
        or ".." in local
        or ".." in domain
        or local.startswith(".")
        or local.endswith(".")
        or not _EMAIL_RE.fullmatch(cleaned)
        or len(cleaned) > 255
    ):
        return "", "请输入有效的邮箱地址（例如：member@example.com）。"
    return cleaned, None


def workspace_next_step(user):
    if user.is_admin:
        return None
    if user.is_pending_team_admin or user.is_rejected_team_admin:
        return {
            "title": "创建团队申请审核中" if user.is_pending_team_admin else "创建团队申请未通过",
            "detail": "可以查看申请进度或处理结果。",
            "links": [{"text": "查看创建团队申请", "href": url_for("review_status")}],
        }
    latest = TeamJoinRequest.query.filter_by(user_id=user.id).order_by(
        TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc(),
    ).first()
    team_name = latest.team.name if latest and latest.team else "目标团队"
    if latest and latest.status == "pending":
        links = [{"text": "查看入队申请", "href": url_for("account", _anchor="step-join")}] if user.is_independent_user else []
        return {"title": "入队申请审核中", "detail": f"等待「{team_name}」的管理员审核。", "links": links}
    if latest and latest.status == "rejected":
        links = [{"text": "重新申请入队", "href": url_for("account", _anchor="step-join")}] if user.is_independent_user else []
        return {"title": "入队申请未通过", "detail": latest.reject_reason or "请核对申请后重新提交。", "links": links}
    if latest and latest.status == "approved":
        from meeting_scope import teams_for
        if teams_for(user).filter_by(id=latest.team_id).first():
            links = []
            if latest.approved_mail and user_has_permission(user, "mail.code.use"):
                links.append({"text": "打开邮件获取", "href": url_for("dashboard")})
            if latest.approved_meeting and user_has_permission(user, "meeting.calendar.view"):
                links.append({"text": "打开会议预约", "href": url_for("meeting_page")})
            return {"title": "已通过入队审核", "detail": team_name, "links": links}
    if user.is_independent_user and not EmailConfig.query.filter_by(
        owner_scope="personal", owner_user_id=user.id,
    ).filter(EmailConfig.encrypted_auth_code != "").first():
        return {
            "title": "开始使用邮件获取",
            "detail": "绑定个人邮箱，或使用邀请码申请团队邮箱权限。",
            "links": [
                {"text": "绑定个人邮箱", "href": url_for("account", _anchor="step-mail")},
                {"text": "申请加入团队", "href": url_for("account", _anchor="step-join")},
            ],
        }
    return None


def mark_onboarding_completed_if_started(user: User | None, *, reason: str = "用户结束或离开首次初始化流程") -> bool:
    """Persist onboarding_completed_at when a user who started onboarding exits or continues to workspace."""
    if not session.pop("onboarding_started", False):
        return False
    if not user or not getattr(user, "is_authenticated", False):
        return False
    target = db.session.get(User, user.id)
    if not target or not target.needs_first_login_onboarding:
        return False
    target.onboarding_completed_at = datetime.utcnow()
    LogManager.add_log(
        target,
        action="complete_onboarding",
        status="success",
        message=reason[:200],
        module="onboarding",
        target_object=f"用户:{target.username}",
        visible_to_admin=True,
        commit=False,
    )
    db.session.commit()
    return True


def _validate_username(username: str) -> str | None:
    if not username or not _USERNAME_RE.fullmatch(username):
        return "账号需为 3–32 位字母、数字、下划线、点或短横线。"
    if username.lower() in _RESERVED_USERNAMES:
        return "该账号名称为系统保留字，请更换。"
    return None


def _validate_strong_password(password: str, confirm: str) -> str | None:
    if not password or len(password) < 8 or len(password) > 128:
        return "密码长度需在 8–128 个字符之间。"
    if not (any(ch.isalpha() for ch in password) and any(ch.isdigit() for ch in password)):
        return "密码需同时包含字母和数字。"
    if password != confirm:
        return "两次输入的密码不一致。"
    return None


def _safe_next(raw: str | None) -> str:
    value = (raw or "").strip()
    if value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/"


def _notify_system_admin_async(app, *, username: str, requested_team_name: str, college: str, advisor: str, contact_qq: str, review_url: str) -> None:
    if app.testing:
        send_team_application_notice(
            username=username,
            requested_team_name=requested_team_name,
            college=college,
            advisor=advisor,
            contact_qq=contact_qq,
            review_url=review_url,
        )
        return

    def _run():
        send_team_application_notice(
            username=username,
            requested_team_name=requested_team_name,
            college=college,
            advisor=advisor,
            contact_qq=contact_qq,
            review_url=review_url,
        )

    threading.Thread(target=_run, daemon=True, name="team-app-notify").start()


def test_pop3_connection(email_address: str, auth_code: str, *, pop_host: str = "pop.qq.com", pop_port: int = 995) -> tuple[bool, str, str]:
    """Run live POP3 SSL login check and return (ok, code, friendly_message)."""
    host = str(pop_host or "").strip()
    if (not host or any(char.isspace() for char in host) or "://" in host
            or not email_address or not auth_code or any(char in email_address + auth_code for char in "\r\n")
            or not isinstance(pop_port, int) or isinstance(pop_port, bool) or not 1 <= pop_port <= 65535):
        return False, "CONFIG_ERROR", "请检查 POP3 主机、端口及邮箱配置。"
    pop3 = None
    authenticating = False
    try:
        pop3 = poplib.POP3_SSL(host, pop_port, timeout=12, context=ssl.create_default_context())
        authenticating = True
        pop3.user(email_address)
        pop3.pass_(auth_code)
        authenticating = False
        count, _ = pop3.stat()
        pop3.quit()
        return True, "OK", f"邮箱连接成功，当前收件箱共 {count} 封邮件。"
    except Exception as exc:
        code, _ = translate_mail_error(exc)
        if isinstance(exc, poplib.error_proto) and authenticating and code not in {"POP3_DISABLED", "RATE_LIMITED"}:
            code = "AUTH_FAILED"
        if code in {"AUTH_FAILED", "INVALID_USER"}:
            return False, code, "请检查邮箱地址及 POP3 授权码是否正确。QQ 邮箱请使用 16 位邮箱授权码。"
        if code == "TIMEOUT":
            return False, code, "请检查服务器地址、端口及网络连接。"
        return False, code, "请检查 POP3 服务是否开启及服务器配置。"
    finally:
        if pop3 is not None:
            try:
                pop3.close()
            except Exception:
                pass


def resolve_user_meeting_credential(user: User | None) -> MeetingCredential | None:
    from meeting_scope import credential_for
    return credential_for(user)


MAX_ACTIVE_INVITES_PER_TEAM = 3
_BEIJING_TZ = ZoneInfo("Asia/Shanghai")


def resolve_team_for_admin(user: User) -> Team | None:
    if not user or not user.is_admin or user.is_system_admin:
        return None
    team = user.effective_team
    if team is None:
        team = Team.create_for_owner(user)
        db.session.flush()
    return team


def resolve_invite_team_for_actor(user: User) -> Team | None:
    """Return the Team whose invites/join-requests this user may manage."""
    if not user or not user.is_authenticated or not user.is_active:
        return None
    if user.is_system_admin:
        from meeting_scope import teams_for, active_team
        team_id = request.args.get("team_id", type=int) if has_request_context() else None
        return teams_for(user).filter_by(id=team_id).first() if team_id else active_team(user)
    from meeting_scope import active_team, can_manage_team, team_permission
    team = active_team(user)
    if can_manage_team(user, team) or (team and team_permission(user, team, "team.invites.manage")):
        return team
    if user.is_admin and not team and user.effective_team is None:
        return resolve_team_for_admin(user)
    return None


def resolve_resource_team_for_actor(user: User, team_id: int | None = None) -> Team | None:
    """Only system administrators may configure shared team mail/meeting resources."""
    if not user or not user.is_authenticated or not user.is_active:
        return None
    if not user.is_system_admin:
        return None
    if team_id:
        return Team.query.filter_by(id=team_id, status="active").first()
    return Team.query.filter_by(status="active").order_by(Team.id.asc()).first()


def team_accessible_email_map(team: Team | None) -> dict[int, EmailConfig]:
    """Return {email_id: EmailConfig} for all team-scoped mailboxes belonging to team."""
    if team is None:
        return {}
    admin_ids = set(team.admin_ids())
    if not admin_ids:
        return {}
    rows = (
        EmailConfig.query.filter(
            EmailConfig.owner_scope == "team",
            EmailConfig.owner_admin_id.in_(admin_ids),
        )
        .order_by(EmailConfig.id)
        .all()
    )
    return {row.id: row for row in rows}


def _save_scoped_mail_config(
    *,
    owner_scope: str,
    owner_id: int,
    display_name: str,
    email_address: str,
    auth_code_raw: str,
    pop_host: str = "pop.qq.com",
    pop_port: int = 995,
) -> tuple[EmailConfig | None, str | None]:
    email_address, email_err = normalize_email_input(email_address)
    if email_err:
        return None, email_err
    display_name = (display_name or "").strip() or (email_address.split("@")[0] if "@" in email_address else "我的邮箱")
    pop_host = (pop_host or "pop.qq.com").strip()[:120]
    try:
        pop_port_int = int(pop_port or 995)
        if not 1 <= pop_port_int <= 65535:
            raise ValueError
    except (TypeError, ValueError):
        return None, "POP3 端口号无效（常用加密端口为 995）。"

    if owner_scope == "personal":
        existing_self = EmailConfig.query.filter_by(owner_scope="personal", owner_user_id=owner_id).first()
    else:
        existing_self = EmailConfig.query.filter_by(owner_scope="team", owner_admin_id=owner_id).order_by(EmailConfig.id).first()

    conflict = EmailConfig.query.filter_by(email_address=email_address).first()
    if conflict and (existing_self is None or conflict.id != existing_self.id):
        return None, "该邮箱地址已被其他账号或团队绑定，请更换。"

    if existing_self is None:
        if is_secret_mask(auth_code_raw):
            return None, "首次绑定必须填写邮箱授权码。"
        row = EmailConfig(
            display_name=display_name[:120],
            email_address=email_address,
            encrypted_auth_code="",
            owner_scope=owner_scope,
            owner_admin_id=owner_id if owner_scope == "team" else None,
            owner_user_id=owner_id if owner_scope == "personal" else None,
            pop_host=pop_host,
            pop_port=pop_port_int,
        )
        row.set_auth_code(auth_code_raw.strip())
        db.session.add(row)
        db.session.flush()
        return row, None

    existing_self.display_name = display_name[:120]
    existing_self.email_address = email_address
    existing_self.pop_host = pop_host
    existing_self.pop_port = pop_port_int
    if not is_secret_mask(auth_code_raw):
        existing_self.set_auth_code(auth_code_raw.strip())
    return existing_self, None


def _save_scoped_openapi_credential(
    *,
    scope_type: str,
    scope_id: int,
    app_id: str,
    sdk_id: str,
    secret_id_raw: str,
    secret_key_raw: str,
) -> tuple[MeetingCredential | None, str | None]:
    app_id = (app_id or "").strip()[:120]
    sdk_id = (sdk_id or "").strip()[:120]
    cred = MeetingCredential.query.filter_by(scope_type=scope_type, scope_id=scope_id).first()
    if cred is None:
        cred = MeetingCredential(scope_type=scope_type, scope_id=scope_id)
        db.session.add(cred)

    has_existing_id = bool(cred.encrypted_secret_id)
    has_existing_key = bool(cred.encrypted_secret_key)
    if not app_id:
        return None, "请填写腾讯会议 AppId。"
    if is_secret_mask(secret_id_raw) and not has_existing_id:
        return None, "请填写腾讯会议 SecretId。"
    if is_secret_mask(secret_key_raw) and not has_existing_key:
        return None, "请填写腾讯会议 SecretKey。"

    if cred.provider_mode != "tmeet_oauth" or not cred.encrypted_cli_config:
        cred.provider_mode = "openapi"
        cred.auth_status = "unconfigured"
    cred.api_app_id = app_id
    cred.api_sdk_id = sdk_id or None
    if not is_secret_mask(secret_id_raw):
        cred.set_secret_id(secret_id_raw.strip())
    if not is_secret_mask(secret_key_raw):
        cred.set_secret_key(secret_key_raw.strip())
    if cred.provider_mode == "openapi":
        cred.account_label = f"OpenAPI ({app_id[:6]}***)"
        cred.last_error_code = None
    db.session.flush()
    return cred, None


def register(app, limiter):
    """Register public signup, team-admin approval, onboarding wizard, and personal binding routes."""
    global EmailConfig, LogManager, MeetingAccess, MeetingCredential
    global SYSTEM_ADMIN_USERNAME, Team, TeamAdminApplication, TeamInviteCode
    global TeamJoinRequest, TeamOnboardingState, User, db, is_secret_mask
    from models import (
        EmailConfig,
        LogManager,
        MeetingAccess,
        MeetingCredential,
        SYSTEM_ADMIN_USERNAME,
        Team,
        TeamAdminApplication,
        TeamInviteCode,
        TeamJoinRequest,
        TeamOnboardingState,
        User,
        db,
        is_secret_mask,
    )

    @app.get("/captcha.svg")
    @limiter.limit("30 per minute")
    def signup_captcha_svg():
        svg = generate_captcha_svg()
        resp = Response(svg, status=200, mimetype="image/svg+xml; charset=utf-8")
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    @app.route("/signup", methods=["GET", "POST"])
    @limiter.limit("15 per hour; 40 per day", methods=["POST"], error_message="注册尝试过于频繁，请稍后再试。")
    def signup():
        if current_user.is_authenticated:
            if current_user.is_pending_team_admin or current_user.is_rejected_team_admin:
                return redirect(url_for("review_status"))
            return redirect(url_for("account"))

        next_path = _safe_next(request.args.get("next") or request.form.get("next"))
        active_type = "user"
        form_values = {}

        if request.method == "POST":
            form_values = {
                "username": (request.form.get("username") or "").strip(),
                "display_name": (request.form.get("display_name") or "").strip(),
                "requested_team_name": (request.form.get("requested_team_name") or "").strip(),
                "college": (request.form.get("college") or "").strip(),
                "advisor": (request.form.get("advisor") or "").strip(),
                "contact_qq": (request.form.get("contact_qq") or "").strip(),
            }
            username = form_values["username"]
            password = request.form.get("password") or ""
            confirm = request.form.get("confirm_password") or ""
            captcha_input = request.form.get("captcha") or ""

            error = None
            if not verify_captcha(captcha_input):
                error = "图形验证码错误或已过期，请点击图片刷新后重试。"
            elif err := _validate_username(username):
                error = err
            elif err := _validate_strong_password(password, confirm):
                error = err
            elif len(form_values["display_name"]) > 120:
                error = "姓名备注不能超过 120 个字符。"
            elif User.query.filter_by(username=username).first():
                error = "该账号已被注册，请直接登录或更换账号名。"
            elif active_type == "team_admin":
                if not form_values["requested_team_name"] or len(form_values["requested_team_name"]) > 120:
                    error = "请填写申请创建的团队名称（1–120 字）。"
                elif not form_values["college"] or len(form_values["college"]) > 120:
                    error = "请填写所属学院（必填，平台严格保密）。"
                elif not form_values["advisor"] or len(form_values["advisor"]) > 120:
                    error = "请填写所属导师（必填，平台严格保密）。"
                elif len(form_values["contact_qq"]) > 40:
                    error = "联系 QQ 长度不能超过 40 个字符。"

            if error:
                flash(error, "danger")
                return render_template("signup.html", active_type=active_type, form_values=form_values, next_path=next_path), 400

            try:
                user = User(
                    username=username,
                    role="user",
                    display_name=form_values["display_name"] or None,
                    team_id=None,
                    parent_admin_id=None,
                    account_status="pending_team_admin" if active_type == "team_admin" else "active",
                    registration_source="self_team_admin" if active_type == "team_admin" else "self_user",
                )
                user.set_password(password)
                db.session.add(user)
                from push_policy import onboard_reminders
                onboard_reminders(user)
                db.session.flush()

                if active_type == "team_admin":
                    app_row = TeamAdminApplication(
                        user_id=user.id,
                        requested_team_name=form_values["requested_team_name"],
                        college=form_values["college"],
                        advisor=form_values["advisor"],
                        contact_qq=form_values["contact_qq"] or None,
                        status="pending",
                    )
                    db.session.add(app_row)
                    LogManager.add_log(
                        user,
                        action="team_admin_signup",
                        status="info",
                        message=f"提交团队管理员申请：{form_values['requested_team_name']}",
                        visible_to_admin=False,
                        commit=False,
                    )
                    db.session.commit()
                    login_user(user)
                    _notify_system_admin_async(
                        current_app._get_current_object(),
                        username=user.username,
                        requested_team_name=app_row.requested_team_name,
                        college=app_row.college,
                        advisor=app_row.advisor,
                        contact_qq=app_row.contact_qq or "",
                        review_url=url_for("admin_team_applications", _external=True),
                    )
                    flash("申请已提交，系统管理员审核通过后即可创建团队并配置资源。", "success")
                    return redirect(url_for("review_status"))

                LogManager.add_log(
                    user,
                    action="user_signup",
                    status="success",
                    message="独立普通用户自助注册",
                    visible_to_admin=True,
                    module="auth",
                    target_object=f"用户:{user.username}",
                    commit=False,
                )
                db.session.commit()
                login_user(user)
                flash("注册成功！请按需完成引导设置，或直接开始使用。", "success")
                return redirect(url_for("user_onboarding", next=next_path if next_path != "/" else None))
            except IntegrityError:
                db.session.rollback()
                flash("该账号已被注册，请更换账号名重试。", "danger")
                return render_template("signup.html", active_type=active_type, form_values=form_values, next_path=next_path), 409

        return render_template("signup.html", active_type=active_type, form_values=form_values, next_path=next_path)

    @app.route("/onboarding/review-status", methods=["GET", "POST"])
    @login_required
    def review_status():
        if current_user.is_system_admin:
            return redirect(url_for("admin_team_applications"))
        if current_user.is_admin:
            return redirect(url_for("module_members"))
        app_row = (
            TeamAdminApplication.query.filter_by(user_id=current_user.id)
            .order_by(TeamAdminApplication.created_at.desc(), TeamAdminApplication.id.desc())
            .first()
        )
        if not app_row and current_user.account_status == "active":
            return redirect(url_for("account"))

        if request.method == "POST":
            if not app_row or app_row.status != "rejected":
                abort(409, description="当前申请状态不支持重新提交。")
            team_name = (request.form.get("requested_team_name") or "").strip()
            college = (request.form.get("college") or "").strip()
            advisor = (request.form.get("advisor") or "").strip()
            contact_qq = (request.form.get("contact_qq") or "").strip()
            if not team_name or len(team_name) > 120:
                flash("请填写申请团队名称（1–120 字）。", "danger")
            elif not college or len(college) > 120:
                flash("请填写所属学院（必填）。", "danger")
            elif not advisor or len(advisor) > 120:
                flash("请填写所属导师（必填）。", "danger")
            else:
                app_row.requested_team_name = team_name
                app_row.college = college
                app_row.advisor = advisor
                app_row.contact_qq = contact_qq[:40] or None
                app_row.status = "pending"
                app_row.reject_reason = None
                app_row.resubmit_count = int(app_row.resubmit_count or 0) + 1
                app_row.updated_at = datetime.utcnow()
                current_user.account_status = "pending_team_admin"
                LogManager.add_log(
                    current_user._get_current_object(),
                    action="team_admin_resubmit",
                    status="info",
                    message=f"修改并重新提交团队管理员申请：{team_name}",
                    visible_to_admin=False,
                    commit=False,
                )
                db.session.commit()
                _notify_system_admin_async(
                    current_app._get_current_object(),
                    username=current_user.username,
                    requested_team_name=app_row.requested_team_name,
                    college=app_row.college,
                    advisor=app_row.advisor,
                    contact_qq=app_row.contact_qq or "",
                    review_url=url_for("admin_team_applications", _external=True),
                )
                flash("已修改并重新提交审核，请耐心等待系统管理员处理。", "success")
                return redirect(url_for("review_status"))

        return render_template("review_status.html", application=app_row)

    @app.route("/admin/team-applications", methods=["GET", "POST"])
    @login_required
    def admin_team_applications():
        if not current_user.is_system_admin:
            abort(403)
        if request.method == "POST":
            app_id = request.form.get("application_id", type=int)
            action = (request.form.get("action") or "").strip()
            row = db.session.get(TeamAdminApplication, app_id, with_for_update=action != "preview_approve") if app_id else None
            if not row or row.status != "pending":
                flash("该申请不存在或已被处理。", "warning")
                return redirect(url_for("admin_team_applications"))
            applicant = db.session.get(User, row.user_id)
            if not applicant:
                flash("申请人账号不存在。", "danger")
                return redirect(url_for("admin_team_applications"))

            if action in {"preview_approve", "approve"}:
                signer = URLSafeTimedSerializer(current_app.secret_key, salt="team-admin-approval-v1")
                identity = [
                    hashlib.sha256(current_user.get_id().encode()).hexdigest(), row.id,
                    row.user_id, row.requested_team_name, row.updated_at.isoformat(),
                    applicant.username, applicant.role, applicant.account_status,
                ]
                if action == "preview_approve":
                    return render_template("admin_team_applications.html", approval=row,
                                           approval_token=signer.dumps(identity))
                token = request.form.get("approval_token", "")
                try:
                    if signer.loads(token, max_age=300) != identity:
                        raise BadSignature("application changed")
                except BadSignature:
                    abort(409, description="申请或会话已变化，请重新核对后确认。")

            now = datetime.utcnow()
            if action == "approve":
                row.status = "approved"
                row.reject_reason = None
                row.reviewed_by_id = current_user.id
                row.reviewed_at = now
                applicant.role = "admin"
                applicant.account_status = "active"
                applicant.parent_admin_id = None
                team = Team.for_owner(applicant)
                if team is None:
                    team = Team.create_for_owner(applicant, name=row.requested_team_name)
                    db.session.flush()
                else:
                    team.name = row.requested_team_name
                    applicant.team = team
                if TeamOnboardingState.query.filter_by(team_id=team.id).first() is None:
                    db.session.add(TeamOnboardingState(team_id=team.id, current_step=1))
                LogManager.add_log(
                    current_user._get_current_object(),
                    action="team_admin_approved",
                    status="success",
                    message=f"审核通过团队管理员申请：{applicant.username} / 团队 {team.name}",
                    visible_to_admin=False,
                    commit=False,
                )
                db.session.commit()
                flash(f"已通过 {applicant.username} 的团队管理员申请。", "success")
            elif action == "reject":
                reason = (request.form.get("reject_reason") or "").strip()
                if not reason:
                    flash("驳回申请时必须填写具体原因，以便申请人修改重提。", "danger")
                    return redirect(url_for("admin_team_applications"))
                row.status = "rejected"
                row.reject_reason = reason[:500]
                row.reviewed_by_id = current_user.id
                row.reviewed_at = now
                applicant.account_status = "rejected_team_admin"
                LogManager.add_log(
                    current_user._get_current_object(),
                    action="team_admin_rejected",
                    status="info",
                    message=f"驳回团队管理员申请：{applicant.username}（{reason[:100]}）",
                    visible_to_admin=False,
                    commit=False,
                )
                db.session.commit()
                flash(f"已驳回 {applicant.username} 的申请。", "info")
            return redirect(url_for("admin_team_applications"))

        status_filter = (request.args.get("status") or "pending").strip()
        if status_filter not in {"pending", "approved", "rejected", "all"}:
            status_filter = "pending"
        query = TeamAdminApplication.query.order_by(TeamAdminApplication.created_at.desc(), TeamAdminApplication.id.desc())
        if status_filter != "all":
            query = query.filter_by(status=status_filter)
        applications = query.limit(100).all()
        pending_count = TeamAdminApplication.query.filter_by(status="pending").count()
        return render_template(
            "admin_team_applications.html",
            applications=applications,
            status_filter=status_filter,
            pending_count=pending_count,
        )

    @app.get("/onboarding/team")
    @login_required
    def team_onboarding():
        if not current_user.is_system_admin:
            abort(403)
        team = resolve_resource_team_for_actor(current_user, request.args.get("team_id", type=int))
        if team is None:
            abort(404)
        state = TeamOnboardingState.query.filter_by(team_id=team.id).first()
        if state is None:
            state = TeamOnboardingState(team_id=team.id, current_step=1)
            db.session.add(state)
        db.session.commit()

        owner_ids = set(team.admin_ids()) or {current_user.id}
        mailbox = EmailConfig.query.filter(EmailConfig.owner_scope == "team", EmailConfig.owner_admin_id.in_(owner_ids)).order_by(EmailConfig.id).first()
        cred = (
            MeetingCredential.query.filter_by(scope_type="team", scope_id=team.id)
            .order_by(MeetingCredential.is_enabled.desc(), MeetingCredential.is_default.desc(), MeetingCredential.id.asc())
            .first()
        )
        return render_template(
            "team_onboarding.html",
            team=team,
            state=state,
            mailbox_summary=mailbox.masked_summary() if mailbox else None,
            meeting_summary=cred.masked_summary() if cred else None,
        )

    @app.post("/api/onboarding/team/mail")
    @login_required
    def api_onboarding_team_mail():
        if not current_user.is_system_admin:
            return jsonify(ok=False, error="平台共享资源由系统管理员统一配置和管理，团队管理员无权操作。"), 403
        data = request.get_json(silent=True) or {}
        team = resolve_resource_team_for_actor(current_user, data.get("team_id"))
        if team is None:
            return jsonify(ok=False, error="未找到目标团队。"), 404
        row, err = _save_scoped_mail_config(
            owner_scope="team",
            owner_id=team.primary_admin_id or current_user.id,
            display_name=data.get("display_name") or "",
            email_address=data.get("email_address") or "",
            auth_code_raw=data.get("auth_code") or "",
            pop_host=data.get("pop_host") or "pop.qq.com",
            pop_port=data.get("pop_port") or 995,
        )
        if err:
            db.session.rollback()
            return jsonify(ok=False, error=err, code="VALIDATION_ERROR"), 400

        state = TeamOnboardingState.query.filter_by(team_id=team.id).first() or TeamOnboardingState(team_id=team.id)
        db.session.add(state)

        ok, code, message = test_pop3_connection(
            row.email_address,
            row.auth_code,
            pop_host=row.pop_host,
            pop_port=row.pop_port,
        )
        row.health_status = "ok" if ok else ("auth_failed" if code in {"AUTH_FAILED", "POP3_DISABLED"} else "error")
        row.last_error_code = None if ok else code
        row.last_tested_at = datetime.utcnow()
        if ok:
            state.mail_step_status = "configured"
            state.current_step = max(int(state.current_step or 1), 2)
        db.session.commit()
        return jsonify(
            ok=ok,
            code=code,
            message=message,
            mailbox=row.masked_summary(),
            step_status=state.mail_step_status,
        ), (200 if ok else 400)

    def resolve_meeting_team(team_id):
        from meeting_scope import active_team, can_manage_team
        team = active_team(current_user)
        if current_user.is_system_admin and team_id is not None:
            return Team.query.filter_by(id=team_id, status="active").first()
        if not can_manage_team(current_user, team):
            return None
        return team if team_id is None or str(team_id) == str(team.id) else None

    @app.post("/api/onboarding/team/meeting/oauth/start")
    @login_required
    def api_onboarding_team_oauth_start():
        payload = request.get_json(silent=True) or {}
        team = resolve_meeting_team(payload.get("team_id"))
        if team is None:
            return jsonify(error="无权配置该团队的腾讯会议。"), 403
        cred_id = payload.get("credential_id")
        if cred_id is not None and cred_id != "":
            try:
                cred_id = int(cred_id)
            except (TypeError, ValueError):
                return jsonify(error="会议账号编号无效。"), 400
            if not MeetingCredential.query.filter_by(id=cred_id, scope_type="team", scope_id=team.id).first():
                return jsonify(error="目标会议账号不属于当前团队。"), 403
        else:
            cred_id = None
        create_new = bool(payload.get("create_new")) and cred_id is None
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_meeting_oauth_start",
            status="info",
            message=f"团队 {team.id} 发起腾讯会议扫码授权（{'新增账号' if create_new else (f'账号 #{cred_id}' if cred_id else '默认账号')}）",
            module="meeting",
            commit=False,
        )
        db.session.commit()
        from meeting_auth import start_for_scope

        result = start_for_scope(
            "team",
            team.id,
            reauthorize=bool(payload.get("reauthorize")) or create_new,
            credential_id=cred_id,
            create_new=create_new,
        )
        from qr_svg import make_qr_data_url
        auth_url = result.get("auth_url") or result.get("url")
        if auth_url:
            result = {**result, "auth_url": auth_url, "qr_data_url": make_qr_data_url(auth_url)}
        return jsonify(result)

    @app.get("/api/onboarding/team/meeting/oauth/status")
    @login_required
    def api_onboarding_team_oauth_status():
        team = resolve_meeting_team(request.args.get("team_id", type=int))
        if team is None:
            return jsonify(error="无权配置该团队的腾讯会议。"), 403
        cred_id = request.args.get("credential_id", type=int)
        if cred_id is not None and not MeetingCredential.query.filter_by(id=cred_id, scope_type="team", scope_id=team.id).first():
            return jsonify(error="目标会议账号不属于当前团队。"), 403
        create_new = request.args.get("create_new") in {"1", "true", "yes"}
        from meeting_auth import status_for_scope

        result = status_for_scope("team", team.id, credential_id=cred_id, create_new=create_new)
        if result.get("status") == "authenticated":
            state = TeamOnboardingState.query.filter_by(team_id=team.id).first()
            if state:
                state.meeting_step_status = "configured"
                state.current_step = 3
                db.session.commit()
        from qr_svg import make_qr_data_url
        auth_url = result.get("auth_url") or result.get("url")
        if auth_url:
            result = {**result, "auth_url": auth_url, "qr_data_url": make_qr_data_url(auth_url)}
        return jsonify(result)

    @app.post("/api/onboarding/team/meeting/openapi")
    @login_required
    def api_onboarding_team_openapi():
        data = request.get_json(silent=True) or {}
        team = resolve_meeting_team(data.get("team_id"))
        if team is None:
            return jsonify(ok=False, error="无权配置该团队的腾讯会议。"), 403
        cred, err = _save_scoped_openapi_credential(
            scope_type="team",
            scope_id=team.id,
            app_id=data.get("api_app_id") or "",
            sdk_id=data.get("api_sdk_id") or "",
            secret_id_raw=data.get("secret_id") or "",
            secret_key_raw=data.get("secret_key") or "",
        )
        if err:
            db.session.rollback()
            return jsonify(ok=False, error=err, code="OPENAPI_INCOMPLETE"), 400
        state = TeamOnboardingState.query.filter_by(team_id=team.id).first() or TeamOnboardingState(team_id=team.id)
        db.session.add(state)
        state.meeting_step_status = "configured"
        state.current_step = 3
        db.session.commit()
        return jsonify(ok=True, message="OpenAPI 密钥已加密保存。实际预约请使用扫码授权。", credential=cred.masked_summary())

    @app.post("/api/onboarding/team/test-all")
    @login_required
    def api_onboarding_team_test_all():
        if not current_user.is_system_admin:
            return jsonify(ok=False, error="平台共享资源由系统管理员统一配置和管理，团队管理员无权操作。"), 403
        data = request.get_json(silent=True) or {}
        team = resolve_resource_team_for_actor(current_user, data.get("team_id"))
        if team is None:
            return jsonify(ok=False, error="未找到目标团队。"), 404
        state = TeamOnboardingState.query.filter_by(team_id=team.id).first() or TeamOnboardingState(team_id=team.id)
        db.session.add(state)

        owner_ids = set(team.admin_ids()) or {current_user.id}
        mailbox = EmailConfig.query.filter(EmailConfig.owner_scope == "team", EmailConfig.owner_admin_id.in_(owner_ids)).order_by(EmailConfig.id).first()
        if mailbox:
            mail_ok, mail_code, mail_msg = test_pop3_connection(
                mailbox.email_address,
                mailbox.auth_code,
                pop_host=mailbox.pop_host,
                pop_port=mailbox.pop_port,
            )
            mailbox.health_status = "ok" if mail_ok else ("auth_failed" if mail_code in {"AUTH_FAILED", "POP3_DISABLED"} else "error")
            mailbox.last_error_code = None if mail_ok else mail_code
            mailbox.last_tested_at = datetime.utcnow()
            if mail_ok:
                state.mail_step_status = "configured"
        else:
            mail_ok, mail_code, mail_msg = False, "NOT_CONFIGURED", "尚未配置团队邮箱（可稍后在邮件管理中添加）。"

        cred = (
            MeetingCredential.query.filter_by(scope_type="team", scope_id=team.id)
            .order_by(MeetingCredential.is_enabled.desc(), MeetingCredential.is_default.desc(), MeetingCredential.id.asc())
            .first()
        )
        if cred is None:
            meeting_ok = False
            meeting_code, meeting_msg = translate_meeting_error("NOT_LOGGED_IN")
        elif cred.provider_mode == "openapi":
            meeting_ok = False
            meeting_code = "OAUTH_REQUIRED"
            meeting_msg = "OpenAPI 密钥已保存。请扫码授权后验证实际预约连接。"
        else:
            from meeting_auth import status_for_scope
            st = status_for_scope("team", team.id, credential_id=cred.id)
            meeting_ok = st.get("status") == "authenticated"
            if meeting_ok:
                meeting_code, meeting_msg = "OK", f"腾讯会议已授权（{st.get('account') or cred.account_label or '已绑定'}）。"
                state.meeting_step_status = "configured"
            else:
                meeting_code, meeting_msg = translate_meeting_error(cred.last_error_code or st.get("status"), st.get("error") or "")

        state.last_connectivity_test_at = datetime.utcnow()
        db.session.commit()
        return jsonify(
            ok=mail_ok or meeting_ok,
            mail={"ok": mail_ok, "code": mail_code, "message": mail_msg},
            meeting={"ok": meeting_ok, "code": meeting_code, "message": meeting_msg},
        )

    @app.post("/api/onboarding/team/skip")
    @login_required
    def api_onboarding_team_skip():
        if not current_user.is_system_admin:
            return jsonify(ok=False, error="平台共享资源由系统管理员统一配置和管理。"), 403
        data = request.get_json(silent=True) or {}
        team = resolve_resource_team_for_actor(current_user, data.get("team_id"))
        if team is None:
            return jsonify(ok=False), 404
        step = str(data.get("step") or "all")
        state = TeamOnboardingState.query.filter_by(team_id=team.id).first() or TeamOnboardingState(team_id=team.id)
        db.session.add(state)
        now = datetime.utcnow()
        if step == "1":
            if state.mail_step_status == "pending":
                state.mail_step_status = "skipped"
            state.current_step = max(int(state.current_step or 1), 2)
        elif step == "2":
            if state.meeting_step_status == "pending":
                state.meeting_step_status = "skipped"
            state.current_step = 3
        else:
            state.dismissed_at = now
        db.session.commit()
        return jsonify(ok=True, redirect_url=url_for("module_members") if current_user.is_admin else url_for("account"))

    @app.post("/api/onboarding/team/complete")
    @login_required
    def api_onboarding_team_complete():
        if not current_user.is_system_admin:
            return jsonify(ok=False, error="平台共享资源由系统管理员统一配置和管理。"), 403
        data = request.get_json(silent=True) or {}
        team = resolve_resource_team_for_actor(current_user, data.get("team_id"))
        if team is None:
            return jsonify(ok=False), 404
        state = TeamOnboardingState.query.filter_by(team_id=team.id).first() or TeamOnboardingState(team_id=team.id)
        db.session.add(state)
        state.current_step = 3
        state.completed_at = datetime.utcnow()
        db.session.commit()
        return jsonify(ok=True, redirect_url=url_for("module_members") if current_user.is_admin else url_for("account"))

    _INVITE_STATUS_LABELS = {
        "active": "生效中",
        "expired": "已过期",
        "exhausted": "已用满",
        "disabled": "已停用",
        "deleted": "已删除",
    }

    def _parse_invite_expiry(data: dict):
        now = datetime.utcnow()
        duration_mode = (data.get("duration_mode") or "").strip().lower()
        never_expire = bool(data.get("never_expire"))
        raw_days = data.get("days")

        if duration_mode == "forever" or never_expire or (duration_mode == "" and raw_days in (0, "0")):
            return None
        if duration_mode == "24h":
            return now + timedelta(hours=24)
        if duration_mode == "7d":
            return now + timedelta(days=7)
        if duration_mode == "30d":
            return now + timedelta(days=30)
        if duration_mode == "custom":
            raw_dt = (data.get("expires_at") or "").strip()
            if not raw_dt:
                raise ValueError("请选择自定义截止时间。")
            try:
                parsed = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("自定义截止时间格式无效。") from exc
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=_BEIJING_TZ)
            utc_naive = parsed.astimezone(timezone.utc).replace(tzinfo=None)
            if utc_naive <= now + timedelta(minutes=1):
                raise ValueError("自定义截止时间必须晚于当前时间。")
            return utc_naive

        days = max(1, min(int(raw_days if raw_days not in (None, "") else 7), 3650))
        return now + timedelta(days=days)

    def _parse_invite_max_uses(data: dict):
        unlimited = data.get("unlimited") is True
        raw_max_uses = data.get("max_uses")
        if unlimited or raw_max_uses in ("", None, 0, "0"):
            return None
        val = int(raw_max_uses)
        if val < 1 or val > 10000:
            raise ValueError("人数上限需在 1 至 10000 之间。")
        return val

    def _limit_invite_payload(payload, team, actor, *, strict=False):
        from meeting_scope import active_team, can_manage_team, team_permission
        if not actor or not actor.is_active:
            if strict:
                raise ValueError("邀请码创建者已停用。")
            return {**payload, "permissions": [], "email_ids": [], "formula_daily_limit": 0}
        if can_manage_team(actor, team):
            return payload
        if not team_permission(actor, team, "team.invites.manage"):
            if strict:
                raise ValueError("无权为此团队分配邀请码权限。")
            return {**payload, "permissions": [], "email_ids": [], "formula_daily_limit": 0}
        from meeting_scope import additional_membership
        membership = additional_membership(actor, team)
        if membership:
            from permissions_catalog import parse_invite_permissions_json
            allowed_emails = set(parse_invite_permissions_json(membership.permissions_json)["email_ids"])
        else:
            allowed_emails = {mail.id for mail in actor.allowed_emails} if actor.effective_team == team else set()
        allowed_emails.intersection_update(team_accessible_email_map(team))
        permissions = [key for key in payload["permissions"] if team_permission(actor, team, key)]
        emails = [email_id for email_id in payload["email_ids"] if email_id in allowed_emails]
        own_limit = actor.formula_daily_limit if actor.formula_daily_limit is not None else 30
        limit = min(own_limit, payload["formula_daily_limit"])
        if strict and (permissions != payload["permissions"] or emails != payload["email_ids"] or limit != payload["formula_daily_limit"]):
            raise ValueError("邀请码预设权限不得超过你的权限范围。")
        return {**payload, "permissions": permissions, "email_ids": emails, "formula_daily_limit": limit}

    def _parse_invite_permissions(data: dict, team: Team, *, actor_is_system_admin: bool):
        team_emails = team_accessible_email_map(team)
        if "invite_access" in data:
            access = data["invite_access"]
            if (not isinstance(access, dict) or set(access) != {"mail", "meeting"}
                    or any(type(v) is not bool for v in access.values()) or not any(access.values())):
                raise ValueError("请至少选择邮箱权限或腾讯会议权限中的一项。")
            from meeting_scope import can_manage_team, additional_membership
            keys, ids = [], set()
            if access["mail"]:
                keys.extend(["mail.mailbox.view", "mail.code.use"])
                ids = set(team_emails)
                if not can_manage_team(current_user, team):
                    membership = additional_membership(current_user, team)
                    ids.intersection_update(parse_invite_permissions_json(membership.permissions_json)["email_ids"]
                                            if membership else [m.id for m in current_user.allowed_emails])
                if not ids:
                    raise ValueError("暂无可授权的团队邮箱，请先配置邮箱或取消勾选邮箱权限。")
            if access["meeting"]:
                keys.extend(["meeting.calendar.view", "meeting.book.use"])
            data = dict(permissions=keys, email_ids=sorted(ids), formula_daily_limit=0, preset_key="custom")
        preset_key = (data.get("preset_key") or ("custom" if "permissions" in data else "basic")).strip()
        preset = PERMISSION_PRESETS.get(preset_key, {})
        raw_perms = data.get("permissions")
        email_ids = data.get("email_ids", [])
        if raw_perms is None:
            raw_perms = preset.get("permissions")
            if "email_ids" not in data and preset.get("select_all_emails"):
                # Snapshot the team's available mailbox grants when issuing the invite.
                from meeting_scope import can_manage_team
                if can_manage_team(current_user, team):
                    email_ids = sorted(team_emails)
                else:
                    email_ids = sorted(set(team_emails) & {mail.id for mail in current_user.get_accessible_emails()})
        payload = normalize_permission_payload(
            raw_perms,
            email_ids=email_ids,
            formula_daily_limit=data.get("formula_daily_limit", 30),
            preset_key=preset_key,
            actor_is_system_admin=actor_is_system_admin,
            allowed_email_ids=set(team_emails.keys()),
        )
        return _limit_invite_payload(payload, team, current_user, strict=True), team_emails

    def _serialize_invite(row: TeamInviteCode, team_emails: dict[int, EmailConfig], now: datetime | None = None) -> dict:
        now = now or datetime.utcnow()
        status = row.status_at(now)
        raw_code = row.raw_code
        parsed = row.parsed_permissions()
        summary = summarize_permissions(parsed, team_emails)
        return {
            "id": row.id,
            "label": row.label or "默认邀请码",
            "code_preview": row.code_preview,
            "raw_code": raw_code or None,
            "join_url": url_for("join_via_invite_page", raw_code=raw_code, _external=True) if raw_code else None,
            "status": status,
            "status_label": _INVITE_STATUS_LABELS.get(status, status),
            "approval_mode": row.approval_mode or "direct",
            "approval_mode_label": "需管理员审核" if row.approval_mode == "review" else "直接加入",
            "preset_key": row.preset_key or parsed.get("preset_key") or "custom",
            "used_count": int(row.used_count or 0),
            "max_uses": row.max_uses,
            "expires_at": row.expires_at.isoformat() + "Z" if row.expires_at else None,
            "created_at": row.created_at.isoformat() + "Z" if row.created_at else None,
            "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else None,
            "permissions_payload": parsed,
            "permission_summary": summary,
        }

    def _issue_invite_row(
        team: Team,
        actor_user: User,
        expires_at: datetime | None,
        max_uses_int: int | None,
        *,
        label: str = "默认邀请码",
        approval_mode: str = "direct",
        permissions_payload: dict | None = None,
    ):
        raw_code = "TEAM-" + secrets.token_hex(4).upper()
        payload = permissions_payload or parse_invite_permissions_json(None)
        row = TeamInviteCode(
            team_id=team.id,
            code_hash=TeamInviteCode.hash_code(raw_code),
            code_preview=raw_code[:9] + "••••",
            label=label[:60] or "默认邀请码",
            approval_mode=approval_mode if approval_mode in {"direct", "review"} else "direct",
            preset_key=payload.get("preset_key") or "custom",
            permissions_json=json.dumps(payload, ensure_ascii=False),
            created_by_id=actor_user.id,
            expires_at=expires_at,
            max_uses=max_uses_int,
        )
        row.set_raw_code(raw_code)
        db.session.add(row)
        db.session.flush()
        return row, raw_code

    def _active_team_invites(team_id: int, now: datetime | None = None) -> list[TeamInviteCode]:
        now = now or datetime.utcnow()
        rows = (
            TeamInviteCode.query.filter(
                TeamInviteCode.team_id == team_id,
                TeamInviteCode.deleted_at.is_(None),
                TeamInviteCode.revoked_at.is_(None),
            )
            .order_by(TeamInviteCode.created_at.desc(), TeamInviteCode.id.desc())
            .all()
        )
        return [row for row in rows if row.status_at(now) == "active"]

    @app.get("/api/team-invites")
    @login_required
    def api_team_invites_list():
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="仅团队管理员或获授权成员可查看邀请码。"), 403
        now = datetime.utcnow()
        team_emails = team_accessible_email_map(team)
        rows = (
            TeamInviteCode.query.filter(
                TeamInviteCode.team_id == team.id,
                TeamInviteCode.deleted_at.is_(None),
            )
            .order_by(TeamInviteCode.created_at.desc(), TeamInviteCode.id.desc())
            .all()
        )
        serialized = [_serialize_invite(row, team_emails, now) for row in rows]
        serialized.sort(key=lambda item: (0 if item["status"] == "active" else 1, -(item["id"])))
        active_count = sum(1 for item in serialized if item["status"] == "active")
        pending_count = TeamJoinRequest.query.filter_by(team_id=team.id, status="pending").count()
        return jsonify(
            ok=True,
            invites=serialized,
            active_count=active_count,
            max_active=MAX_ACTIVE_INVITES_PER_TEAM,
            pending_join_requests_count=pending_count,
            mailboxes=[
                {"id": m.id, "display_name": m.display_name, "email_address": m.email_address}
                for m in team_emails.values()
            ],
        )

    @app.post("/api/team-invites/create")
    @login_required
    def api_team_invite_create():
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="仅团队管理员或获授权成员可生成本团队邀请码。"), 403
        data = request.get_json(silent=True) or {}
        label = (data.get("label") or "").strip()[:60] or "默认邀请码"
        approval_mode = (data.get("approval_mode") or "direct").strip().lower()
        if approval_mode not in {"direct", "review"}:
            return jsonify(ok=False, error="加入方式无效。"), 400
        try:
            expires_at = _parse_invite_expiry(data)
            max_uses_int = _parse_invite_max_uses(data)
            permissions_payload, team_emails = _parse_invite_permissions(
                data, team, actor_is_system_admin=current_user.is_system_admin
            )
        except (TypeError, ValueError) as exc:
            return jsonify(ok=False, error=str(exc) or "邀请码参数无效。"), 400

        # Serialize concurrent invite creation per team to strictly enforce the 3-active limit.
        locked_team = Team.query.filter_by(id=team.id).with_for_update().first()
        now = datetime.utcnow()
        active_rows = _active_team_invites(locked_team.id, now)
        if len(active_rows) >= MAX_ACTIVE_INVITES_PER_TEAM:
            db.session.rollback()
            return jsonify(
                ok=False,
                code="INVITE_LIMIT_REACHED",
                error=f"当前生效中的团队邀请码已达上限（{MAX_ACTIVE_INVITES_PER_TEAM} 份），请先停用或删除旧邀请码后再创建。",
                active_count=len(active_rows),
                max_active=MAX_ACTIVE_INVITES_PER_TEAM,
            ), 409

        row, raw_code = _issue_invite_row(
            locked_team,
            current_user,
            expires_at,
            max_uses_int,
            label=label,
            approval_mode=approval_mode,
            permissions_payload=permissions_payload,
        )
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_invite_create",
            status="success",
            message=f"生成团队邀请码 {row.code_preview}（备注：{row.label}，模式：{row.approval_mode}，上限：{row.max_uses or '不限'}）",
            commit=False,
        )
        db.session.commit()
        invite_data = _serialize_invite(row, team_emails, now)
        return jsonify(
            ok=True,
            id=row.id,
            code=raw_code,
            preview=row.code_preview,
            expires_at=row.expires_at.isoformat() + "Z" if row.expires_at else None,
            max_uses=row.max_uses,
            used_count=row.used_count,
            invite=invite_data,
        )

    @app.post("/api/team-invites/<int:invite_id>/update")
    @login_required
    def api_team_invite_update(invite_id: int):
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="无权限。"), 403
        row = TeamInviteCode.query.filter(
            TeamInviteCode.id == invite_id,
            TeamInviteCode.team_id == team.id,
            TeamInviteCode.deleted_at.is_(None),
        ).with_for_update().first()
        if not row:
            return jsonify(ok=False, error="邀请码不存在或已删除。"), 404
        if row.revoked_at is not None:
            db.session.rollback()
            return jsonify(ok=False, error="已停用的邀请码不可修改，请新建邀请码。"), 409

        data = request.get_json(silent=True) or {}
        if "label" in data:
            new_label = (data.get("label") or "").strip()[:60]
            if not new_label:
                db.session.rollback()
                return jsonify(ok=False, error="邀请码备注名不能为空。"), 400
            row.label = new_label
        if "approval_mode" in data:
            mode = (data.get("approval_mode") or "").strip().lower()
            if mode not in {"direct", "review"}:
                db.session.rollback()
                return jsonify(ok=False, error="加入方式无效。"), 400
            row.approval_mode = mode
        try:
            if any(k in data for k in ("duration_mode", "never_expire", "days", "expires_at")):
                row.expires_at = _parse_invite_expiry(data)
            if any(k in data for k in ("unlimited", "max_uses")):
                row.max_uses = _parse_invite_max_uses(data)
            team_emails = team_accessible_email_map(team)
            _limit_invite_payload(row.parsed_permissions(), team, current_user, strict=True)
            if any(k in data for k in ("permissions", "preset_key", "email_ids", "formula_daily_limit")):
                payload, _ = _parse_invite_permissions(
                    data, team, actor_is_system_admin=current_user.is_system_admin
                )
                row.preset_key = payload.get("preset_key") or "custom"
                row.permissions_json = json.dumps(payload, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            db.session.rollback()
            return jsonify(ok=False, error=str(exc) or "参数无效。"), 400

        row.updated_at = datetime.utcnow()
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_invite_update",
            status="success",
            message=f"修改邀请码 {row.code_preview}（备注：{row.label}，仅影响后续新成员）",
            commit=False,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            invite=_serialize_invite(row, team_emails),
            message="邀请码配置已更新（仅对之后加入的新成员生效，不影响现有成员）。",
        )

    @app.post("/api/team-invites/reset")
    @login_required
    def api_team_invite_reset():
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="仅团队管理员或获授权成员可重置邀请码。"), 403
        data = request.get_json(silent=True) or {}
        label = (data.get("label") or "").strip()[:60] or "默认邀请码"
        approval_mode = (data.get("approval_mode") or "direct").strip().lower()
        if approval_mode not in {"direct", "review"}:
            return jsonify(ok=False, error="加入方式无效。"), 400
        try:
            expires_at = _parse_invite_expiry(data)
            max_uses_int = _parse_invite_max_uses(data)
            permissions_payload, team_emails = _parse_invite_permissions(
                data, team, actor_is_system_admin=current_user.is_system_admin
            )
        except (TypeError, ValueError) as exc:
            return jsonify(ok=False, error=str(exc) or "邀请码参数无效。"), 400
        Team.query.filter_by(id=team.id).with_for_update().one()
        now = datetime.utcnow()
        revoked_count = TeamInviteCode.query.filter(
            TeamInviteCode.team_id == team.id,
            TeamInviteCode.deleted_at.is_(None),
            TeamInviteCode.revoked_at.is_(None),
        ).update({"revoked_at": now, "updated_at": now}, synchronize_session=False)
        row, raw_code = _issue_invite_row(
            team,
            current_user,
            expires_at,
            max_uses_int,
            label=label,
            approval_mode=approval_mode,
            permissions_payload=permissions_payload,
        )
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_invite_reset",
            status="success",
            message=f"一键重置团队邀请码为 {row.code_preview}，停用旧码 {revoked_count} 个",
            commit=False,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            revoked_count=revoked_count,
            id=row.id,
            code=raw_code,
            preview=row.code_preview,
            expires_at=row.expires_at.isoformat() + "Z" if row.expires_at else None,
            max_uses=row.max_uses,
            used_count=row.used_count,
            invite=_serialize_invite(row, team_emails, now),
        )

    @app.post("/api/team-invites/<int:invite_id>/disable")
    @app.post("/api/team-invites/<int:invite_id>/revoke")
    @login_required
    def api_team_invite_revoke(invite_id: int):
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="无权限。"), 403
        row = TeamInviteCode.query.filter(
            TeamInviteCode.id == invite_id,
            TeamInviteCode.team_id == team.id,
            TeamInviteCode.deleted_at.is_(None),
        ).with_for_update().first_or_404()
        now = datetime.utcnow()
        if row.revoked_at is None:
            row.revoked_at = now
            row.updated_at = now
            LogManager.add_log(
                current_user._get_current_object(),
                action="team_invite_disable",
                status="success",
                message=f"停用团队邀请码 {row.code_preview}（备注：{row.label}，不影响已加入成员）",
                commit=False,
            )
            db.session.commit()
        return jsonify(ok=True, message="邀请码已停用并释放名额（已加入成员权限不受影响）。")

    @app.post("/api/team-invites/<int:invite_id>/enable")
    @login_required
    def api_team_invite_enable(invite_id: int):
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            abort(403)
        Team.query.filter_by(id=team.id).with_for_update().one()
        row = TeamInviteCode.query.filter_by(id=invite_id, team_id=team.id, deleted_at=None).with_for_update().first_or_404()
        now = datetime.utcnow()
        if row.revoked_at is None:
            return jsonify(ok=True)
        if ((row.expires_at and row.expires_at <= now) or
                (row.max_uses is not None and row.used_count >= row.max_uses)):
            return jsonify(ok=False, error="邀请码已过期或用完，请新建邀请码。"), 409
        if len(_active_team_invites(team.id, now)) >= MAX_ACTIVE_INVITES_PER_TEAM:
            return jsonify(ok=False, error="已达到生效邀请码数量上限。"), 409
        row.revoked_at = None
        row.updated_at = now
        LogManager.add_log(current_user._get_current_object(), action="team_invite_enable",
                           status="success", message=f"启用邀请码 {row.code_preview}", commit=False)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/team-invites/<int:invite_id>/delete")
    @login_required
    def api_team_invite_delete(invite_id: int):
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="无权限。"), 403
        row = TeamInviteCode.query.filter(
            TeamInviteCode.id == invite_id,
            TeamInviteCode.team_id == team.id,
            TeamInviteCode.deleted_at.is_(None),
        ).with_for_update().first_or_404()
        now = datetime.utcnow()
        row.deleted_at = now
        row.revoked_at = row.revoked_at or now
        row.updated_at = now
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_invite_delete",
            status="success",
            message=f"删除团队邀请码 {row.code_preview}（备注：{row.label}，不影响已加入成员）",
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, message="邀请码已删除并释放名额（已加入成员权限与来源记录不受影响）。")

    @app.get("/onboarding/welcome")
    @login_required
    def user_onboarding():
        next_path = _safe_next(request.args.get("next")) or url_for("index")
        if not current_user.needs_first_login_onboarding:
            return redirect(next_path)
        session["onboarding_started"] = True
        personal_email = EmailConfig.query.filter_by(owner_scope="personal", owner_user_id=current_user.id).first()
        personal_meeting = MeetingCredential.query.filter_by(scope_type="user", scope_id=current_user.id).first()
        personal_email_bound = bool(personal_email and personal_email.health_status == "ok")
        personal_meeting_bound = bool(personal_meeting and personal_meeting.provider_mode == "tmeet_oauth" and personal_meeting.auth_status == "authenticated")
        latest_join_request = (
            TeamJoinRequest.query.filter_by(user_id=current_user.id)
            .order_by(TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc())
            .first()
        )
        prefill_invite_code = (request.args.get("invite") or "").strip().upper()
        initial_step = 1
        if not prefill_invite_code and not (latest_join_request and latest_join_request.status == "pending"):
            if personal_meeting_bound:
                initial_step = 4
            elif personal_email_bound:
                initial_step = 3
        return render_template(
            "user_onboarding.html",
            next_path=next_path,
            prefill_invite_code=prefill_invite_code,
            personal_email=personal_email.masked_summary() if personal_email_bound else None,
            personal_meeting=personal_meeting.masked_summary() if personal_meeting_bound else None,
            personal_email_bound=personal_email_bound,
            personal_meeting_bound=personal_meeting_bound,
            latest_join_request=latest_join_request,
            initial_step=initial_step,
        )

    @app.post("/api/onboarding/user/complete")
    @login_required
    def api_onboarding_user_complete():
        data = request.get_json(silent=True) or {}
        next_path = _safe_next(data.get("next") or request.form.get("next")) or url_for("index")
        session.pop("onboarding_started", None)
        user = db.session.get(User, current_user.id)
        if user and user.onboarding_completed_at is None:
            user.onboarding_completed_at = datetime.utcnow()
            LogManager.add_log(
                user,
                action="complete_onboarding",
                status="success",
                message="用户完成或主动结束首次初始化设置",
                module="onboarding",
                target_object=f"用户:{user.username}",
                visible_to_admin=True,
                commit=False,
            )
            db.session.commit()
        return jsonify(ok=True, completed=True, redirect_url=next_path)

    @app.post("/api/personal/mail")
    @login_required
    def api_personal_mail_save():
        if current_user.team_id and not current_user.is_system_admin:
            return jsonify(ok=False, error="团队成员的通知邮箱由本人设置或团队管理员分配。"), 403
        data = request.get_json(silent=True) or {}
        email_address, email_err = normalize_email_input(data.get("email_address") or "")
        if email_err:
            return jsonify(ok=False, error=email_err), 400
        auth_code_raw = str(data.get("auth_code") or "").strip()
        if not auth_code_raw:
            return jsonify(ok=False, error="请输入邮箱 POP3 授权码。"), 400
        pop_host = (data.get("pop_host") or "").strip()[:120] or infer_pop_host(email_address)
        try:
            pop_port_int = int(data.get("pop_port") or 995)
            if not 1 <= pop_port_int <= 65535:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify(ok=False, error="POP3 端口号无效（常用加密端口为 995）。"), 400

        existing_self = EmailConfig.query.filter_by(owner_scope="personal", owner_user_id=current_user.id).first()
        conflict = EmailConfig.query.filter_by(email_address=email_address).first()
        if conflict and (existing_self is None or conflict.id != existing_self.id):
            return jsonify(ok=False, error="该邮箱地址已被其他账号或团队绑定，请更换。"), 400
        if is_secret_mask(auth_code_raw):
            if existing_self and existing_self.encrypted_auth_code:
                test_auth_code = existing_self.auth_code
            else:
                return jsonify(ok=False, error="请输入邮箱 POP3 授权码。"), 400
        else:
            test_auth_code = auth_code_raw

        # Verify POP3 connectivity BEFORE persisting as bound.
        ok, code, message = test_pop3_connection(
            email_address,
            test_auth_code,
            pop_host=pop_host,
            pop_port=pop_port_int,
        )
        if not ok:
            LogManager.add_log(
                current_user._get_current_object(),
                action="personal_mail_bind",
                status="failed",
                message=f"个人邮箱验证失败 {email_address}（{code}）",
                module="account",
                target_object=f"个人邮箱:{email_address}",
                visible_to_admin=True,
                commit=True,
            )
            return jsonify(ok=False, code=code, error=message, message=message), 400

        row, err = _save_scoped_mail_config(
            owner_scope="personal",
            owner_id=current_user.id,
            display_name=data.get("display_name") or "个人邮箱",
            email_address=email_address,
            auth_code_raw=auth_code_raw,
            pop_host=pop_host,
            pop_port=pop_port_int,
        )
        if err:
            db.session.rollback()
            return jsonify(ok=False, error=err), 400
        row.health_status = "ok"
        row.last_error_code = None
        row.last_tested_at = datetime.utcnow()
        LogManager.add_log(
            current_user._get_current_object(),
            action="personal_mail_bind",
            status="success",
            message=f"绑定个人邮箱 {row.email_address}（连通）",
            module="account",
            target_object=f"个人邮箱:{row.email_address}",
            visible_to_admin=True,
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, code=code, message=message, mailbox=row.masked_summary()), 200

    @app.post("/api/personal/meeting/oauth/start")
    @login_required
    def api_personal_meeting_oauth_start():
        if not current_user.is_independent_user:
            return jsonify(error="仅独立普通用户可绑定个人腾讯会议。"), 403
        from meeting_auth import start_for_scope
        from qr_svg import make_qr_data_url

        payload = request.get_json(silent=True) or {}
        result = dict(start_for_scope("user", current_user.id, reauthorize=bool(payload.get("reauthorize"))))
        auth_url = result.get("auth_url") or result.get("url")
        if auth_url:
            result["url"] = auth_url
            result["auth_url"] = auth_url
            qr_data_url = make_qr_data_url(auth_url)
            if qr_data_url:
                result["qr_data_url"] = qr_data_url
        LogManager.add_log(
            current_user._get_current_object(),
            action="personal_meeting_bind",
            status="info" if result.get("status") != "failed" else "failed",
            message="发起个人腾讯会议扫码授权",
            module="account",
            target_object="个人腾讯会议",
            visible_to_admin=True,
        )
        return jsonify(result)

    @app.get("/api/personal/meeting/oauth/status")
    @login_required
    def api_personal_meeting_oauth_status():
        if not current_user.is_independent_user:
            return jsonify(error="仅独立普通用户可绑定个人腾讯会议。"), 403
        from meeting_auth import status_for_scope
        from qr_svg import make_qr_data_url

        result = dict(status_for_scope("user", current_user.id))
        auth_url = result.get("auth_url") or result.get("url")
        if auth_url:
            result["url"] = auth_url
            result["auth_url"] = auth_url
            qr_data_url = make_qr_data_url(auth_url)
            if qr_data_url:
                result["qr_data_url"] = qr_data_url
        return jsonify(result)

    @app.post("/api/personal/meeting/openapi")
    @login_required
    def api_personal_meeting_openapi():
        if not current_user.is_independent_user:
            return jsonify(ok=False, error="仅独立普通用户可绑定个人腾讯会议。"), 403
        data = request.get_json(silent=True) or {}
        cred, err = _save_scoped_openapi_credential(
            scope_type="user",
            scope_id=current_user.id,
            app_id=data.get("api_app_id") or "",
            sdk_id=data.get("api_sdk_id") or "",
            secret_id_raw=data.get("secret_id") or "",
            secret_key_raw=data.get("secret_key") or "",
        )
        if err:
            db.session.rollback()
            return jsonify(ok=False, error=err), 400
        LogManager.add_log(
            current_user._get_current_object(),
            action="personal_meeting_bind",
            status="success",
            message=f"配置个人腾讯会议 OpenAPI（{cred.account_label}）",
            module="account",
            target_object="个人腾讯会议",
            visible_to_admin=True,
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, message="OpenAPI 密钥已加密保存。实际预约请使用扫码授权。", credential=cred.masked_summary())

    def _assign_invite_membership(target, team, payload, invite):
        from models import MeetingCredentialGrant, TeamMembership
        creator = invite.created_by if invite else team.primary_admin
        if not target.is_independent_user:
            membership = db.session.get(TeamMembership, (team.id, target.id))
            if membership is None:
                membership = TeamMembership(team_id=team.id, user_id=target.id)
                db.session.add(membership)
            membership.permissions_json = json.dumps(payload, ensure_ascii=False)
        else:
            target.team_id = team.id
            from push_policy import onboard_reminders
            onboard_reminders(target)
            target.parent_admin_id = team.primary_admin_id
            target.registration_source = "team_invited"
            target.joined_via_invite_id = invite.id if invite else None
            target.joined_via_invite_label = invite.label if invite else "入队审核"
            target.joined_team_at = datetime.utcnow()
            target.onboarding_completed_at = target.onboarding_completed_at or datetime.utcnow()
            team_emails = team_accessible_email_map(team)
            apply_member_permissions(target, payload, actor_id=creator.id if creator else team.primary_admin_id,
                                     source="invite_code" if invite else "join_request", sync_emails=True,
                                     accessible_email_map=team_emails)
        # Functional permissions do not grant an account. An authorised admin can
        # preassign the team's concrete account when the invitation includes booking.
        from meeting_scope import can_manage_team
        if creator and can_manage_team(creator, team) and "meeting.book.use" in payload.get("permissions", []):
            cred = (
            MeetingCredential.query.filter_by(scope_type="team", scope_id=team.id)
            .order_by(MeetingCredential.is_enabled.desc(), MeetingCredential.is_default.desc(), MeetingCredential.id.asc())
            .first()
        )
            if cred and cred.is_enabled and not db.session.get(MeetingCredentialGrant, (cred.id, target.id)):
                db.session.add(MeetingCredentialGrant(credential_id=cred.id, user_id=target.id))

    def _build_invite_preview(raw_code: str):
        code_upper = (raw_code or "").strip().upper()
        if not code_upper:
            return None, None, "请先输入团队邀请码。"
        invite = TeamInviteCode.query.filter_by(code_hash=TeamInviteCode.hash_code(code_upper)).first()
        if not invite or not invite.is_valid_at():
            return None, None, "邀请码无效、已过期、已停用或已达到人数上限。"
        team = db.session.get(Team, invite.team_id)
        if not team or team.status != "active" or not team.primary_admin_id:
            return None, None, "目标团队暂不可加入，请联系团队管理员。"
        team_emails = team_accessible_email_map(team)
        parsed = invite.parsed_permissions()
        summary = summarize_permissions(parsed, team_emails)
        remaining = None if invite.max_uses is None else max(0, int(invite.max_uses) - int(invite.used_count or 0))
        return invite, {
            "team_id": team.id,
            "team_name": team.name,
            "invite_label": invite.label or "默认邀请码",
            "approval_mode": invite.approval_mode or "direct",
            "approval_mode_label": "需管理员审核后生效" if invite.approval_mode == "review" else "使用后直接加入团队",
            "expires_at": invite.expires_at.isoformat() + "Z" if invite.expires_at else None,
            "remaining_uses": remaining,
            "permission_summary": summary,
            "permissions_payload": parsed,
        }, None

    @app.get("/join")
    @login_required
    def join_team_by_code():
        raw_code = (request.args.get("code") or "").strip().upper()
        if not re.fullmatch(r"TEAM-[A-F0-9]{8}", raw_code):
            return render_template("join_invite.html", preview=None, error="请输入完整的团队邀请码。"), 400
        return redirect(url_for("join_via_invite_page", raw_code=raw_code))

    @app.get("/join/<raw_code>")
    def join_via_invite_page(raw_code: str):
        code_upper = (raw_code or "").strip().upper()
        invite, preview, error = _build_invite_preview(code_upper)
        if current_user.is_authenticated and current_user.needs_first_login_onboarding and preview:
            return redirect(url_for("user_onboarding", invite=code_upper))
        if current_user.is_authenticated and current_user.is_independent_user and preview:
            return redirect(url_for("account", invite=code_upper))
        return render_template(
            "join_invite.html",
            raw_code=code_upper,
            preview=preview,
            error=error,
            already_in_team=bool(current_user.is_authenticated and current_user.is_admin),
        )

    @app.post("/api/personal/invite-preview")
    @app.post("/api/personal/verify-invite-code")
    @login_required
    @limiter.limit("30 per minute")
    def api_personal_verify_invite_code():
        if current_user.is_admin:
            return jsonify(ok=False, error="管理员账号请通过团队交接管理关系。"), 400
        data = request.get_json(silent=True) or {}
        _, preview, err = _build_invite_preview(data.get("invite_code") or "")
        if err:
            return jsonify(ok=False, error=err), 400
        action_hint = "提交入队申请，等待团队管理员审核后生效。" if preview["approval_mode"] == "review" else "确认后将立即加入团队并获得以下权限。"
        return jsonify(
            ok=True,
            **preview,
            message=f"校验通过！目标团队为「{preview['team_name']}」（{preview['invite_label']}），{action_hint}",
        )

    @app.post("/api/personal/join-team")
    @login_required
    def api_personal_join_team():
        from meeting_scope import teams_for
        if current_user.is_admin:
            return jsonify(ok=False, error="管理员账号请通过团队交接管理关系。"), 400
        data = request.get_json(silent=True) or request.form
        raw_code = (data.get("invite_code") or "").strip().upper()
        if not raw_code:
            return jsonify(ok=False, error="请输入团队邀请码。"), 400

        now = datetime.utcnow()
        code_hash = TeamInviteCode.hash_code(raw_code)
        from meeting_auth import _lock_account_binding
        from meeting_binding import join_choice
        from werkzeug.exceptions import Conflict
        _lock_account_binding()
        invite_team_id = db.session.query(TeamInviteCode.team_id).filter_by(code_hash=code_hash).scalar()
        team = Team.query.filter_by(id=invite_team_id, status="active").with_for_update().first() if invite_team_id else None
        invite = TeamInviteCode.query.filter_by(code_hash=code_hash).with_for_update().first()
        if not invite or not invite.is_valid_at(now):
            db.session.rollback()
            return jsonify(ok=False, error="邀请码无效、已过期、已停用或已达到使用上限。"), 400
        if not team or not team.primary_admin_id:
            db.session.rollback()
            return jsonify(ok=False, error="目标团队暂不可加入，请联系团队管理员。"), 400

        if teams_for(current_user).filter_by(id=team.id).first():
            db.session.rollback()
            return jsonify(ok=False, error="你已是该团队成员。"), 409

        team_emails = team_accessible_email_map(team)
        parsed = invite.parsed_permissions()
        if not current_user.is_system_admin:
            parsed = normalize_permission_payload(
                parsed.get("permissions"),
                email_ids=parsed.get("email_ids"),
                formula_daily_limit=parsed.get("formula_daily_limit", 30),
                preset_key=parsed.get("preset_key") or "custom",
                actor_is_system_admin=False,
                allowed_email_ids=set(team_emails.keys()),
            )
        if invite.created_by_id:
            parsed = _limit_invite_payload(parsed, team, invite.created_by)
        mode = invite.approval_mode or "direct"

        target = User.query.populate_existing().filter_by(id=current_user.id).with_for_update().first()
        if not target or not target.is_active or target.is_admin or teams_for(target).filter_by(id=team.id).first():
            db.session.rollback()
            return jsonify(ok=False, error="账号状态已变化，请刷新。"), 409
        try:
            choice, prompt = join_choice(target, team, data)
        except Conflict as exc:
            db.session.rollback()
            return jsonify(ok=False, error=exc.description), 409
        if prompt:
            db.session.rollback()
            return jsonify(ok=False, binding_prompt=prompt, error="请先确认个人会议账号的处理方式。"), 409

        if mode == "direct":
            target = User.query.filter_by(id=current_user.id).with_for_update().first()
            if not target or target.is_admin or teams_for(target).filter_by(id=team.id).first():
                db.session.rollback()
                return jsonify(ok=False, error="当前账号状态已变更，请刷新后重试。"), 409
            try:
                current_app.extensions["meeting_join_choice"](target, team, choice)
                _assign_invite_membership(target, team, parsed, invite)
            except Conflict as exc:
                db.session.rollback()
                return jsonify(ok=False, error=exc.description), 409
            invite.used_count = int(invite.used_count or 0) + 1
            invite.updated_at = now
            LogManager.add_log(
                target,
                action="join_team_via_code",
                status="success",
                message=f"通过邀请码「{invite.label}」（{invite.code_preview}）直接加入团队 {team.name}",
                commit=False,
            )
            db.session.commit()
            if not request.is_json:
                return redirect(url_for("meeting_page"))
            return jsonify(
                ok=True,
                joined=True,
                mode="direct",
                status="joined",
                team_name=team.name,
                invite_label=invite.label or "默认邀请码",
                permission_summary=summarize_permissions(parsed, team_emails),
                message=f"已成功加入团队「{team.name}」（来源：{invite.label or '默认邀请码'}），对应权限已即时生效！",
            )

        existing_pending = TeamJoinRequest.query.filter_by(
            user_id=current_user.id, team_id=team.id, status="pending"
        ).first()
        if existing_pending:
            db.session.rollback()
            return jsonify(ok=False, error="你已向该团队提交过待审核申请，请等待团队管理员处理。"), 409

        granted_set = set(parsed.get("permissions") or [])
        req_mail = bool(data.get("requested_mail")) if "requested_mail" in data else ("mail.code.use" in granted_set)
        req_meeting = bool(data.get("requested_meeting")) if "requested_meeting" in data else ("meeting.book.use" in granted_set)
        req_shared = bool(data.get("requested_shared")) if "requested_shared" in data else any(
            k in granted_set for k in ("team.overview.view", "team.invites.manage")
        )
        note = (data.get("applicant_note") or data.get("note") or "").strip()[:200] or None

        join_req = TeamJoinRequest(
            user_id=current_user.id,
            team_id=team.id,
            invite_code_id=invite.id,
            invite_label_snapshot=invite.label or "默认邀请码",
            requested_permissions_json=json.dumps({**parsed, "_meeting_choice": choice}, ensure_ascii=False),
            requested_mail=req_mail,
            requested_meeting=req_meeting,
            requested_shared=req_shared,
            applicant_note=note,
            status="pending",
        )
        db.session.add(join_req)
        actor_user = db.session.get(User, current_user.id)
        if actor_user and actor_user.onboarding_completed_at is None:
            actor_user.onboarding_completed_at = now
        LogManager.add_log(
            actor_user or current_user._get_current_object(),
            action="team_join_request",
            status="info",
            message=f"使用邀请码「{invite.label}」提交加入团队 {team.name} 的申请",
            module="team",
            target_object=f"团队:{team.name}",
            commit=False,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            joined=False,
            mode="review",
            status="pending",
            request_id=join_req.id,
            team_name=team.name,
            invite_label=invite.label or "默认邀请码",
            message=f"已提交加入团队「{team.name}」的申请，请等待团队管理员审核。审核通过前不开放团队资源。",
        )

    @app.post("/api/personal/join-requests/<int:req_id>/cancel")
    @app.post("/api/personal/join-team/<int:req_id>/cancel")
    @login_required
    def api_personal_join_team_cancel(req_id: int):
        row = TeamJoinRequest.query.filter_by(id=req_id, user_id=current_user.id).first_or_404()
        if row.status != "pending":
            return jsonify(ok=False, error="仅待审核状态的申请可撤销。"), 400
        row.status = "cancelled"
        row.updated_at = datetime.utcnow()
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_join_cancel",
            status="info",
            message=f"撤销加入团队申请 #{row.id}",
            module="team",
            target_object=f"入队申请 #{row.id}",
            visible_to_admin=True,
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, message="已撤销入队申请。")

    @app.get("/api/team-join-requests")
    @login_required
    def api_team_join_requests_list():
        team = resolve_invite_team_for_actor(current_user)
        if team is None:
            return jsonify(ok=False, error="无权限查看入队申请。"), 403
        team_emails = team_accessible_email_map(team)
        rows = (
            TeamJoinRequest.query.filter_by(team_id=team.id, status="pending")
            .order_by(TeamJoinRequest.created_at.desc(), TeamJoinRequest.id.desc())
            .all()
        )
        items = []
        for req in rows:
            parsed = parse_invite_permissions_json(req.requested_permissions_json)
            items.append({
                "id": req.id,
                "user_id": req.user_id,
                "username": req.user.username if req.user else "",
                "display_name": (req.user.display_name or req.user.username) if req.user else "",
                "invite_label": req.invite_label_snapshot or (req.invite_code.label if req.invite_code else "历史邀请码"),
                "invite_revoked": bool(req.invite_code and (req.invite_code.revoked_at or req.invite_code.deleted_at)),
                "applicant_note": req.applicant_note or "",
                "created_at": req.created_at.isoformat() + "Z" if req.created_at else None,
                "permissions_payload": parsed,
                "permission_summary": summarize_permissions(parsed, team_emails),
            })
        return jsonify(ok=True, requests=items, count=len(items))

    @app.post("/api/team-join-requests/<int:req_id>/review")
    @login_required
    def api_team_join_request_review(req_id: int):
        from meeting_auth import _lock_account_binding
        from werkzeug.exceptions import Conflict
        _lock_account_binding()
        join_req = db.session.get(TeamJoinRequest, req_id)
        if not join_req:
            return jsonify(ok=False, error="入队申请不存在。"), 404
        team = db.session.get(Team, join_req.team_id)
        if not team:
            return jsonify(ok=False, error="所属团队不存在。"), 404
        actor_team = resolve_invite_team_for_actor(current_user)
        authorized = current_user.is_system_admin or (actor_team is not None and actor_team.id == team.id)
        if not authorized:
            return jsonify(ok=False, error="无权审核该团队的入队申请。"), 403
        if not Team.query.filter_by(id=team.id, status="active").with_for_update().first():
            abort(409, description="所属团队已停用。")
        join_req = TeamJoinRequest.query.filter_by(id=req_id).populate_existing().with_for_update().first_or_404()
        if join_req.status != "pending":
            return jsonify(ok=False, error="该入队申请已被处理，请刷新页面。"), 409

        data = request.get_json(silent=True) if request.is_json else request.form
        action = data.get("action") if isinstance(data, dict) else None
        if not isinstance(action, str):
            return jsonify(ok=False, error="请提供有效的审核操作。"), 400
        action = action.strip().lower()
        now = datetime.utcnow()

        if action == "reject":
            reason = (data.get("reject_reason") or "").strip()[:255] or "团队管理员未通过本次入队申请，请核对后重新提交。"
            join_req.status = "rejected"
            join_req.reject_reason = reason
            join_req.reviewed_by_id = current_user.id
            join_req.reviewed_at = now
            LogManager.add_log(
                current_user._get_current_object(),
                action="team_join_reject",
                status="info",
                message=f"驳回 {join_req.user.username if join_req.user else join_req.user_id} 加入 {team.name}：{reason}",
                commit=False,
            )
            db.session.commit()
            return jsonify(ok=True, status="rejected", message="已驳回该入队申请。")

        if action not in {"approve", "preview", "confirm"}:
            return jsonify(ok=False, error="无效的审核操作。"), 400

        target = User.query.filter_by(id=join_req.user_id).with_for_update().first()
        if not target or not target.is_active:
            db.session.rollback()
            return jsonify(ok=False, error="申请人账号不存在或已停用。"), 404
        from meeting_scope import teams_for
        if target.is_admin or teams_for(target).filter_by(id=team.id).first():
            db.session.rollback()
            return jsonify(ok=False, error="账号已属于目标团队或不可加入。"), 409

        team_emails = team_accessible_email_map(team)
        raw_email_ids = data.get("email_ids")
        if raw_email_ids is None and not request.is_json:
            raw_email_ids = request.form.getlist("email_ids")
        elif isinstance(raw_email_ids, str):
            raw_email_ids = [s.strip() for s in raw_email_ids.split(",") if s.strip()]
        if raw_email_ids is not None and not isinstance(raw_email_ids, list):
            return jsonify(ok=False, error="请选择有效的邮箱列表。"), 400

        if "permissions" in data:
            raw_perms = data.get("permissions")
            if isinstance(raw_perms, str):
                raw_perms = [s.strip() for s in raw_perms.split(",") if s.strip()]
            if raw_perms is not None and not isinstance(raw_perms, list):
                return jsonify(ok=False, error="请选择有效的权限列表。"), 400
            try:
                final_payload = normalize_permission_payload(
                    raw_perms,
                    email_ids=raw_email_ids if raw_email_ids is not None else [],
                    formula_daily_limit=data.get("formula_daily_limit", 30),
                    preset_key=str(data.get("preset_key") or "custom"),
                    actor_is_system_admin=current_user.is_system_admin,
                    allowed_email_ids=set(team_emails.keys()),
                )
            except ValueError as exc:
                db.session.rollback()
                return jsonify(ok=False, error=str(exc)), 400
        else:
            def _as_bool(val, default=False):
                if val is None:
                    return default
                if isinstance(val, bool):
                    return val
                return str(val).strip().lower() in {"1", "true", "on", "yes"}

            base_payload = parse_invite_permissions_json(join_req.requested_permissions_json)
            perms_set = set(base_payload.get("permissions") or [])
            approve_mail = _as_bool(data.get("approve_mail"), join_req.requested_mail)
            approve_meeting = _as_bool(data.get("approve_meeting"), join_req.requested_meeting)
            approve_shared = _as_bool(data.get("approve_shared"), join_req.requested_shared)
            chosen_ids = (
                [int(x) for x in raw_email_ids if str(x).isdigit() and int(x) in team_emails]
                if raw_email_ids is not None
                else [eid for eid in base_payload.get("email_ids", []) if eid in team_emails]
            )
            if approve_mail and chosen_ids:
                perms_set.update({"mail.mailbox.view", "mail.code.use"})
            else:
                perms_set.discard("mail.code.use")
                if not chosen_ids:
                    perms_set.discard("mail.mailbox.view")
            if approve_meeting:
                perms_set.update({"meeting.calendar.view", "meeting.book.use"})
            else:
                perms_set.difference_update({"meeting.calendar.view", "meeting.book.use", "meeting.series.use"})
            if approve_shared:
                perms_set.add("team.overview.view")
            raw_limit = data.get("formula_daily_limit")
            try:
                limit_val = base_payload.get("formula_daily_limit", 30) if raw_limit in (None, "") else int(raw_limit)
            except (TypeError, ValueError):
                limit_val = 30
            try:
                final_payload = normalize_permission_payload(
                    perms_set,
                    email_ids=chosen_ids if approve_mail else [],
                    formula_daily_limit=limit_val,
                    preset_key="custom",
                    actor_is_system_admin=current_user.is_system_admin,
                    allowed_email_ids=set(team_emails.keys()),
                )
            except ValueError as exc:
                db.session.rollback()
                return jsonify(ok=False, error=str(exc)), 400

        inv = None
        if join_req.invite_code_id:
            inv = TeamInviteCode.query.filter_by(id=join_req.invite_code_id).with_for_update().first()
            if not inv or inv.team_id != team.id or not inv.is_valid_at(now):
                db.session.rollback()
                return jsonify(ok=False, error="该申请关联的邀请码已失效，请使用有效邀请码重新申请。"), 409
            if inv.created_by_id:
                final_payload = _limit_invite_payload(final_payload, team, inv.created_by)

        summary = summarize_permissions(final_payload, team_emails)
        summary["formula_daily_limit"] = final_payload["formula_daily_limit"]
        summary["mailboxes"] = [
            f"{team_emails[email_id].display_name}（{team_emails[email_id].email_address}）"
            for email_id in final_payload["email_ids"]
        ]
        serializer = URLSafeTimedSerializer(current_app.secret_key, salt="team-join-review")
        actor = hashlib.sha256(current_user.get_id().encode()).hexdigest()
        review = [actor, join_req.id, final_payload, summary["mailboxes"]]
        if action == "preview":
            token = serializer.dumps(review)
            db.session.rollback()
            return jsonify(ok=True, review_token=token, summary=summary)
        try:
            preview = serializer.loads(data.get("review_token") or "", max_age=300)
        except (BadSignature, TypeError):
            preview = None
        if preview != review:
            db.session.rollback()
            return jsonify(ok=False, error="请先预览当前授权范围，再确认通过。"), 409

        if inv:
            inv.used_count = int(inv.used_count or 0) + 1
            inv.updated_at = now

        # Only the applicant's stored choice may affect a personal binding.
        choice = json.loads(join_req.requested_permissions_json or "{}").get("_meeting_choice")
        try:
            current_app.extensions["meeting_join_choice"](target, team, choice)
            _assign_invite_membership(target, team, final_payload, inv)
        except Conflict as exc:
            db.session.rollback()
            return jsonify(ok=False, error=exc.description), 409
        final_set = set(final_payload.get("permissions") or [])
        join_req.status = "approved"
        join_req.approved_mail = "mail.code.use" in final_set and bool(final_payload.get("email_ids"))
        join_req.approved_meeting = "meeting.book.use" in final_set
        join_req.approved_shared = any(k in final_set for k in ("team.overview.view", "team.invites.manage"))
        join_req.approved_email_ids_json = json.dumps(final_payload.get("email_ids") or [])
        join_req.approved_permissions_json = json.dumps(final_payload, ensure_ascii=False)
        join_req.reviewed_by_id = current_user.id
        join_req.reviewed_at = now
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_join_approve",
            status="success",
            message=(
                f"审核通过 {target.username} 加入团队 {team.name}（来源：{target.joined_via_invite_label}，"
                f"邮箱数={len(final_payload.get('email_ids') or [])}，权限数={len(final_set)}）"
            ),
            commit=False,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            status="approved",
            summary=summary,
            message=f"已审核通过 {target.display_name or target.username} 加入团队「{team.name}」，所选细粒度权限已生效。",
        )

    @app.post("/api/personal/upgrade-team-admin")
    @login_required
    def api_personal_upgrade_team_admin():
        if not current_user.is_independent_user:
            return jsonify(ok=False, error="仅独立普通用户可发起团队管理员升级申请。"), 400
        existing = TeamAdminApplication.query.filter_by(user_id=current_user.id, status="pending").first()
        if existing:
            return jsonify(ok=False, error="你已有一条待审核的升级申请，请等待系统管理员处理（或联系）。"), 409
        data = request.get_json(silent=True) or {}
        team_name = (data.get("requested_team_name") or "").strip()
        college = (data.get("college") or "").strip()
        advisor = (data.get("advisor") or "").strip()
        contact_qq = (data.get("contact_qq") or "").strip()
        if not team_name or len(team_name) > 120:
            return jsonify(ok=False, error="请填写团队名称（1–120 字）。"), 400
        if not college or len(college) > 120:
            return jsonify(ok=False, error="请填写所属学院（必填，仅作内部统计）。"), 400
        if not advisor or len(advisor) > 120:
            return jsonify(ok=False, error="请填写所属导师（必填，仅作内部统计）。"), 400

        row = TeamAdminApplication(
            user_id=current_user.id,
            requested_team_name=team_name,
            college=college,
            advisor=advisor,
            contact_qq=contact_qq[:40] or None,
            status="pending",
        )
        db.session.add(row)
        LogManager.add_log(
            current_user._get_current_object(),
            action="team_admin_upgrade_request",
            status="info",
            message=f"普通用户申请升级为团队管理员：{team_name}",
            visible_to_admin=False,
            commit=False,
        )
        db.session.commit()
        _notify_system_admin_async(
            current_app._get_current_object(),
            username=current_user.username,
            requested_team_name=row.requested_team_name,
            college=row.college,
            advisor=row.advisor,
            contact_qq=row.contact_qq or "",
            review_url=url_for("admin_team_applications", _external=True),
        )
        return jsonify(ok=True, message="升级申请已提交，审核通过后你的账号将直接升级为团队管理员。")
