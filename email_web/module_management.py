"""Business management views over the existing users and permission tables."""
from datetime import datetime
import hashlib
import json

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload


def add_member(api):
    """One transaction for account, team, mailbox grants and optional booking."""
    if not current_user.is_admin:
        abort(403)
    form = request.form
    if any(form.get(field) for field in ('role', 'is_admin', 'is_system_admin')):
        abort(403, description='此操作不能修改角色。')
    extras = ('member_booking_access', 'member_auth_access')
    if 'member_auth_access' in form and not current_user.is_system_admin:
        abort(403, description='账号重新授权权限仅由系统管理员调整。')
    flags = {}
    for field in extras:
        value = form.get(field, '0')
        if value not in {'0', '1'}:
            abort(400, description='业务权限选项无效。')
        flags[field] = value == '1'
    db, User = api['db'], api['User']
    Team = api.get('Team')
    username = (form.get('username') or '').strip()
    if not username:
        raise ValueError('用户账号不能为空。')
    if any(len(form.get(field) or '') > limit for field, limit in [('username', 80), ('display_name', 120), ('note', 255)]):
        raise ValueError('输入内容超过长度限制。')
    owners = api['managed_admin_ids'](current_user)
    default_owner = next(iter(owners)) if len(owners) == 1 else current_user.id
    parent_id = form.get('parent_admin_id') or str(default_owner)
    if not current_user.is_system_admin and parent_id not in {str(owner_id) for owner_id in owners}:
        abort(403, description='只能创建归属于自己的用户。')
    if not parent_id.isascii() or not parent_id.isdigit() or len(parent_id) > 19 or not 0 < int(parent_id) <= 2**63 - 1:
        abort(400, description='请选择有效的所属管理员。')
    parent = db.session.get(User, int(parent_id))
    if not parent or not parent.is_admin or not parent.is_active:
        abort(400, description='所属管理员不存在或已停用。')
    emails = api['selected_form_emails']()
    if User.query.filter_by(username=username).first():
        raise ValueError('用户账号已存在。')
    try:
        team = None
        if Team is not None:
            team = Team.query.filter_by(primary_admin_id=parent.id, status='active').first()
        user = User(username=username, role='user', parent_admin=parent, team=team,
            display_name=(form.get('display_name') or '').strip() or None,
            note=(form.get('note') or '').strip() or None, allowed_emails=emails)
        db.session.add(user)
        from push_policy import onboard_reminders
        onboard_reminders(user)
        db.session.flush()
        for field, model_name in [('member_booking_access', 'MeetingAccess'), ('member_auth_access', 'MeetingAuthAccess')]:
            if flags[field]:
                db.session.add(api[model_name](user_id=user.id, enabled=True, granted_by_id=current_user.id))
        api['LogManager'].add_log(current_user._get_current_object(), action='add_user', status='success',
            message=f'新增普通用户 {username}；邮箱 {len(emails)} 个；预约权限 {flags[extras[0]]}；重新授权权限 {flags[extras[1]]}', commit=False)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise ValueError('账号已存在或配置已变化，请刷新核对后重试。') from None
    return user


def change_meeting_access(api, *, authorization=False, bulk=False, require_preview=False):
    """Shared implementation for meeting booking and OAuth delegation endpoints.

    Shared-account OAuth grants remain system-admin-only. Team admins may
    grant or revoke booking access for ordinary users inside their own team.
    """
    if authorization:
        if not current_user.is_system_admin:
            abort(403)
    elif not current_user.is_admin:
        abort(403)
    data = request.get_json(silent=True) if request.is_json else request.form
    if not hasattr(data, 'get'):
        return jsonify(error='请求必须是对象'), 400
    raw = data.get('user_ids', []) if bulk else [data.get('user_id')]
    if isinstance(raw, str):
        raw = [item.strip() for item in raw.split(',') if item.strip()]
    if not isinstance(raw, list) or not raw or len(raw) > 200:
        return jsonify(error='一次请选择 1 至 200 名用户'), 400
    if any(isinstance(item, bool) or len(str(item)) > 19 or not str(item).isascii() or not str(item).isdigit()
           or not 0 < int(item) <= 2**63 - 1 for item in raw):
        return jsonify(error='用户编号无效'), 400
    ids = sorted({int(item) for item in raw})
    value = str(data.get('enabled', '1')).lower()
    if value not in {'1', 'true', 'on', 'yes', '0', 'false', 'off', 'no'}:
        return jsonify(error='请选择允许或关闭'), 400
    enabled = value in {'1', 'true', 'on', 'yes'}
    db, User = api['db'], api['User']
    query = User.query.filter(User.id.in_(ids)).order_by(User.id)
    preview = require_preview and data.get('preview') is True
    users = (query if preview else query.with_for_update()).all()
    if len(users) != len(ids) or any(user.is_system_admin or user.role not in {'user', 'admin'} for user in users):
        return jsonify(error='名单包含不存在或不可调整的用户，未修改任何权限'), 400
    if not current_user.is_system_admin and any(user.role != 'user' or not api['can_manage_user'](user) for user in users):
        return jsonify(error='仅可调整本团队普通成员的腾讯会议预约权限'), 403

    result_rows = []
    if require_preview:
        if any(user.role != 'user' or not api['can_manage_user'](user) for user in users):
            return jsonify(error='请选择可管理的普通成员，未修改任何权限'), 403
        from permissions_catalog import user_permission_map
        def current_rights(user):
            permissions = user_permission_map(user, primary_only=True, include_inactive=True)
            return {'booking': bool(permissions.get('meeting.book.use')),
                    'series': bool(permissions.get('meeting.series.use'))}
        for user in users:
            before = current_rights(user)
            after = {**before, 'booking': enabled}
            if 'series' in after and not enabled:
                after['series'] = False
            result_rows.append({'id': user.id, 'name': user.display_name or user.username,
                                'account': user.username, 'before': before, 'after': after,
                                'changed': before != after})
        changed = {row['id'] for row in result_rows if row['changed']}
        signature = hashlib.sha256(json.dumps(
            [current_user.get_id(), result_rows], ensure_ascii=False, sort_keys=True
        ).encode()).hexdigest()
        signer = URLSafeTimedSerializer(current_app.secret_key, salt='member-batch-meeting-preview-v1')
        if preview:
            return jsonify(results=result_rows, preview_token=signer.dumps(signature) if changed else None)
        try:
            token = data.get('preview_token')
            if not isinstance(token, str) or len(token) > 2048:
                raise BadSignature('missing preview')
            expected = signer.loads(token, max_age=300)
            if expected != signature or not changed:
                raise BadSignature('permission plan changed')
        except (BadSignature, TypeError):
            return jsonify(error='预览已失效，请重新核对会议权限'), 409
        users = [user for user in users if user.id in changed]
    from permissions_catalog import update_booking_permission
    try:
        if not authorization:
            for user in users:
                update_booking_permission(user, enabled, current_user.id)
        else:
            model = api['MeetingAuthAccess']
            existing = {row.user_id: row for row in model.query.filter(model.user_id.in_(ids)).all()}
            for user in users:
                access = existing.get(user.id)
                if access is None:
                    access = model(user_id=user.id)
                    db.session.add(access)
                access.enabled = enabled
                access.granted_by_id = current_user.id
                access.updated_at = datetime.utcnow()
        action = ('meeting_auth_access' if authorization else 'meeting_access') + ('_bulk' if bulk else '')
        api['LogManager'].add_log(current_user._get_current_object(),
            action=action + ('_grant' if enabled else '_revoke'), status='success',
            message=f"更新{'腾讯会议账号重新授权' if authorization else '腾讯会议预约'}权限：{len(users)} 人",
            commit=False)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return jsonify(error='权限正在被其他管理员修改，请刷新后重试'), 409
    if not bulk and not request.is_json:
        return redirect(url_for('admin', tab='users', admin_id=users[0].parent_admin_id or users[0].id))
    if require_preview:
        return jsonify(updated=[user.id for user in users], enabled=enabled, results=result_rows)
    return jsonify(**({'updated': ids} if bulk else {'user_id': ids[0]}), enabled=enabled)


