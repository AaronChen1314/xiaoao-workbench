"""Explicit, previewed role/team changes over the existing user registry."""
import hashlib
import json

from flask import abort, current_app, flash, jsonify, redirect, render_template, request, session as browser_session, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy import func, or_, text
from sqlalchemy.exc import OperationalError, SQLAlchemyError

LOCK_ID = 9127342
ACTION = 'member_organization_change'


def _lock_conflict(error):
    return (getattr(error.orig, 'sqlstate', None) or getattr(error.orig, 'pgcode', None)) == '55P03'


def _busy_response(message):
    if request.is_json:
        return jsonify(error='MANAGEMENT_BUSY', message=message), 409
    return render_template('http_error.html', status=409, title='暂未保存', message=message), 409


def management_write_guard():
    """Serialize admin mutations with organization changes, never public reads.

    A try-lock bounds contention instead of letting a waiting administrator hold
    a worker indefinitely. Transaction end/crash releases it. View authorization
    still runs after this hook, using refreshed actor state.
    """
    if (not (current_app.config.get('MEMBER_ORGANIZATION_ENABLED', True) or current_app.config.get('TEAM_HANDOFF_ENABLED'))
            or request.method not in {'POST', 'PUT', 'PATCH', 'DELETE'}
            or not (request.path == '/admin' or request.path.startswith('/admin/'))
            or not current_user.is_authenticated):
        return
    from models import db
    if db.engine.dialect.name == 'postgresql':
        if not db.session.execute(text('SELECT pg_try_advisory_xact_lock(:key)'), {'key': LOCK_ID}).scalar_one():
            db.session.rollback()
            return _busy_response('其他管理员正在保存，请稍后重新预览；本次未保存。')
    from models import User
    actor = db.session.get(User, current_user.id, populate_existing=True)
    if actor is None or browser_session.get('_user_id') != actor.get_id():
        abort(401)
    if not current_user.is_active:
        abort(403)


def _serializer():
    return URLSafeTimedSerializer(current_app.config['SECRET_KEY'], salt='member-organization-v1')


def _id(value):
    if value in (None, ''):
        return None
    value = str(value)
    if len(value) > 19 or not value.isascii() or not value.isdigit() or not 0 < int(value) <= 2**63-1:
        raise ValueError('请选择有效的团队。')
    return int(value)


