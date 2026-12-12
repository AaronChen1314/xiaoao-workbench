"""Enrollment for new legacy team administrators, using the private site."""
from datetime import datetime, timedelta
import hashlib
import secrets
from urllib.parse import urlsplit
from uuid import uuid4

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required, logout_user
from itsdangerous import BadSignature, URLSafeSerializer, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError, OperationalError

LIFETIME = timedelta(hours=24)


def private_origin(app):
    value = app.config.get("PRIVATE_WORKBENCH_ORIGIN", "").rstrip("/")
    try:
        parts = urlsplit(value)
        if (parts.scheme == "https" or parts.scheme == "http" and parts.hostname in {"127.0.0.1", "localhost", "::1"}) and (
            parts.hostname and not any((parts.path, parts.query, parts.fragment, parts.username, parts.password))
        ):
            return value
    except ValueError:
        pass
    return None


def invitations_enabled(app):
    return False


def register(app, limiter):
    from models import LogManager, Team, TeamAdminInvite, User, db

    def serializer(purpose, timed=False):
        kind = URLSafeTimedSerializer if timed else URLSafeSerializer
        return kind(app.secret_key, salt=f"team-admin-{purpose}-v1")

    def invite_token(row):
        return serializer("invitation").dumps([row.id, row.nonce])

    def audit(actor, action, row, before, after):
        LogManager.add_log(actor, action=action, status="success", visible_to_admin=False, commit=False,
            message=f"邀请 {row.id}；账号 {row.username}；范围 独立管理的团队；{before} → {after}")

    def private_page(template, status=200, **values):
        response = app.make_response((render_template(template, **values), status))
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.route("/admin/members/administrator-invitations", methods=["GET", "POST"])
    @login_required
    @limiter.limit("20 per minute")
    def team_admin_invitations():
        if not invitations_enabled(app):
            abort(404)
        if not current_user.is_system_admin:
            abort(403)
        now = datetime.utcnow()
        actor = current_user._get_current_object()
        preview = None
        if request.method == "POST":
            # Also serialize these writes if the legacy organization view is disabled.
            if not app.config.get("MEMBER_ORGANIZATION_ENABLED", True):
                abort(409, description="请先启用成员组织管理。")
            action = request.form.get("action")
            if action == "preview":
                username = (request.form.get("username") or "").strip()
                name = (request.form.get("display_name") or "").strip()
                team_name = (request.form.get("team_name") or name or username).strip()
                if not 1 <= len(username) <= 80 or len(name) > 120 or len(team_name) > 120 or not username.isprintable():
                    abort(400)
                if User.query.filter_by(username=username).first():
                    flash("此账号已经存在，请从成员详情核对角色及所属团队。", "warning")
                else:
                    preview = {"username": username, "display_name": name, "team_name": team_name, "token": serializer("preview", timed=True).dumps(
                        [actor.get_id(), username, name, team_name])}
            elif action == "create":
                try:
                    account, username, name, team_name = serializer("preview", timed=True).loads(request.form.get("preview_token", ""), max_age=300)
                    if account != actor.get_id():
                        raise BadSignature("actor changed")
                except (BadSignature, ValueError):
                    abort(409, description="预览已过期，请重新预览。")
                if User.query.filter_by(username=username).first():
                    abort(409, description="账号已存在，请重新核对。")
                existing = TeamAdminInvite.query.filter_by(username=username, accepted_at=None, revoked_at=None
                    ).filter(TeamAdminInvite.expires_at > now).with_for_update().first()
                if existing:
                    abort(409, description="已有待接受邀请。请在列表中复制、重发或撤销。")
                row = TeamAdminInvite(id=uuid4().hex, username=username, display_name=name or None, team_name=team_name,
                    nonce=secrets.token_urlsafe(32), created_by=actor.id, created_at=now, expires_at=now + LIFETIME)
                db.session.add(row)
                audit(actor, "team_admin_invite_created", row, "未邀请", "待接受")
                db.session.commit()
                return redirect(url_for("team_admin_invitations"))
            elif action in {"resend", "revoke"}:
                row = TeamAdminInvite.query.filter_by(id=request.form.get("invite_id")).with_for_update().first_or_404()
                before = row.status_at(now)
                if before not in {"pending", "expired"} or action == "revoke" and before != "pending":
                    abort(409, description="邀请状态已变化，请刷新列表。")
                if action == "revoke":
                    row.revoked_at = now
                    audit(actor, "team_admin_invite_revoked", row, before, "revoked")
                else:
                    if User.query.filter_by(username=row.username).first() or TeamAdminInvite.query.filter(
                        TeamAdminInvite.username == row.username, TeamAdminInvite.id != row.id,
                        TeamAdminInvite.accepted_at.is_(None), TeamAdminInvite.revoked_at.is_(None),
                        TeamAdminInvite.expires_at > now
                    ).first():
                        abort(409, description="该账号已有有效邀请或已注册，请刷新核对。")
                    row.nonce, row.expires_at = secrets.token_urlsafe(32), now + LIFETIME
                    audit(actor, "team_admin_invite_reissued", row, before, "pending")
                db.session.commit()
                return redirect(url_for("team_admin_invitations"))
            else:
                abort(400)
        rows = TeamAdminInvite.query.order_by(TeamAdminInvite.created_at.desc(), TeamAdminInvite.id).limit(100).all()
        base = private_origin(app) + url_for("team_admin_accept")
        links = {row.id: base + "#token=" + invite_token(row) for row in rows if row.status_at(now) == "pending"}
        return private_page("team_admin_invitations.html", rows=rows, now=now, links=links, preview=preview)

    @app.route("/activate/team-admin", methods=["GET", "POST"])
    @limiter.limit("10 per minute")
    def team_admin_accept():
        if not invitations_enabled(app):
            abort(404)
        error = retry_token = username = None
        if request.method == "POST":
            password = request.form.get("password", "")
            token = request.form.get("token", "")
            try:
                if not 1 <= len(token) <= 256:
                    raise BadSignature("invalid invitation")
                invite_id, nonce = serializer("invitation").loads(token)
                row = TeamAdminInvite.query.filter_by(id=invite_id).with_for_update().first()
                now = datetime.utcnow()
                if not row or row.status_at(now) != "pending" or not secrets.compare_digest(nonce, row.nonce):
                    raise BadSignature("invitation unavailable")
                if request.form.get("username", "").strip() != row.username or User.query.filter_by(username=row.username).first():
                    raise BadSignature("identity does not match")
                if not 12 <= len(password) <= 128 or password != request.form.get("confirm_password"):
                    error = "密码请使用 12～128 个字符，两次输入须一致。"
                    retry_token, username = token, row.username
                else:
                    user = User(username=row.username, display_name=row.display_name, role="admin")
                    user.set_password(password)
                    db.session.add(user)
                    db.session.flush()
                    team = Team(name=row.team_name or row.display_name or row.username, primary_admin_id=user.id)
                    db.session.add(team)
                    db.session.flush()
                    user.team_id = team.id
                    row.accepted_at, row.accepted_by = now, user.id
                    audit(user, "team_admin_invite_accepted", row, "未注册", "团队管理员")
                    db.session.commit()
                    logout_user()
                    flash("管理员账号已启用，请登录并查看接管清单。", "success")
                    return redirect(url_for("login", next=url_for("module_members")))
            except (BadSignature, ValueError, TypeError, IntegrityError):
                error = "邀请已失效或账号不匹配，请联系发出邀请的系统管理员。"
            db.session.rollback()
        return private_page("team_admin_accept.html", 400 if error else 200,
            error=error, retry_token=retry_token, username=username)

    @app.route("/admin/members/team-handoff", methods=["GET", "POST"])
    @login_required
    @limiter.limit("20 per minute")
    def team_handoff():
        if not app.config.get("TEAM_HANDOFF_ENABLED") or not private_origin(app):
            abort(404)
        if not current_user.is_system_admin:
            abort(403)
        from models import EmailConfig, MeetingAccess, MeetingBooking, MeetingContact
        from member_organization import invalidate_qq_team_context
        writes_enabled = app.config.get("TEAM_HANDOFF_WRITES_ENABLED", True)
        now = datetime.utcnow()
        preview = None
        if request.method == "POST":
            action = request.form.get("action")
            if action == "apply" and not writes_enabled:
                abort(409, description="团队交接已暂停，当前只能查看和预览。")
            if action == "apply" and db.engine.dialect.name == "postgresql":
                from sqlalchemy import text
                if not db.session.execute(text("SELECT pg_try_advisory_xact_lock(9127341)")).scalar_one():
                    abort(409, description="会议或通讯录正在更新，请稍后重新预览。")
            team_id = request.form.get("team_id", type=int)
            team = Team.query.filter_by(id=team_id, status="active").with_for_update().first()
            primary_id = request.form.get("primary_admin_id", type=int)
            backup_id = request.form.get("backup_admin_id", type=int) or None
            primary = db.session.get(User, primary_id) if primary_id else None
            backup = db.session.get(User, backup_id) if backup_id else None
            def eligible(candidate):
                return candidate and candidate.is_active and not candidate.is_system_admin and (
                    (candidate.role == "admin" and candidate.team_id in (None, team.id))
                    or (candidate.role == "user" and candidate.team_id == team.id))

            if not team or not eligible(primary):
                abort(400, description="请选择有效的主管理员。")
            if backup_id and (not eligible(backup) or backup.id == primary.id):
                abort(400, description="请选择有效且不同的备用管理员。")
            if Team.query.filter(Team.id != team.id, Team.status == "active",
                    db.or_(Team.primary_admin_id.in_([primary.id, backup_id]),
                           Team.backup_admin_id.in_([primary.id, backup_id]))).first():
                abort(409, description="候选人已管理其他团队，请先完成该团队交接。")
            if any(candidate.needs_password_setup for candidate in (primary, backup) if candidate):
                abort(409, description="请让候选人先设置密码。")
            if team.primary_admin_id and User.query.filter(
                User.role == "user", User.parent_admin_id == team.primary_admin_id,
                User.team_id.is_distinct_from(team.id),
            ).first():
                abort(409, description="存在尚未关联到团队的成员，请先核对成员归属。")
            member_query = User.query.filter(User.team_id == team.id, User.role == "user")
            member_ids = [member_id for (member_id,) in member_query.with_entities(User.id).order_by(User.id)]
            impact = {
                "members": len(member_ids),
                "mailboxes": EmailConfig.query.filter_by(owner_admin_id=team.primary_admin_id).count(),
                "contacts": MeetingContact.query.filter_by(scope_admin_id=team.primary_admin_id).count(),
                "future_meetings": MeetingBooking.query.filter(
                    MeetingBooking.user_id.in_(member_ids), MeetingBooking.start_time >= now,
                    MeetingBooking.status == "confirmed").count(),
                "meeting_followups": MeetingBooking.query.filter(
                    MeetingBooking.user_id.in_(member_ids), MeetingBooking.status.in_(
                        ["pending", "creating", "remote_unknown", "cancel_failed", "update_failed"]
                    )).count(),
            }
            promotions = [candidate.id for candidate in (primary, backup) if candidate and candidate.role == "user"]
            membership = hashlib.sha256(",".join(map(str, member_ids)).encode()).hexdigest()
            current = [team.primary_admin_id, team.backup_admin_id, team.updated_at.isoformat(), impact, promotions, membership]
            actor = hashlib.sha256(current_user.get_id().encode()).hexdigest()
            removed = sorted({value for value in current[:2] if value} - {primary.id, backup_id})
            if [primary.id, backup_id] == current[:2]:
                abort(409, description="团队管理员没有变化。")
            if action == "preview":
                token = serializer("handoff-preview", timed=True).dumps(
                    [actor, team.id, primary.id, backup_id, current])
                preview = {"team": team, "primary": primary, "backup": backup, "token": token,
                    "impact": impact, "promotions": promotions,
                    "removed": User.query.filter(User.id.in_(removed)).order_by(User.username).all()}
            elif action == "apply":
                try:
                    actor_id, token_team, token_primary, token_backup, token_state = serializer("handoff-preview", timed=True).loads(
                        request.form.get("preview_token", ""), max_age=300)
                    if actor_id != actor or current != token_state or (
                        token_team, token_primary, token_backup) != (team.id, primary.id, backup_id):
                        raise BadSignature("handoff state changed")
                except (BadSignature, ValueError):
                    abort(409, description="交接预览已失效，请重新预览。")
                old_primary = team.primary_admin_id
                if removed:
                    User.query.filter(User.id.in_(removed)).update({
                        User.session_revision: db.func.coalesce(User.session_revision, 0) + 1,
                    }, synchronize_session=False)
                team.primary_admin_id, team.backup_admin_id, team.updated_at = primary.id, backup.id if backup else None, now
                member_query.update(
                    {"parent_admin_id": primary.id}, synchronize_session=False)
                for candidate in (primary, backup):
                    if candidate is None:
                        continue
                    candidate.team_id = team.id
                    if candidate.id in promotions:
                        candidate.role = "admin"
                        candidate.parent_admin_id = None
                        candidate.session_revision = (candidate.session_revision or 0) + 1
                db.session.flush()
                demoted = []
                for former in User.query.filter(User.id.in_(removed)).populate_existing().all():
                    if Team.active_for_admin(former.id).first():
                        continue
                    former.role = "user"
                    former.team_id = team.id
                    former.parent_admin_id = primary.id
                    access = MeetingAccess.query.filter_by(user_id=former.id).first()
                    if access is None:
                        access = MeetingAccess(user_id=former.id)
                        db.session.add(access)
                    access.enabled, access.granted_by_id = True, current_user.id
                    demoted.append(former.id)
                if old_primary is not None:
                    mailboxes = EmailConfig.query.filter_by(owner_admin_id=old_primary).all()
                    if removed and mailboxes:
                        from models import user_email_permissions
                        mailbox_ids = [mailbox.id for mailbox in mailboxes]
                        db.session.execute(user_email_permissions.delete().where(
                            user_email_permissions.c.user_id.in_(removed),
                            user_email_permissions.c.email_id.in_(mailbox_ids)))
                if old_primary is not None and old_primary != primary.id:
                    for mailbox in mailboxes:
                        mailbox.owner_admin_id = primary.id
                    MeetingContact.query.filter_by(scope_admin_id=old_primary).update(
                        {"scope_admin_id": primary.id}, synchronize_session=False)
                affected = set(promotions) | set(removed)
                if old_primary != primary.id:
                    affected.update(member_ids)
                if affected:
                    try:
                        invalidate_qq_team_context(sorted(affected))
                    except OperationalError as exc:
                        db.session.rollback()
                        sqlstate = getattr(exc.orig, 'sqlstate', None) or getattr(exc.orig, 'pgcode', None)
                        if sqlstate != '55P03':
                            raise
                        abort(409, description="QQ 资料正在更新，交接未保存，请稍后重新预览。")
                LogManager.add_log(current_user._get_current_object(), action="team_handoff", status="success",
                    visible_to_admin=False, commit=False,
                    message=f"团队 #{team.id} 交接；主管理员 {old_primary}→{primary.id}；备用管理员 {current[1]}→{backup_id}；提升 {promotions}；降级 {demoted}；原成员 {impact['members']} 人；已失效会话的账号 {sorted(set(removed) | set(promotions))}")
                db.session.commit()
                try:
                    import app as appmod
                    appmod._summary_cache.clear()
                except Exception:
                    pass
                flash("团队管理员已更新。", "success")
                return redirect(url_for("team_handoff"))
            else:
                abort(400)
        from sqlalchemy.orm import joinedload
        teams = Team.query.order_by(Team.name, Team.id).all()
        admins = User.query.options(joinedload(User.team)).filter(User.is_active_flag.is_(True), User.password_hash.isnot(None), db.or_(
            User.role == "admin", (User.role == "user") & User.team_id.isnot(None),
        )).order_by(User.username).all()
        return private_page("team_handoff.html", teams=teams, admins=admins, preview=preview,
            writes_enabled=writes_enabled)

    @app.post("/admin/members/administrator-onboarding")
    @login_required
    def team_admin_onboarding_seen():
        if not invitations_enabled(app):
            abort(404)
        if not current_user.is_admin or current_user.is_system_admin:
            abort(403)
        TeamAdminInvite.query.filter_by(accepted_by=current_user.id, onboarding_seen_at=None).update(
            {"onboarding_seen_at": datetime.utcnow()})
        db.session.commit()
        return redirect(url_for("module_members"))