def register(app, api):
    from member_import import register as register_member_import
    from permission_templates import register as register_permission_templates
    register_member_import(app, api)
    register_permission_templates(app, api)
    db, User, EmailConfig = api['db'], api['User'], api['EmailConfig']

    @app.get('/admin/members')
    @login_required
    def module_members():
        from permissions_catalog import (
            PERMISSION_GROUPS,
            PERMISSION_PRESETS,
            serialize_catalog_for_client,
            summarize_permissions,
            user_has_permission,
            user_permission_map,
        )
        can_view_overview = current_user.is_admin or (
            not current_user.is_independent_user and user_has_permission(current_user, 'team.overview.view')
        )
        from meeting_scope import active_team, can_manage_team, team_permission, team_users, teams_for
        invite_team = active_team(current_user)
        can_manage_invites = bool(invite_team and (
            can_manage_team(current_user, invite_team) or team_permission(current_user, invite_team, "team.invites.manage")
        )) or bool(current_user.is_admin and not current_user.is_system_admin and not current_user.effective_team)
        if not can_view_overview and not can_manage_invites:
            abort(403)
        if not app.config.get('MODULE_MANAGEMENT_ENABLED',True):abort(404)
        role=request.args.get('role','user')
        status=request.args.get('status','all')
        if role not in {'user','admin','all'} or status not in {'all','active','inactive','activation','mail_access'}:abort(400)
        if not current_user.is_system_admin and role!='user':abort(403)
        query=User.query.filter(User.username!=api['SYSTEM_ADMIN_USERNAME'],User.role.in_(['user','admin']))
        if role!='all':query=query.filter(User.role==role)
        team=request.args.get('team','')
        from models import QQUserBinding, Team
        active_teams = Team.query.filter_by(status='active').all()
        backup_admin_ids = {t.backup_admin_id for t in active_teams if t.backup_admin_id}
        primary_admin_ids = {t.primary_admin_id for t in active_teams if t.primary_admin_id}
        if not current_user.is_system_admin:
            if current_user.is_admin:
                managed = api['managed_admin_ids'](current_user)
                if team and team not in {str(owner_id) for owner_id in managed}:abort(403)
                query = query.filter(User.id.in_(current_user.managed_user_query().with_entities(User.id)), User.role == 'user')
                if team:
                    owner_team_ids = [t.id for t in active_teams if str(t.primary_admin_id) == team and current_user.id in t.admin_ids()]
                    query = query.filter(or_(User.team_id.in_(owner_team_ids),
                                             (User.team_id.is_(None) & (User.parent_admin_id == int(team)))))
            else:
                if invite_team is None or team:
                    abort(403)
                query = query.filter(User.id.in_(team_users(invite_team).with_entities(User.id)), User.role == 'user')
        elif team:
            if len(team)>19 or not team.isascii() or not team.isdigit() or not 0<int(team)<=2**63-1:abort(400)
            owner=db.session.get(User,int(team))
            if not owner or not owner.is_admin:abort(400)
            owner_team = Team.for_owner(owner) or (owner.team if owner.team_id else None)
            clauses = [User.id == owner.id, User.parent_admin_id == owner.id]
            if owner_team is not None:
                clauses.append(User.team_id == owner_team.id)
                if owner_team.backup_admin_id:
                    clauses.append(User.id == owner_team.backup_admin_id)
            query = query.filter(or_(*clauses))
        pending_activation_count = query.filter(User.is_active_flag.is_(True), User.password_hash.is_(None)).count()
        no_mail_count = query.filter(User.is_active_flag.is_(True), User.role == 'user', ~User.allowed_emails.any()).count()
        if status in {'active', 'inactive'}:
            query = query.filter(User.is_active_flag.is_(status == 'active'))
        elif status == 'activation':
            query = query.filter(User.is_active_flag.is_(True), User.password_hash.is_(None))
        elif status == 'mail_access':
            query = query.filter(User.is_active_flag.is_(True), User.role == 'user', ~User.allowed_emails.any())
        search=(request.args.get('q') or '').strip()[:120]
        if search:
            clauses = [
                User.username.contains(search, autoescape=True),
                User.display_name.contains(search, autoescape=True),
                User.note.contains(search, autoescape=True),
                User.joined_via_invite_label.contains(search, autoescape=True),
            ]
            if current_user.is_system_admin:
                clauses.append(User.admin_note.contains(search, autoescape=True))
            query = query.filter(or_(*clauses))
        perm_filter = request.args.get('perm', 'all')
        if perm_filter not in {'all', 'mail', 'meeting', 'no_mail'}:
            perm_filter = 'all'
        if perm_filter == 'mail':
            query = query.filter(User.allowed_emails.any())
        elif perm_filter == 'no_mail':
            query = query.filter(User.role == 'user', ~User.allowed_emails.any())
        elif perm_filter == 'meeting':
            MeetingAccess = api['MeetingAccess']
            query = query.filter(or_(User.role == 'admin', User.id.in_(db.session.query(MeetingAccess.user_id).filter(MeetingAccess.enabled.is_(True)))))
        sort_by = request.args.get('sort', 'name')
        if sort_by not in {'name', 'status', 'recent'}:
            sort_by = 'name'
        order_clauses = (
            (User.is_active_flag.desc(), User.username, User.id)
            if sort_by == 'status'
            else (User.id.desc(),) if sort_by == 'recent' else (User.username, User.id)
        )
        page=max(1,min(request.args.get('page',1,type=int) or 1,100000))
        pagination=query.options(
            joinedload(User.parent_admin),
            joinedload(User.team),
            selectinload(User.allowed_emails),
            selectinload(User.meeting_access),
        ).order_by(*order_clauses).paginate(
            page=page,per_page=50,error_out=False)
        all_admins=User.query.filter(or_(User.role.in_(['admin','system_admin']),User.username==api['SYSTEM_ADMIN_USERNAME'])).order_by(User.username).all() if current_user.is_system_admin else []
        from meeting_scope import canonical_team_owners
        admins = canonical_team_owners(all_admins, active_teams=active_teams)
        default_formula_limit = 0
        visible_ids = [user.id for user in pagination.items]
        qq_bound_ids = {
            uid for (uid,) in db.session.query(QQUserBinding.user_id).filter(
                QQUserBinding.user_id.in_(visible_ids),
                QQUserBinding.status == 'active',
            ).all()
        } if visible_ids else set()
        admin_ids = [user.id for user in pagination.items if user.is_admin]
        owned_emails = {}
        if admin_ids:
            for mailbox in EmailConfig.query.filter(EmailConfig.owner_admin_id.in_(admin_ids)).order_by(EmailConfig.id).all():
                owned_emails.setdefault(mailbox.owner_admin_id, []).append(mailbox)
        user_mailboxes = {}
        for user in pagination.items:
            seen_ids = set()
            items = []
            for mailbox in list(user.allowed_emails) + owned_emails.get(user.id, []):
                if mailbox.id not in seen_ids:
                    seen_ids.add(mailbox.id)
                    items.append(mailbox)
            user_mailboxes[user.id] = items
        from team_admin_invites import private_origin
        handoff_available = bool(private_origin(app))
        team_invites = []
        pending_join_requests = []
        review_mailboxes = []
        active_invite_count = 0
        team_mailboxes = current_user.get_accessible_emails() if current_user.is_admin else []
        if can_manage_invites and invite_team:
            from models import TeamInviteCode, TeamJoinRequest
            from registration_onboarding import MAX_ACTIVE_INVITES_PER_TEAM, team_accessible_email_map
            my_team_obj = invite_team
            team_email_map = team_accessible_email_map(my_team_obj)
            review_mailboxes = list(team_email_map.values())
            if not team_mailboxes:
                team_mailboxes = list(team_email_map.values())
            now = datetime.utcnow()
            raw_invites = TeamInviteCode.query.filter(
                TeamInviteCode.team_id == my_team_obj.id,
                TeamInviteCode.deleted_at.is_(None),
            ).order_by(TeamInviteCode.created_at.desc(), TeamInviteCode.id.desc()).all()
            for inv in raw_invites:
                st = inv.status_at(now)
                if st == 'active':
                    active_invite_count += 1
                parsed = inv.parsed_permissions()
                team_invites.append({
                    'id': inv.id,
                    'label': inv.label or '默认邀请码',
                    'code_preview': inv.code_preview,
                    'raw_code': inv.raw_code,
                    'join_url': url_for('join_via_invite_page', raw_code=inv.raw_code, _external=True) if inv.raw_code else '',
                    'status': st,
                    'approval_mode': inv.approval_mode or 'direct',
                    'used_count': int(inv.used_count or 0),
                    'max_uses': inv.max_uses,
                    'expires_at': inv.expires_at,
                    'permissions_payload': parsed,
                    'permission_summary': summarize_permissions(parsed, team_email_map),
                })
            team_invites.sort(key=lambda it: (0 if it['status'] == 'active' else 1, -it['id']))
            for req in TeamJoinRequest.query.filter_by(team_id=my_team_obj.id, status='pending').order_by(TeamJoinRequest.created_at.desc()).all():
                req_parsed = req.invite_code.parsed_permissions() if (req.invite_code and not req.requested_permissions_json) else None
                if req_parsed is None:
                    from permissions_catalog import parse_invite_permissions_json
                    req_parsed = parse_invite_permissions_json(req.requested_permissions_json)
                pending_join_requests.append({
                    'id': req.id,
                    'user': req.user,
                    'invite_label': req.invite_label_snapshot or (req.invite_code.label if req.invite_code else '历史邀请码'),
                    'invite_revoked': bool(req.invite_code and (req.invite_code.revoked_at or req.invite_code.deleted_at)),
                    'applicant_note': req.applicant_note,
                    'created_at': req.created_at,
                    'permissions_payload': req_parsed,
                    'permission_summary': summarize_permissions(req_parsed, team_email_map),
                })
        member_perm_summaries = {}
        for u in pagination.items:
            if not u.is_admin:
                pmap = user_permission_map(u)
                granted_keys = [k for k, v in pmap.items() if v]
                member_perm_summaries[u.id] = summarize_permissions(
                    {
                        'permissions': granted_keys,
                        'email_ids': [m.id for m in u.allowed_emails],
                        'formula_daily_limit': u.formula_daily_limit if u.formula_daily_limit is not None else default_formula_limit,
                    },
                    {m.id: m for m in u.allowed_emails},
                )
        return render_template('member_management.html',users=pagination.items,pagination=pagination,
            search=search,role=role,status=status,perm_filter=perm_filter,sort_by=sort_by,team=team,admins=admins,backup_admin_ids=backup_admin_ids,
            pending_activation_count=pending_activation_count,no_mail_count=no_mail_count,
            qq_bound_ids=qq_bound_ids,default_formula_limit=default_formula_limit,user_mailboxes=user_mailboxes,
            modal_emails=team_mailboxes,
            review_mailboxes=review_mailboxes,
            review_presets=serialize_catalog_for_client()["presets"] if pending_join_requests else {},
            modal_admins=admins if current_user.is_system_admin else [],
            invitation_available=False,handoff_available=handoff_available,onboarding=None,
            team_invites=team_invites,pending_join_requests=pending_join_requests,invite_team=invite_team,
            invite_teams=teams_for(current_user).order_by(api["Team"].name).all() if current_user.is_admin else [],
            active_invite_count=active_invite_count,max_active_invites=3,
            can_manage_members=current_user.is_admin,
            can_manage_invites=can_manage_invites,
            can_edit_system_only_perms=current_user.is_system_admin,
            permission_groups=PERMISSION_GROUPS,permission_presets=PERMISSION_PRESETS,
            permission_catalog_json=serialize_catalog_for_client(),
            member_perm_summaries=member_perm_summaries)

    @app.route('/admin/members/<int:user_id>', methods=['GET', 'POST'])
    @login_required
    def module_member_detail(user_id):
        if 'formula_daily_limit' in request.form or 'formula_limit_present' in request.form:
            abort(403)
        from permissions_catalog import (
            PERMISSION_GROUPS,
            PERMISSION_PRESETS,
            apply_member_permissions,
            normalize_permission_payload,
            serialize_catalog_for_client,
            user_permission_map,
        )
        if not current_user.is_admin:
            abort(403)
        if not app.config.get('MODULE_MANAGEMENT_ENABLED', True):
            abort(404)
        target = db.session.get(User, user_id)
        if not target or not api['can_manage_permissions'](target):
            abort(404)
        default_formula_limit = 0
        from meeting_scope import can_manage_team, team_credentials
        from models import MeetingCredentialGrant
        from permissions_catalog import update_booking_permission

        target_team = target.effective_team
        team_meeting_creds = []
        if target_team and (current_user.is_system_admin or can_manage_team(current_user, target_team)):
            team_meeting_creds = team_credentials(target_team, include_disabled=False)
        allowed_meeting_cred_ids = {cred.id for cred in team_meeting_creds}
        formula_max_limit = 200 if current_user.is_system_admin else default_formula_limit

        filters = {key: request.args[key] for key in ('q', 'team', 'status', 'role', 'page') if key in request.args}
        if request.method == 'POST':
            section = request.form.get('section', 'profile')
            if section == 'permissions':
                if not api['can_manage_user'](target):
                    abort(403)
                if not current_user.is_system_admin and (
                    'formula_limit_present' in request.form or 'formula_daily_limit' in request.form
                ):
                    abort(403, description='AI 公式识别授权与配额仅由系统管理员管理。')
                accessible = current_user.get_accessible_emails()
                accessible_map_str = {str(email.id): email for email in accessible}
                accessible_map_int = {email.id: email for email in accessible}
                raw_ids = request.form.getlist('email_ids')
                if any(eid not in accessible_map_str for eid in raw_ids):
                    abort(403)
                if request.form.get('fine_grained_present') == '1':
                    existing_map = user_permission_map(target)
                    raw_perms = request.form.getlist('permission_keys')
                    raw_limit = request.form.get('formula_daily_limit')
                    try:
                        payload = normalize_permission_payload(
                            raw_perms,
                            email_ids=raw_ids,
                            formula_daily_limit=raw_limit if raw_limit not in (None, '') else default_formula_limit,
                            preset_key=request.form.get('preset_key') or 'custom',
                            actor_is_system_admin=current_user.is_system_admin,
                            existing_permissions=existing_map,
                            allowed_email_ids=set(accessible_map_int.keys()),
                        )
                    except ValueError as exc:
                        abort(400, description=str(exc))
                    apply_member_permissions(
                        target,
                        payload,
                        actor_id=current_user.id,
                        source='manual',
                        sync_emails=True,
                        accessible_email_map=accessible_map_int,
                    )
                    api['LogManager'].add_log(
                        current_user._get_current_object(),
                        action='member_permissions_update',
                        status='success',
                        message=f'更新成员 {target.username} 细粒度权限（权限 {len(payload["permissions"])} 项，邮箱 {len(target.allowed_emails)} 个）',
                        visible_to_admin=not current_user.is_system_admin,
                        commit=False,
                    )
                else:
                    selected_emails = [accessible_map_str[eid] for eid in dict.fromkeys(raw_ids)]
                    preserved = [email for email in target.allowed_emails if str(email.id) not in accessible_map_str]
                    target.allowed_emails = preserved + selected_emails
                    if 'extraction_preset' in request.form and target.role == 'user':
                        preset = (request.form.get('extraction_preset') or '').strip()
                        if preset not in {'normal', 'single_email'}:
                            abort(400, description='无效的验证码提取保护级别。')
                        target.chatgpt_single_email = (preset == 'single_email')
                    if target.role == 'user' and api['can_manage_user'](target) and 'meeting_enabled_present' in request.form:
                        meeting_on = request.form.get('meeting_enabled') == '1'
                        update_booking_permission(target, meeting_on, current_user.id)
                    if target.role == 'user' and 'meeting_creds_present' in request.form:
                        raw_cred_ids = request.form.getlist('meeting_cred_ids')
                        selected_cred_ids = set()
                        for cid_str in raw_cred_ids:
                            if not cid_str.isascii() or not cid_str.isdigit():
                                abort(400, description='无效的团队会议账号编号。')
                            cid = int(cid_str)
                            if cid not in allowed_meeting_cred_ids:
                                abort(403, description='不可授权非本团队的会议账号。')
                            selected_cred_ids.add(cid)
                        if allowed_meeting_cred_ids:
                            existing_grants = {
                                g.credential_id: g
                                for g in MeetingCredentialGrant.query.filter(
                                    MeetingCredentialGrant.user_id == target.id,
                                    MeetingCredentialGrant.credential_id.in_(allowed_meeting_cred_ids),
                                ).all()
                            }
                            for cid in selected_cred_ids - set(existing_grants.keys()):
                                db.session.add(MeetingCredentialGrant(credential_id=cid, user_id=target.id))
                            for cid, grant_row in existing_grants.items():
                                if cid not in selected_cred_ids:
                                    db.session.delete(grant_row)
                    api['LogManager'].add_log(
                        current_user._get_current_object(),
                        action='member_permissions_update',
                        status='success',
                        message=(
                            f'更新成员 {target.username} 权限（邮箱 {len(target.allowed_emails)} 个，'
                            f'会议预约 {"允许" if api["meeting_access_allowed"](target) else "关闭"}）'
                        ),
                        visible_to_admin=not current_user.is_system_admin,
                        commit=False,
                    )
                db.session.commit()
                flash('已保存成员权限设置。', 'success')
            elif section == 'admin_note':
                if not current_user.is_system_admin:
                    abort(403)
                raw_note = (request.form.get('admin_note') or '').strip()
                if len(raw_note) > 500:
                    abort(400, description='内部备注不能超过 500 个字符。')
                target.admin_note = raw_note or None
                api['LogManager'].add_log(
                    current_user._get_current_object(),
                    action='update_admin_note',
                    status='success',
                    message=f'更新账号 {target.username} 的系统管理员内部备注',
                    module='admin',
                    target_object=target.username,
                    visible_to_admin=False,
                    commit=False,
                )
                db.session.commit()
                flash('系统管理员内部备注已保存。', 'success')
            else:
                api['save_user_profile'](target)
            return redirect(url_for('module_member_detail', user_id=target.id, **filters))
        if not filters:
            filters = {'q': target.username, 'role': 'all' if current_user.is_system_admin else 'user'}
        onboarding = None
        if request.args.get('created') == '1' and api['can_manage_user'](target):
            from team_admin_invites import private_origin
            origin = private_origin(app)
            uses_passwordless = api['passwordless_user_login_allowed'](target)
            onboarding = {
                'login_url': origin + url_for('login') if origin else None,
                'needs_activation': target.is_active and target.needs_password_setup and not uses_passwordless,
                'passwordless': target.is_active and uses_passwordless,
                'mail': bool(target.allowed_emails),
                'meeting': api['meeting_access_allowed'](target),
            }
        target_permissions = user_permission_map(target)
        target_formula_limit = default_formula_limit if target.formula_daily_limit is None else int(target.formula_daily_limit)
        today_usage_row = None
        formula_used_today = int(today_usage_row.used) if today_usage_row else 0
        target_meeting_cred_ids = {
            g.credential_id
            for g in MeetingCredentialGrant.query.filter_by(user_id=target.id).all()
            if g.credential_id in allowed_meeting_cred_ids
        } if allowed_meeting_cred_ids else set()
        return render_template('member_detail.html', target=target, can_edit=api['can_manage_user'](target),
            accessible_emails=current_user.get_accessible_emails(),
            target_email_ids={email.id for email in target.allowed_emails},
            target_meeting_enabled=api['meeting_access_allowed'](target),
            team_meeting_creds=team_meeting_creds,
            target_meeting_cred_ids=target_meeting_cred_ids,
            target_permissions=target_permissions,
            target_formula_limit=target_formula_limit,
            target_formula_limit_custom=target.formula_daily_limit,
            default_formula_limit=default_formula_limit,
            formula_max_limit=formula_max_limit,
            formula_used_today=formula_used_today,
            can_edit_system_only_perms=current_user.is_system_admin,
            permission_groups=PERMISSION_GROUPS,
            permission_presets=PERMISSION_PRESETS,
            permission_catalog_json=serialize_catalog_for_client(),
            list_filters=filters, onboarding=onboarding)

    @app.route('/api/admin/users/<int:user_id>/admin-note', methods=['GET', 'POST'])
    @login_required
    def api_user_admin_note(user_id: int):
        if not current_user.is_system_admin:
            abort(403)
        target = db.session.get(User, user_id)
        if not target:
            abort(404)
        if request.method == 'GET':
            return jsonify(ok=True, user_id=target.id, username=target.username, admin_note=target.admin_note or '')
        data = request.get_json(silent=True) or {}
        raw_note = str(data.get('admin_note') if 'admin_note' in data else (request.form.get('admin_note') or '')).strip()
        if len(raw_note) > 500:
            return jsonify(ok=False, error='内部备注不能超过 500 个字符。'), 400
        target.admin_note = raw_note or None
        api['LogManager'].add_log(
            current_user._get_current_object(),
            action='update_admin_note',
            status='success',
            message=f'更新账号 {target.username} 的系统管理员内部备注',
            module='admin',
            target_object=target.username,
            visible_to_admin=False,
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, user_id=target.id, username=target.username, admin_note=target.admin_note or '')

    @app.route('/admin/members/new', methods=['GET', 'POST'])
    @login_required
    def module_member_new():
        if not current_user.is_admin:
            abort(403)
        if not app.config.get('MODULE_MANAGEMENT_ENABLED', True):
            abort(404)
        wants_json = (
            request.headers.get('X-Requested-With') == 'fetch'
            or request.accept_mimetypes['application/json'] > request.accept_mimetypes['text/html']
        )
        error = None
        if request.method == 'POST':
            try:
                user = add_member(api)
            except ValueError as exc:
                error = str(exc)
                if wants_json:
                    return jsonify(ok=False, error=error), 400
            else:
                message = f'{user.display_name or user.username}已加入，所选权限已保存。'
                if wants_json:
                    return jsonify(
                        ok=True,
                        user_id=user.id,
                        username=user.username,
                        display_name=user.display_name or user.username,
                        detail_url=url_for('module_member_detail', user_id=user.id, created=1),
                        message=message,
                    ), 201
                flash(message, 'success')
                filters = {key: request.args['members_' + key] for key in ('q', 'team', 'status', 'role', 'page')
                           if 'members_' + key in request.args}
                return redirect(url_for('module_member_detail', user_id=user.id, created=1, **filters))
        from meeting_scope import canonical_team_owners
        admins = canonical_team_owners(
            User.query.filter(or_(User.role.in_(['admin', 'system_admin']),
                User.username == api['SYSTEM_ADMIN_USERNAME']), User.is_active_flag.is_(True)).order_by(User.username).all()
        ) if current_user.is_system_admin else []
        return render_template('member_new.html', emails=current_user.get_accessible_emails(), admins=admins,
            values=request.form, default_owner_id=request.args.get('team', ''), error=error), (400 if error else 200)

    @app.route('/admin/modules/<module>')
    @login_required
    def module_management(module):
        if not current_user.is_admin:
            abort(403)
        if not app.config.get('MODULE_MANAGEMENT_ENABLED', True) or module not in {'mail', 'meetings'}:
            abort(404)
        from meeting_scope import active_team, can_manage_team, canonical_team_owners, teams_for
        from models import Team
        search = (request.args.get('q') or '').strip()[:120]

        selected_team = None
        available_teams = []
        unattributed_email_count = 0
        unattributed_log_count = 0
        emails = []
        recent_mail_logs = []
        mail_health_stats = {'total': 0, 'ok': 0, 'failed': 0, 'untested': 0, 'recent_success': 0, 'recent_failed': 0}
        mail_stats = None

        if module == 'mail':
            all_active_teams = Team.query.filter_by(status='active').order_by(Team.name, Team.id).all()
            if current_user.is_system_admin:
                available_teams = all_active_teams
            else:
                available_teams = teams_for(current_user).order_by(Team.name, Team.id).all()

            raw_team_id = (request.args.get('team_id') or '').strip()
            if not raw_team_id and len(available_teams) == 1:
                selected_team = available_teams[0]
            if current_user.is_system_admin:
                if raw_team_id:
                    if not raw_team_id.isascii() or not raw_team_id.isdigit():
                        abort(400, description='无效的团队编号。')
                    tid = int(raw_team_id)
                    selected_team = next((t for t in available_teams if t.id == tid), None)
                    if not selected_team:
                        abort(404, description='所选团队不存在或已停用。')
            else:
                authorized_team_ids = {t.id for t in available_teams}
                if raw_team_id:
                    if not raw_team_id.isascii() or not raw_team_id.isdigit() or int(raw_team_id) not in authorized_team_ids:
                        abort(403, description='无权查看其他团队的邮件管理数据。')
                    selected_team = next(t for t in available_teams if t.id == int(raw_team_id))
                else:
                    cur_team = active_team(current_user)
                    if cur_team and cur_team.id in authorized_team_ids:
                        selected_team = cur_team
                    elif available_teams:
                        selected_team = available_teams[0]

            AuditLog = api['AuditLog']
            mail_actions = ['fetch_code', 'fetch_code_stream', 'fetch_blocked', 'test_email', 'email_test']

            if current_user.is_system_admin:
                # Compute unattributed historical records (never leaked into any team)
                all_attributed_admin_ids = set()
                for t in all_active_teams:
                    if t.primary_admin_id:
                        all_attributed_admin_ids.add(t.primary_admin_id)
                    if t.backup_admin_id:
                        all_attributed_admin_ids.add(t.backup_admin_id)
                for u_id, in db.session.query(User.id).filter(
                    User.role == 'admin',
                    User.team_id.in_([t.id for t in all_active_teams]) if all_active_teams else False,
                ).all():
                    all_attributed_admin_ids.add(u_id)

                all_team_emails = EmailConfig.query.filter(EmailConfig.owner_scope == 'team').all()
                attributed_email_ids = {
                    e.id for e in all_team_emails
                    if e.owner_admin_id is not None and e.owner_admin_id in all_attributed_admin_ids
                }
                unattributed_email_count = sum(1 for e in all_team_emails if e.id not in attributed_email_ids)
                if attributed_email_ids:
                    unattributed_log_count = AuditLog.query.filter(
                        AuditLog.action.in_(mail_actions),
                        or_(AuditLog.email_config_id.is_(None), ~AuditLog.email_config_id.in_(attributed_email_ids)),
                    ).count()
                else:
                    unattributed_log_count = AuditLog.query.filter(AuditLog.action.in_(mail_actions)).count()

            if selected_team is not None:
                team_admin_ids = {uid for uid in (selected_team.primary_admin_id, selected_team.backup_admin_id) if uid}
                for u_id, in db.session.query(User.id).filter(
                    User.team_id == selected_team.id,
                    User.role == 'admin',
                ).all():
                    team_admin_ids.add(u_id)
                if team_admin_ids:
                    emails = EmailConfig.query.filter(
                        EmailConfig.owner_scope == 'team',
                        EmailConfig.owner_admin_id.in_(team_admin_ids),
                    ).order_by(EmailConfig.id).all()
                else:
                    emails = []

        mailbox_id = request.args.get('mailbox_id') if module == 'mail' else None
        mailbox = next((email for email in emails if str(email.id) == mailbox_id), None)
        if mailbox_id and not mailbox:
            abort(404, description='邮箱不存在或不在当前团队管理范围内。')
        mail_access = request.args.get('mail_access') if mailbox else None
        if mail_access not in {'granted', 'missing'}:
            mail_access = None
        query = User.query.filter(User.username != api['SYSTEM_ADMIN_USERNAME'], User.role.in_(['admin', 'user']))
        if not current_user.is_system_admin:
            query = current_user.managed_user_query().filter(User.username != api['SYSTEM_ADMIN_USERNAME'], User.role == 'user')
        if search:
            term = '%' + search + '%'
            query = query.filter(or_(User.username.ilike(term), User.display_name.ilike(term), User.note.ilike(term)))
        if mail_access:
            has_access = User.allowed_emails.any(EmailConfig.id == mailbox.id)
            if mailbox.owner_admin_id is not None:
                has_access = or_(has_access, User.id == mailbox.owner_admin_id)
            query = query.filter(has_access if mail_access == 'granted' else ~has_access)
        page = max(1, request.args.get('page', 1, type=int) or 1)
        if module == 'meetings':
            query = query.options(selectinload(User.meeting_access))
        pagination = query.options(joinedload(User.parent_admin), selectinload(User.allowed_emails)).order_by(
            User.username, User.id).paginate(page=page, per_page=50, error_out=False)
        booking_access = {}
        if module == 'meetings':
            from permissions_catalog import user_permission_map
            booking_access = {
                user.id: user_permission_map(user, primary_only=True, include_inactive=True).get('meeting.book.use', False)
                for user in pagination.items
            }
        modal_admins = canonical_team_owners(
            User.query.filter(
                or_(User.role.in_(['admin', 'system_admin']), User.username == api['SYSTEM_ADMIN_USERNAME']),
                User.is_active_flag.is_(True),
            ).order_by(User.username).all()
        ) if current_user.is_system_admin else []
        modal_emails = emails if module == 'mail' else current_user.get_accessible_emails()

        if module == 'mail' and selected_team is not None:
            mail_health_stats = {'total': len(emails), 'ok': 0, 'failed': 0, 'untested': 0, 'recent_success': 0, 'recent_failed': 0}
            for email in emails:
                if not email.last_tested_at:
                    mail_health_stats['untested'] += 1
                elif email.health_status == 'ok':
                    mail_health_stats['ok'] += 1
                else:
                    mail_health_stats['failed'] += 1
            team_email_ids = [email.id for email in emails]
            if team_email_ids:
                AuditLog = api['AuditLog']
                log_query = AuditLog.query.filter(
                    AuditLog.action.in_(['fetch_code', 'fetch_code_stream', 'fetch_blocked', 'test_email', 'email_test']),
                    AuditLog.email_config_id.in_(team_email_ids),
                )
                if mailbox:
                    log_query = log_query.filter(AuditLog.email_config_id == mailbox.id)
                if search:
                    term = '%' + search + '%'
                    log_query = log_query.outerjoin(User, AuditLog.user_id == User.id).filter(
                        or_(User.username.ilike(term), User.display_name.ilike(term), AuditLog.message.ilike(term))
                    )
                recent_mail_logs = log_query.options(
                    joinedload(AuditLog.user),
                    joinedload(AuditLog.email_config),
                ).order_by(AuditLog.requested_at.desc(), AuditLog.id.desc()).limit(30).all()
                mail_health_stats['recent_success'] = sum(1 for r in recent_mail_logs if r.status == 'success')
                mail_health_stats['recent_failed'] = sum(1 for r in recent_mail_logs if r.status != 'success')
            mail_stats = mail_health_stats

        return render_template('module_management.html', module=module, search=search,
            can_manage_team_account=can_manage_team(current_user, active_team(current_user)),
            pagination=pagination, users=pagination.items, emails=emails, mailbox=mailbox, mail_access=mail_access,
            recent_mail_logs=recent_mail_logs, mail_health_stats=mail_health_stats, mail_stats=mail_stats,
            selected_team=selected_team, available_teams=available_teams,
            unattributed_email_count=unattributed_email_count, unattributed_log_count=unattributed_log_count,
            modal_emails=modal_emails, modal_admins=modal_admins,
            booking_access=booking_access)

    @app.route('/admin/members/<int:user_id>/panel', methods=['GET', 'POST'])
    @app.route('/admin/api/members/<int:user_id>/panel', methods=['GET', 'POST'])
    @app.route('/api/members/<int:user_id>/panel', methods=['GET', 'POST'])
    @login_required
    def api_member_panel(user_id: int):
        try:
            if not current_user.is_admin:
                return jsonify(ok=False, error='仅管理员可访问成员详情。'), 403
            target = db.session.get(User, user_id)
            if not target:
                return jsonify(ok=False, error='成员不存在。'), 404
            can_view = api['can_manage_permissions'](target) or api['can_manage_user'](target)
            if not can_view:
                return jsonify(ok=False, error='无权查看或管理该成员。'), 403
            if request.method == 'POST' and not (api['can_manage_user'](target) or (current_user.is_system_admin and not target.is_system_admin)):
                return jsonify(ok=False, error='无权修改该成员资料或权限。'), 403
            from meeting_scope import can_manage_team, team_credentials
            from models import MeetingCredentialGrant, QQUserBinding
            from permissions_catalog import update_booking_permission

            accessible = current_user.get_accessible_emails()
            accessible_map = {email.id: email for email in accessible}
            target_team = target.effective_team
            team_meeting_creds = []
            if target_team and (current_user.is_system_admin or can_manage_team(current_user, target_team)):
                team_meeting_creds = team_credentials(target_team, include_disabled=False)
            allowed_cred_ids = {cred.id for cred in team_meeting_creds}

            if request.method == 'POST':
                data = request.get_json(silent=True)
                if not isinstance(data, dict):
                    return jsonify(ok=False, error='请求体必须为 JSON 对象。'), 400
                if {'formula_daily_limit', 'role', 'is_admin', 'is_system_admin'} & data.keys():
                    return jsonify(ok=False, error='不支持修改角色或已停用的权限。'), 403
                if 'display_name' in data:
                    dn = str(data.get('display_name') or '').strip()
                    if len(dn) > 120:
                        return jsonify(ok=False, error='显示名称不能超过 120 字符。'), 400
                    target.display_name = dn or None
                if 'note' in data:
                    nt = str(data.get('note') or '').strip()
                    if len(nt) > 255:
                        return jsonify(ok=False, error='说明不能超过 255 字符。'), 400
                    target.note = nt or None
                if not target.is_admin:
                    if 'email_ids' in data:
                        raw_ids = data.get('email_ids')
                        if not isinstance(raw_ids, list):
                            return jsonify(ok=False, error='email_ids 必须为列表。'), 400
                        selected_emails = []
                        for eid in raw_ids:
                            if type(eid) is not int or eid not in accessible_map:
                                return jsonify(ok=False, error='包含不在当前管理范围内的邮箱。'), 403
                            selected_emails.append(accessible_map[eid])
                        preserved = [email for email in target.allowed_emails if email.id not in accessible_map]
                        target.allowed_emails = preserved + list({e.id: e for e in selected_emails}.values())
                    if 'extraction_preset' in data:
                        preset = str(data.get('extraction_preset') or '').strip()
                        if preset not in {'normal', 'single_email'}:
                            return jsonify(ok=False, error='无效的验证码提取保护级别。'), 400
                        target.chatgpt_single_email = (preset == 'single_email')
                    if 'meeting_enabled' in data:
                        update_booking_permission(target, bool(data.get('meeting_enabled')), current_user.id)
                    if 'meeting_cred_ids' in data:
                        raw_cids = data.get('meeting_cred_ids')
                        if not isinstance(raw_cids, list):
                            return jsonify(ok=False, error='meeting_cred_ids 必须为列表。'), 400
                        selected_cids = set()
                        for cid in raw_cids:
                            if type(cid) is not int or cid not in allowed_cred_ids:
                                return jsonify(ok=False, error='包含非本团队的会议账号。'), 403
                            selected_cids.add(cid)
                        if allowed_cred_ids:
                            existing = {
                                g.credential_id: g
                                for g in MeetingCredentialGrant.query.filter(
                                    MeetingCredentialGrant.user_id == target.id,
                                    MeetingCredentialGrant.credential_id.in_(allowed_cred_ids),
                                ).all()
                            }
                            for cid in selected_cids - set(existing.keys()):
                                db.session.add(MeetingCredentialGrant(credential_id=cid, user_id=target.id))
                            for cid, row in existing.items():
                                if cid not in selected_cids:
                                    db.session.delete(row)
                api['LogManager'].add_log(
                    current_user._get_current_object(),
                    action='member_permissions_update',
                    status='success',
                    message=f'通过侧滑面板更新成员 {target.username} 资料与权限',
                    visible_to_admin=not current_user.is_system_admin,
                    commit=False,
                )
                db.session.commit()

            qq_binding = QQUserBinding.query.filter_by(user_id=target.id, status='active').first()
            target_cred_ids = sorted({
                g.credential_id
                for g in MeetingCredentialGrant.query.filter_by(user_id=target.id).all()
                if g.credential_id in allowed_cred_ids
            }) if allowed_cred_ids else []
            payload = {
                'ok': True,
                'member': {
                    'id': target.id,
                    'username': target.username,
                    'display_name': target.display_name or '',
                    'note': target.note or '',
                    'role': target.role,
                    'role_label': '管理员' if target.is_admin else '普通成员',
                    'is_admin': bool(target.is_admin),
                    'is_active': bool(target.is_active),
                    'team_label': target.effective_team_label,
                    'detail_url': url_for('module_member_detail', user_id=target.id),
                    'bindings': {
                        'qq_bound': bool(qq_binding),
                        'password_set': not bool(target.needs_password_setup),
                    },
                    'mail': {
                        'granted_ids': [e.id for e in target.allowed_emails if e.id in accessible_map],
                        'accessible': [{'id': e.id, 'display_name': e.display_name, 'email_address': e.email_address} for e in accessible],
                        'extraction_preset': 'single_email' if target.chatgpt_single_email else 'normal',
                    },
                    'meeting': {
                        'booking_enabled': bool(api['meeting_access_allowed'](target)),
                        'granted_cred_ids': target_cred_ids,
                        'team_creds': [
                            {'id': c.id, 'label': c.account_label or f'团队会议账号 #{c.id}', 'is_default': bool(c.is_default)}
                            for c in team_meeting_creds
                        ],
                    },
                },
            }
            return jsonify(payload)
        except Exception:
            db.session.rollback()
            current_app.logger.exception('api_member_panel_error user_id=%s', user_id)
            return jsonify(ok=False, error='服务器处理成员详情时发生异常，请刷新重试。'), 500

    @app.get('/admin/team/meetings')
    @login_required
    def team_meetings_hub():
        mgmt = api['management_access']()
        if not mgmt or not (mgmt.get('records') or mgmt.get('manager') or mgmt.get('notices')):
            abort(403)
        tab = request.args.get('tab', 'overview')
        if tab not in {'overview', 'accounts', 'notifications'}:
            tab = 'overview'
        from meeting_scope import active_team, can_manage_team, team_credentials, teams_for
        from models import MeetingBooking, MeetingNotification, Team

        team = active_team(current_user)
        can_manage = bool(current_user.is_system_admin or (team and can_manage_team(current_user, team)))
        team_creds = team_credentials(team, include_disabled=True) if team else []
        if not team and current_user.is_system_admin:
            from models import MeetingCredential
            team_creds = MeetingCredential.query.filter_by(scope_type='team').order_by(
                MeetingCredential.scope_id, MeetingCredential.is_default.desc(), MeetingCredential.id
            ).all()
        cred_ids = [c.id for c in team_creds]

        booking_query = MeetingBooking.query
        if team:
            if cred_ids:
                booking_query = booking_query.filter(MeetingBooking.credential_id.in_(cred_ids))
            else:
                booking_query = booking_query.filter(MeetingBooking.id == -1)
        elif not current_user.is_system_admin:
            booking_query = booking_query.filter(MeetingBooking.id == -1)

        recent_bookings = booking_query.options(joinedload(MeetingBooking.user)).order_by(
            MeetingBooking.start_time.desc(), MeetingBooking.id.desc()
        ).limit(30).all()
        issue_statuses = ['failed', 'cancel_failed', 'update_failed', 'remote_unknown']
        issue_bookings_count = booking_query.filter(MeetingBooking.status.in_(issue_statuses)).count()
        total_bookings_count = booking_query.count()

        notif_query = MeetingNotification.query.join(MeetingBooking, MeetingNotification.booking_id == MeetingBooking.id)
        if team:
            if cred_ids:
                notif_query = notif_query.filter(MeetingBooking.credential_id.in_(cred_ids))
            else:
                notif_query = notif_query.filter(MeetingNotification.id == -1)
        elif not current_user.is_system_admin:
            notif_query = notif_query.filter(MeetingNotification.id == -1)
        recent_notifications = notif_query.options(
            joinedload(MeetingNotification.booking)
        ).order_by(MeetingNotification.id.desc()).limit(30).all()
        failed_notif_count = notif_query.filter(MeetingNotification.status == 'failed').count()

        return render_template(
            'team_meetings_hub.html',
            active_tab=tab,
            team=team,
            can_manage=can_manage,
            team_creds=team_creds,
            recent_bookings=recent_bookings,
            total_bookings_count=total_bookings_count,
            issue_bookings_count=issue_bookings_count,
            recent_notifications=recent_notifications,
            failed_notif_count=failed_notif_count,
            management_teams=teams_for(current_user).order_by(Team.name).all() if current_user.is_admin else [],
        )