def _snapshot(target):
    from models import db, User, EmailConfig, MeetingContact, MeetingAccess, MeetingAuthAccess, AuditLog, user_email_permissions
    # Scalar projections exclude credentials, QQ identities and message content.
    members = User.query.filter(User.parent_admin_id == target.id).count()
    mailboxes = EmailConfig.query.filter(EmailConfig.owner_admin_id == target.id).count()
    contacts = MeetingContact.query.filter(MeetingContact.scope_admin_id == target.id).count()
    grants = [list(row) for row in db.session.query(EmailConfig.id, EmailConfig.owner_admin_id).join(
        user_email_permissions, user_email_permissions.c.email_id == EmailConfig.id).filter(
        user_email_permissions.c.user_id == target.id).order_by(EmailConfig.id)]
    booking = MeetingAccess.query.filter_by(user_id=target.id).first()
    auth = MeetingAuthAccess.query.filter_by(user_id=target.id).first()
    epoch = db.session.query(func.max(AuditLog.id)).filter(AuditLog.action == ACTION).scalar() or 0
    state = [target.id, target.username, target.display_name, target.role, target.parent_admin_id, target.team_id,
        target.is_active_flag, bool(target.password_hash), members, mailboxes, contacts,
        grants, booking.enabled if booking else None, auth.enabled if auth else None, epoch]
    return {'version': hashlib.sha256(json.dumps(state, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
        'members': members, 'mailboxes': mailboxes, 'contacts': contacts,
        'grants': len(grants), 'booking': bool(target.is_admin or booking and booking.enabled),
        'auth': bool(auth and auth.enabled)}


def _plan(target, role, parent_id):
    from models import db, Team, User
    if role not in {'user', 'admin'}:
        raise ValueError('仅支持普通成员或管理员，不能授予系统管理员。')
    current_owner_id = target.parent_admin_id
    if target.role == 'admin':
        if target.team_id and target.team and target.team.primary_admin_id and target.team.primary_admin_id != target.id:
            current_owner_id = target.team.primary_admin_id
        else:
            backup_team = Team.query.filter_by(backup_admin_id=target.id, status='active').first()
            current_owner_id = backup_team.primary_admin_id if backup_team and backup_team.primary_admin_id != target.id else None
    if role == 'user' and parent_id is None and target.role == 'admin' and current_owner_id:
        parent_id = current_owner_id
    parent = db.session.get(User, parent_id) if parent_id else None
    if parent_id and (parent_id == target.id or not parent or not parent.is_admin or not parent.is_active):
        raise ValueError('所属团队必须是其他有效管理员。')
    snapshot = _snapshot(target)
    blockers = []
    if role == 'admin' and target.needs_password_setup:
        blockers.append('管理员必须先设置密码。请让本人在个人中心设置后再调整角色。')
    active_primary_team = Team.query.filter_by(primary_admin_id=target.id, status='active').first() if target.role == 'admin' else None
    if role == 'user':
        if current_app.config.get('TEAM_HANDOFF_ENABLED') and active_primary_team:
            blockers.append('请先完成团队交接，再改为普通成员。')
        for key, label in [('members', '名所属成员'), ('mailboxes', '个所属邮箱'), ('contacts', '条团队联系人')]:
            if snapshot[key]:
                blockers.append(f'该账号仍管理 {snapshot[key]} {label}，请先在对应模块交接，再改为普通成员。')
    elif target.role == 'admin' and parent_id and active_primary_team:
        blockers.append('该管理员仍是团队主管理员，请先在“团队交接”转移主管理员职责，再划归其他团队。')

    target_parent_admin_id = None if role == 'admin' else parent_id
    if target.role == 'admin' and role == 'admin':
        changed = (current_owner_id != parent_id) or (parent_id is not None and not target.team_id)
    else:
        changed = (target.role != role) or (target.parent_admin_id != target_parent_admin_id)
    return {'role': role, 'parent_admin_id': parent_id, 'target_parent_admin_id': target_parent_admin_id,
        'parent': parent, 'snapshot': snapshot, 'changed': changed,
        'blockers': blockers, 'booking_after': snapshot['booking'] or role == 'admin'}


def invalidate_qq_team_context(user_ids):
    from models import db, QQActionRequest, QQAssistantSession, QQUserBinding

    pending = QQActionRequest.query.filter(QQActionRequest.user_id.in_(user_ids),
        QQActionRequest.status == 'pending').populate_existing().with_for_update(nowait=True).all()
    for row in pending:
        row.status = 'superseded'
    binding_ids = db.session.query(QQUserBinding.id).filter(QQUserBinding.user_id.in_(user_ids))
    sessions = QQAssistantSession.query.filter(QQAssistantSession.binding_id.in_(binding_ids))
    for browser_state in sessions.populate_existing().with_for_update(nowait=True):
        state = json.loads(browser_state.state_json or '{}')
        for key in ('contact_choice', 'contact_booking_context', 'name_corrections'):
            state.pop(key, None)
        browser_state.state_json = json.dumps(state, ensure_ascii=False)
    return len(pending)


def register(app, api):
    app.before_request(management_write_guard)

    @app.route('/admin/members/<int:user_id>/organization', methods=['GET', 'POST'])
    @login_required
    def member_organization(user_id):
        from models import db, User, Team, MeetingAccess, LogManager
        if not current_user.is_system_admin:
            abort(403)
        if not app.config.get('MODULE_MANAGEMENT_ENABLED', True) or not app.config.get('MEMBER_ORGANIZATION_ENABLED', True):
            abort(404)
        target = db.session.get(User, user_id)
        if not target or target.id == current_user.id or target.is_system_admin or target.role not in {'user', 'admin'}:
            abort(403)
        error, plan, token, status = None, None, None, 200
        current_owner = target.parent_admin_id
        if target.role == 'admin':
            if target.team and target.team.primary_admin_id and target.team.primary_admin_id != target.id:
                current_owner = target.team.primary_admin_id
            else:
                bteam = Team.query.filter_by(backup_admin_id=target.id, status='active').first()
                current_owner = bteam.primary_admin_id if bteam and bteam.primary_admin_id != target.id else None
        values = {'role': target.role, 'parent_admin_id': current_owner or ''}
        if request.method == 'GET' and request.args:
            try:
                role = request.args.get('role', target.role)
                if role not in {'user', 'admin'}:
                    raise ValueError('role')
                parent_id = _id(request.args.get('parent_admin_id', target.parent_admin_id))
                values = {'role': role, 'parent_admin_id': parent_id or ''}
            except ValueError:
                abort(400)
        if request.method == 'POST':
            # Match the existing meeting/contact mutation lock order. QQ tools
            # take this lock before loading their trusted binding user, so a
            # role/team change never races a previously checked meeting write.
            if db.engine.dialect.name == 'postgresql' and not db.session.execute(
                    text('SELECT pg_try_advisory_xact_lock(9127341)')).scalar_one():
                db.session.rollback()
                error, status = '会议资料正在更新，本次未保存，请稍后重新预览。', 409
            else:
                try:
                    target = User.query.filter_by(id=user_id).populate_existing().with_for_update(nowait=True).one_or_none()
                except OperationalError as exc:
                    db.session.rollback()
                    if not _lock_conflict(exc):
                        raise
                    return _busy_response('成员信息正在更新，本次未保存，请稍后返回重新预览。')
                if not target or target.is_system_admin or target.id == current_user.id:
                    abort(403)
                step = request.form.get('step')
                try:
                    if step == 'preview':
                        if set(request.form) - {'step', 'csrf_token', 'role', 'parent_admin_id'}:
                            raise ValueError('请求包含无效字段。')
                        values = {'role': request.form.get('role'), 'parent_admin_id': request.form.get('parent_admin_id', '')}
                        plan = _plan(target, values['role'], _id(values['parent_admin_id']))
                        values['parent_admin_id'] = plan['parent_admin_id'] or ''
                        if plan['changed'] and not plan['blockers']:
                            token = _serializer().dumps({'actor': current_user.id, 'target': target.id,
                                'actor_session': hashlib.sha256(current_user.get_id().encode()).hexdigest(),
                                'role': plan['role'], 'parent': plan['parent_admin_id'], 'version': plan['snapshot']['version']})
                    elif step == 'apply':
                        if set(request.form) - {'step', 'csrf_token', 'preview_token'}:
                            raise ValueError('保存只接受已核对的预览，请重新预览。')
                        payload = _serializer().loads(request.form.get('preview_token', ''), max_age=300)
                        if payload.get('actor') != current_user.id or payload.get('target') != target.id or payload.get('actor_session') != hashlib.sha256(current_user.get_id().encode()).hexdigest():
                            raise BadSignature('actor')
                        values = {'role': payload['role'], 'parent_admin_id': payload['parent'] or ''}
                        plan = _plan(target, payload['role'], payload['parent'])
                        if payload['version'] != plan['snapshot']['version'] or not plan['changed'] or plan['blockers']:
                            raise BadSignature('state')
                        old_role, old_parent, old_team_id = target.role, target.parent_admin_id, target.team_id
                        # A former admin keeps their actual booking ability via
                        # an explicit grant; OAuth delegation remains unchanged.
                        if old_role == 'admin' and plan['role'] == 'user':
                            access = MeetingAccess.query.filter_by(user_id=target.id).first()
                            if access is None:
                                access = MeetingAccess(user_id=target.id); db.session.add(access)
                            access.enabled, access.granted_by_id = True, current_user.id
                            for old_bteam in Team.query.filter_by(backup_admin_id=target.id, status='active').all():
                                old_bteam.backup_admin_id = None
                        target.role, target.parent_admin_id = plan['role'], plan['target_parent_admin_id']
                        if target.role == 'admin':
                            if plan['parent'] is not None:
                                for old_bteam in Team.query.filter_by(backup_admin_id=target.id, status='active').all():
                                    if old_bteam.primary_admin_id != plan['parent'].id:
                                        old_bteam.backup_admin_id = None
                                target_team = Team.for_owner(plan['parent']) or Team.create_for_owner(plan['parent'])
                                target.team = target_team
                                if target_team.backup_admin_id is None and target.id != target_team.primary_admin_id:
                                    target_team.backup_admin_id = target.id
                            else:
                                for old_bteam in Team.query.filter_by(backup_admin_id=target.id, status='active').all():
                                    old_bteam.backup_admin_id = None
                                target.team = (Team.for_owner(target) or Team.create_for_owner(target)) if app.config.get('TEAM_HANDOFF_ENABLED') else Team.for_owner(target)
                        elif plan['parent'] is not None:
                            target.team = Team.for_owner(plan['parent']) or (Team.create_for_owner(plan['parent']) if app.config.get('TEAM_HANDOFF_ENABLED') else None)
                        else:
                            target.team = None
                        if app.config.get('TEAM_HANDOFF_ENABLED'):
                            target.session_revision = (target.session_revision or 0) + 1
                        invalidated = invalidate_qq_team_context([target.id])
                        LogManager.add_log(current_user._get_current_object(), action=ACTION, status='success',
                            message=f'成员 #{target.id}：角色 {old_role}→{target.role}，团队 {old_parent}/{old_team_id}→{target.parent_admin_id}/{target.team_id}；旧会议草稿失效 {invalidated} 条',
                            visible_to_admin=False, commit=False)
                        db.session.commit()
                        try:
                            import app as appmod
                            appmod._summary_cache.clear()
                        except Exception:
                            pass
                        flash('角色与团队已保存。原邮箱授权、会议、备忘、提醒、QQ绑定和用量保留；未确认的QQ会议草稿需要重新发起。', 'success')
                        return redirect(url_for('member_organization', user_id=target.id))
                    else:
                        raise ValueError('请先预览变更。')
                except (BadSignature, SignatureExpired, KeyError):
                    db.session.rollback(); token = None
                    error, status = '预览已失效或配置已变化，本次未保存，请重新预览。', 409
                except ValueError as exc:
                    db.session.rollback(); error, status = str(exc), 400
                except OperationalError as exc:
                    db.session.rollback(); token = None
                    if _lock_conflict(exc):
                        error, status = '成员或QQ资料正在更新，本次未保存，请稍后重新预览。', 409
                    else:
                        app.logger.warning('member_organization_save_failed')
                        error, status = '未能保存，变更已回滚，请稍后重新预览。', 503
                except SQLAlchemyError:
                    db.session.rollback(); token = None
                    app.logger.warning('member_organization_save_failed')
                    error, status = '未能保存，变更已回滚，请稍后重新预览。', 503
        from meeting_scope import canonical_team_owners
        admins = canonical_team_owners(
            User.query.filter(or_(User.role.in_(['admin', 'system_admin']), User.username == api['SYSTEM_ADMIN_USERNAME']),
                User.is_active_flag.is_(True), User.id != target.id).order_by(User.username).all()
        )
        return render_template('member_organization.html', target=target, values=values, plan=plan,
            preview_token=token, error=error, admins=admins), status
