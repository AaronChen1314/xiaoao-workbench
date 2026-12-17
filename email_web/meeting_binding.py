"""Explicit changes of ownership for scoped Tencent Meeting OAuth accounts."""
from datetime import datetime
from flask import abort, flash, redirect, render_template, request, url_for, current_app
from itsdangerous import URLSafeTimedSerializer, BadSignature
from werkzeug.exceptions import Conflict
from flask_login import current_user, login_required
from sqlalchemy import and_, or_


def previously_detached(kind, owner):
    from models import MeetingCredential
    return MeetingCredential.query.filter_by(scope_type=kind + "_history", scope_id=owner).first() is not None


def blocked_reason(cred):
    from models import MeetingBooking as B, MeetingChange
    # An active provider call must finish before retiring its credential.
    if B.query.filter(B.credential_id == cred.id, B.claim_token.isnot(None),
                      B.status.in_(("creating","cancelling","updating","reconciling"))).first():
        return "原账号正在执行远端操作，请在本次调用结束后重试。"
    if MeetingChange.query.join(B, B.id == MeetingChange.booking_id).filter(
            B.credential_id == cred.id, MeetingChange.status == "processing").first():
        return "会议变更正在执行，请稍后重试。"
    return ""


def binding_info(cred):
    from models import Team, User, db, MeetingBooking
    owner = db.session.get(Team if cred.scope_type == "team" else User, cred.scope_id)
    name = (owner.name if cred.scope_type == "team" else owner.display_name or owner.username) if owner else "原归属已不存在"
    return dict(id=cred.id, label=cred.account_label or "腾讯会议账号", owner=name,
                kind=cred.scope_type, owner_id=cred.scope_id, version=cred.updated_at.isoformat(),
                count=MeetingBooking.query.filter_by(credential_id=cred.id).count(), blocked=blocked_reason(cred))


def personal_rows(uid):
    from models import MeetingCredential as C
    return C.query.filter(C.scope_type == "user", C.scope_id == uid, C.provider_mode == "tmeet_oauth",
                          or_(C.open_id.isnot(None), C.encrypted_cli_config.isnot(None))).order_by(C.id).all()


def consent_key(c, team):
    import hashlib
    # A monitor heartbeat changes updated_at even when the bound identity is unchanged.
    identity = c.open_id or c.encrypted_cli_config or ""
    return [c.scope_id, c.id, hashlib.sha256(identity.encode()).hexdigest(), team.id,
            team.primary_admin_id, team.name, team.backup_admin_id]


def consent_signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt="meeting-binding-choice-v1")


def join_choice(target, team, data):
    from meeting_scope import usable
    rows = personal_rows(target.id)
    if not rows:
        if data.get("binding_token"):
            raise Conflict("个人绑定已变更，请刷新后重新确认。")
        return None, None
    c = rows[0]
    key = consent_key(c, team)
    action = data.get("binding_choice")
    try:
        valid = consent_signer().loads(data.get("binding_token") or "", max_age=600) == key
    except (BadSignature, TypeError):
        valid = False
    if not valid or action not in ("keep", "unbind", "transfer"):
        return None, dict(token=consent_signer().dumps(key), team=team.name,
                          label=c.account_label or "个人腾讯会议账号",
                          blocked=blocked_reason(c) if len(rows) == 1 else "存在多条绑定，请先保留，稍后逐项处理。",
                          transferable=bool(usable(c) and c.encrypted_cli_config and len(rows) == 1))
    if action != "keep" and (len(rows) != 1 or blocked_reason(c)):
        raise Conflict("个人账号有未完成会议或多个绑定，请先保留，入队后在个人中心处理。")
    return {"key": key, "action": action}, None


