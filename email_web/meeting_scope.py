"""Resolve active team, concrete meeting account, and booking visibility."""
from flask import has_request_context, session
from sqlalchemy import false, or_


def backup_only_admin_ids(active_teams=None):
    from models import Team
    teams = list(active_teams) if active_teams is not None else Team.query.filter_by(status="active").all()
    primary_ids = {t.primary_admin_id for t in teams if t.primary_admin_id}
    backup_ids = {t.backup_admin_id for t in teams if t.backup_admin_id}
    return backup_ids - primary_ids


def canonical_team_owners(admins, *, active_teams=None):
    excluded = backup_only_admin_ids(active_teams)
    if not excluded:
        return list(admins)
    return [admin for admin in admins if admin.id not in excluded]


def teams_for(user):
    from models import Team, TeamMembership
    if not user.is_active:
        return Team.query.filter(false())
    if user.is_system_admin:
        return Team.query.filter_by(status="active")
    base = user.effective_team
    memberships = TeamMembership.query.with_entities(TeamMembership.team_id).filter_by(user_id=user.id)
    return Team.query.filter(Team.status == "active", or_(
        Team.id == (base.id if base else None), Team.primary_admin_id == user.id,
        Team.backup_admin_id == user.id, Team.id.in_(memberships),
    ))


def active_team(user):
    if has_request_context() and session.get("meeting_team_user_id") == user.id:
        team = teams_for(user).filter_by(id=session.get("meeting_team_id")).first()
        if team:
            return team
    base = user.effective_team
    return base if base and base.status == "active" else None


def can_manage_team(user, team):
    return bool(team and user.is_active and (user.is_system_admin or (user.is_admin and user.id in team.admin_ids())))


def team_users(team):
    from models import TeamMembership, User, db
    admins = team.admin_ids()
    memberships = TeamMembership.query.with_entities(TeamMembership.user_id).filter_by(team_id=team.id)
    return User.query.filter(or_(User.team_id == team.id, User.id.in_(admins),
        User.id.in_(memberships), db.and_(User.team_id.is_(None), User.parent_admin_id == team.primary_admin_id,
                                        User.parent_admin_id.isnot(None))))


def additional_membership(user, team):
    from models import TeamMembership, db
    if team and team != user.effective_team:
        return db.session.get(TeamMembership, (team.id, user.id))
    return None


def selected_membership(user):
    if has_request_context() and session.get("meeting_team_user_id") == user.id:
        return additional_membership(user, active_team(user))
    return None


def team_permission(user, team, key):
    from permissions_catalog import parse_invite_permissions_json, user_permission_map
    if team == user.effective_team:
        return bool(user_permission_map(user, primary_only=True).get(key))
    membership = additional_membership(user, team)
    return bool(membership and key in parse_invite_permissions_json(membership.permissions_json)["permissions"])


def team_credentials(team, *, include_disabled=False):
    from models import MeetingCredential
    if team is None:
        return []
    query = MeetingCredential.query.filter_by(scope_type="team", scope_id=team.id)
    if not include_disabled:
        query = query.filter(MeetingCredential.is_enabled.is_(True))
    return query.order_by(MeetingCredential.is_default.desc(), MeetingCredential.id.asc()).all()


def active_credential_for(user, credential_id=None):
    from models import MeetingCredential, MeetingCredentialGrant, db
    if not user or not user.is_active:
        return None
    team = active_team(user)
    if team:
        creds = team_credentials(team, include_disabled=True)
        enabled = [c for c in creds if c.is_enabled is not False]
        if not enabled:
            return None
        chosen_id = credential_id
        if chosen_id is None and has_request_context():
            if session.get("meeting_credential_user_id") == user.id and session.get("meeting_credential_team_id") == team.id:
                chosen_id = session.get("meeting_credential_id")
        if chosen_id is not None:
            try:
                target_id = int(chosen_id)
            except (TypeError, ValueError):
                target_id = None
            if target_id:
                for cand in enabled:
                    if cand.id == target_id and (can_manage_team(user, team) or resource_granted(user, cand)):
                        return cand
        if can_manage_team(user, team):
            return enabled[0]
        granted_ids = {
            cid for (cid,) in db.session.query(MeetingCredentialGrant.credential_id).filter(
                MeetingCredentialGrant.user_id == user.id,
                MeetingCredentialGrant.credential_id.in_([c.id for c in enabled]),
            ).all()
        }
        for cand in enabled:
            if cand.id in granted_ids:
                return cand
        return enabled[0]
    if user.is_independent_user:
        return (
            MeetingCredential.query.filter_by(scope_type="user", scope_id=user.id)
            .filter(MeetingCredential.is_enabled.is_(True))
            .order_by(MeetingCredential.is_default.desc(), MeetingCredential.id.asc())
            .first()
        )
    return None


def credential_for(user):
    return active_credential_for(user)


def usable(credential):
    return bool(
        credential
        and (credential.is_enabled is not False)
        and credential.provider_mode == "tmeet_oauth"
        and credential.auth_status == "authenticated"
    )