def register_binding_routes(app, api):
    from models import MeetingCredential as C, Team, LogManager, db
    from meeting_scope import active_team, can_manage_team, usable, teams_for
    import meeting_auth as auth

    @app.before_request
    def guard_team_archive():
        if request.endpoint != "archive_team" or request.method != "POST" or not current_user.is_authenticated:
            return
        if request.form.get("confirmed") != "yes":
            return
        auth._lock_account_binding()
        team = Team.query.filter_by(id=request.view_args["team_id"], status="active").with_for_update().first()
        if not team or not (current_user.is_system_admin or
                            (current_user.is_admin and current_user.id == team.primary_admin_id)):
            return
        if C.query.filter(C.scope_type == "team", C.scope_id == team.id,
                          or_(C.open_id.isnot(None), C.encrypted_cli_config.isnot(None))).first():
            abort(409, description="团队仍绑定会议账号。请先处理未结束会议，由系统管理员在会议总览解绑后再解散。")


    @app.context_processor
    def transferable_accounts():
        if request.endpoint not in ("meeting_team_account", "account") or not current_user.is_authenticated:
            return {}
        if request.endpoint == "account":
            rows = personal_rows(current_user.id)
            choices = teams_for(current_user).all() if rows and not current_user.is_system_admin else []
            return {"own_bindings": [dict(binding_info(c), transferable=bool(usable(c) and c.encrypted_cli_config),
                     targets=[(t.name, consent_signer().dumps(consent_key(c, t))) for t in choices]) for c in rows]}
        team = active_team(current_user)
        if not can_manage_team(current_user, team) or current_user.id != team.primary_admin_id:
            return {}
        items = []
        for cred in personal_rows(current_user.id):
            info = binding_info(cred)
            if not usable(cred) or not cred.encrypted_cli_config:
                info["blocked"] = "个人授权不可用，请联系系统管理员核对后解绑。"
            items.append(info)
        return {"personal_bindings": items}


    def locked_binding(cid, *, joining=False):
        if not 0 < cid <= 2147483647 or (not joining and request.form.get("confirm") != "yes"):
            abort(400, description="请先确认账号变更。")
        auth._lock_account_binding()
        api["_lock_meeting_schedule"](cid)
        c = C.query.populate_existing().filter_by(id=cid, provider_mode="tmeet_oauth").with_for_update().first()
        if not c or c.scope_type not in ("user", "team") or not (c.open_id or c.encrypted_cli_config):
            abort(409, description="绑定已变更，请刷新。")
        if not joining and c.updated_at.isoformat() != request.form.get("version"):
            abort(409, description="账号状态已更新，请刷新核对。")
        return c

    def detach(c, action, target=None):
        reason = blocked_reason(c)
        if reason:
            abort(409, description=reason)
        kind, owner = c.scope_type, c.scope_id
        was_default = c.is_default
        # Keep the original foreign key on historical bookings. No active scope
        # can resolve this row or reuse its old credential directory.
        from models import MeetingCredentialGrant
        MeetingCredentialGrant.query.filter_by(credential_id=c.id).delete(synchronize_session=False)
        c.scope_type = kind + "_history"
        c.is_enabled = c.is_default = False
        c.auth_status = "unbound"
        c.open_id = c.encrypted_cli_config = None
        c.encrypted_secret_id = c.encrypted_secret_key = None
        db.session.flush()
        if was_default:
            replacement = C.query.filter_by(scope_type=kind, scope_id=owner, is_enabled=True).order_by(
                C.is_default.desc(), C.id).with_for_update().first()
            if replacement:
                replacement.is_default = True
        LogManager.add_log(current_user._get_current_object(), action=action, module="meeting", status="success",
                           message=f"原绑定 #{c.id}，归属 {kind} #{owner}" + (f"，转入团队 #{target}" if target else "，已解除站内绑定"),
                           commit=False)


    @app.post("/meeting/team/account/reuse/<int:cid>")
    @login_required
    def reuse_meeting_binding(cid):
        team = active_team(current_user)
        if not can_manage_team(current_user, team) or team.primary_admin_id != current_user.id:
            abort(403)
        if request.form.get("team_id", type=int) != team.id:
            abort(409)
        c = locked_binding(cid)
        if c.scope_type != "user" or c.scope_id != current_user.id:
            abort(403)
        team = Team.query.populate_existing().filter_by(id=team.id, status="active",
                    primary_admin_id=current_user.id).with_for_update().first()
        if not team:
            abort(409)
        new = transfer(c, team)
        db.session.commit()
        flash("个人账号已转入团队，历史会议未共享。请按需为成员授权。", "success")
        return redirect(url_for("meeting_team_account", credential_id=new.id))

    def transfer(c, team):
        if not usable(c) or not c.encrypted_cli_config:
            abort(409, description="团队或授权状态已变化，请刷新核对。")
        try:
            oid = auth._archived_open_id(c)
            valid = oid and (not c.open_id or oid == c.open_id)
            platform = auth._config_dir() / "config.json"
            if platform.is_file() and auth._active_open_id(platform.read_bytes()) == oid:
                valid = False
        except Exception:
            valid = False
        if valid:
            try:
                legacy = C.query.filter(C.id != c.id, C.open_id.is_(None), C.encrypted_cli_config.isnot(None))
                valid = not any(auth._archived_open_id(other) == oid for other in legacy)
            except Exception:
                valid = False
        if not valid or C.query.filter(C.id != c.id, C.open_id == oid).first():
            abort(409, description="无法确认原账号身份，已保留原绑定。")
        if blocked_reason(c):
            abort(409, description="原账号正在执行操作，请稍后重试。")
        try:
            checked = auth.check_credential_cli(c)
        except Exception:
            checked = {}
        if checked.get("status") != "authenticated":
            abort(409, description="原授权校验未通过，未改变绑定。请联系系统管理员核对。")
        default = not C.query.filter_by(scope_type="team", scope_id=team.id, is_enabled=True, is_default=True).first()
        new = C(scope_type="team", scope_id=team.id, open_id=oid, provider_mode="tmeet_oauth",
                encrypted_cli_config=c.encrypted_cli_config, account_label=c.account_label,
                auth_status=c.auth_status, is_enabled=True, is_default=default,
                last_checked_at=c.last_checked_at, last_success_at=c.last_success_at,
                consecutive_failures=c.consecutive_failures, rate_limited_until=c.rate_limited_until)
        cfg, data = auth.credential_dirs(c.id)
        if (cfg / "config.json").is_file():
            if auth._active_open_id((cfg / "config.json").read_bytes()) != oid or not (data / (oid + ".enc")).is_file():
                abort(409, description="本地授权身份不一致，已保留个人绑定。")
            new.set_cli_config(auth._pack_scoped_cli(cfg, data, oid))
        detach(c, "meeting_account_reuse", team.id)
        db.session.add(new)
        db.session.flush()
        try:
            checked = auth.check_credential_cli(new)
        except Exception:
            checked = {}
        if checked.get("status") != "authenticated":
            db.session.rollback()
            abort(409, description="团队授权校验未通过，已保留原绑定。")
        return new

    def resolve_choice(target, team, choice):
        if not choice or choice["action"] == "keep":
            return
        key = choice["key"]
        c = locked_binding(key[1], joining=True)
        if c.scope_type != "user" or c.scope_id != target.id or consent_key(c, team) != key:
            raise Conflict("个人账号或团队归属已变化，请由本人重新确认。")
        if choice["action"] == "unbind":
            detach(c, "meeting_personal_unbind")
        elif choice["action"] == "transfer":
            transfer(c, team)
        else:
            raise Conflict("未确认账号处理方式。")

    app.extensions["meeting_join_choice"] = resolve_choice

    @app.post("/account/meeting-binding/<int:cid>")
    @login_required
    def own_meeting_binding(cid):
        if not current_user.is_active:
            abort(403)
        c = locked_binding(cid)
        if c.scope_type != "user" or c.scope_id != current_user.id:
            abort(403)
        action = request.form.get("choice")
        if action == "unbind":
            detach(c, "meeting_personal_unbind")
            flash("个人绑定已解除。原会议记录已保留。", "success")
        else:
            try:
                key = consent_signer().loads(action or "", max_age=600)
            except (BadSignature, TypeError):
                abort(409, description="确认已过期，请刷新后重新选择。")
            team = Team.query.populate_existing().filter_by(id=key[3], status="active").with_for_update().first()
            if current_user.is_system_admin or not team or not teams_for(current_user).filter_by(id=team.id).first() or key != consent_key(c, team):
                abort(403)
            transfer(c, team)
            flash("个人腾讯会议账号已转入所选团队。成员使用权限由团队管理员分配。", "success")
        db.session.commit()
        return redirect(url_for("account"))