def resource_granted(user, credential):
    from models import MeetingCredentialGrant, Team, db
    if credential is None:
        return False
    if credential.scope_type == "user":
        return credential.scope_id == user.id
    if credential.scope_type != "team":
        return False
    team = teams_for(user).filter_by(id=credential.scope_id).first()
    if not team:
        return False
    if can_manage_team(user, team):
        return True
    return db.session.get(MeetingCredentialGrant, (credential.id, user.id)) is not None


def can_book_with(user, credential):
    if not user or not user.is_active or not usable(credential) or not resource_granted(user, credential):
        return False
    if credential.scope_type == "user":
        return user.is_independent_user
    team = teams_for(user).filter_by(id=credential.scope_id).first()
    return bool(team and (can_manage_team(user, team) or team_permission(user, team, "meeting.book.use")))


def settings_id(credential):
    # Team IDs are positive. Negative keys reserve a settings row per team
    # while retaining the historical platform settings at key 1.
    return -credential.scope_id if credential and credential.scope_type == "team" else 1


def team_booking_scope(query, user, *, include_all_team_credentials=False):
    from models import MeetingBooking
    if include_all_team_credentials:
        team = active_team(user)
        if team:
            cred_ids = [c.id for c in team_credentials(team, include_disabled=True)]
            if cred_ids:
                return query.filter(MeetingBooking.credential_id.in_(cred_ids))
            return query.filter(false())
    return booking_scope(query, user)


def booking_scope(query, user):
    from models import MeetingBooking
    cred = credential_for(user)
    if cred:
        return query.filter(MeetingBooking.credential_id == cred.id)
    if active_team(user) or user.is_independent_user:
        return query.filter(false())
    if user.is_system_admin:
        return query.filter(MeetingBooking.credential_id.is_(None))
    return query.filter(MeetingBooking.credential_id.is_(None), MeetingBooking.user_id == user.id)


def matches_booking(user, booking, *, allow_team_credentials=False):
    from models import MeetingBooking
    if not booking:
        return False
    return bool(team_booking_scope(
        MeetingBooking.query.filter_by(id=booking.id), user,
        include_all_team_credentials=allow_team_credentials,
    ).with_entities(MeetingBooking.id).first())


def availability(user, *, for_booking=False):
    team = active_team(user)
    if not team:
        owner = user if user.is_admin and not user.is_system_admin else user.parent_admin
        if owner and not user.effective_team:
            name = owner.display_name or owner.username
            return ("team_unbound", f"当前所属团队『{name}』尚未绑定腾讯会议账号，请联系团队管理员『{name}』绑定团队的腾讯会议专业版账号。")
        return None
    creds = team_credentials(team, include_disabled=True)
    cred = credential_for(user)
    admin = team.primary_admin
    contact = (admin.display_name or admin.username) if admin else "系统管理员"
    if not creds:
        return ("team_unbound", f"当前所属团队『{team.name}』尚未绑定腾讯会议账号，请联系团队管理员『{contact}』绑定团队的腾讯会议专业版账号。")
    if cred is None:
        return ("account_disabled", f"团队『{team.name}』当前的腾讯会议账号已停用，请联系团队管理员『{contact}』启用或切换账号。")
    if cred.provider_mode == "openapi" or cred.auth_status in {"unconfigured", "idle"}:
        return ("team_unbound", f"当前所属团队『{team.name}』尚未绑定腾讯会议账号，请联系团队管理员『{contact}』绑定团队的腾讯会议专业版账号。")
    if not usable(cred):
        return ("authorization_expired", f"团队『{team.name}』的腾讯会议账号授权不可用，请联系团队管理员『{contact}』重新授权。")
    if not resource_granted(user, cred):
        return ("account_not_granted", f"你尚未获得团队『{team.name}』腾讯会议账号使用权限，请联系团队管理员『{contact}』分配。")
    if for_booking and not can_manage_team(user, team) and not team_permission(user, team, "meeting.book.use"):
        return ("booking_forbidden", f"你尚未获得团队『{team.name}』的会议预约权限，请联系团队管理员『{contact}』开启。")
    return None


def scoped_provider(credential, *, timeout=None):
    from meeting_auth import _restore_scope_cli_state, credential_env, scope_env
    from meeting_provider import TencentMeetingProvider, MeetingProviderError
    if not usable(credential):
        raise MeetingProviderError("AUTH_EXPIRED", "原预约账号授权不可用")
    if credential.provider_mode != "tmeet_oauth":
        raise MeetingProviderError("OPENAPI_MODE", "企业 OpenAPI 模式需在服务端直连适配")
    try:
        _restore_scope_cli_state(credential.scope_type, credential.scope_id, credential_id=credential.id)
        env = credential_env(credential.id) if getattr(credential, "id", None) else scope_env(credential.scope_type, credential.scope_id)
    except (ValueError, OSError) as exc:
        raise MeetingProviderError("AUTH_STORAGE_ERROR", "团队账号授权文件不可用，请重新授权") from exc
    options = {"timeout": timeout} if timeout is not None else {}
    return TencentMeetingProvider(env=env, **options)
