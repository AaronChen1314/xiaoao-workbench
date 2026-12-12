"""Bounded, permission-scoped follow-up leads from retained extraction logs."""
from datetime import datetime, timedelta
from sqlalchemy import func, or_, and_
from sqlalchemy.orm import aliased
from models import AuditLog, User, db


def pending_users_query(actor, owner_id=None, search="", now=None):
    now = now or datetime.utcnow()
    if not actor.is_system_admin:
        owner_ids = actor.managed_owner_ids()
    else:
        owner_ids = {owner_id} if owner_id else set()
    uid = func.coalesce(AuditLog.history_user_id, AuditLog.user_id)
    base = AuditLog.query.filter(AuditLog.action == 'fetch_code',
        AuditLog.requested_at >= now - timedelta(days=30), AuditLog.requested_at <= now)
    if not actor.is_system_admin:
        base = base.filter(AuditLog.visible_to_admin.is_(True),
            ~AuditLog.action.in_(['permission_grant', 'permission_revoke']))
    if owner_ids:
        managed_ids = db.session.query(User.id).filter(
            or_(User.id.in_(owner_ids), User.parent_admin_id.in_(owner_ids)))
        # New logs carry immutable ownership. Legacy rows created before that
        # field existed can be scoped by the user's current manager.
        base = base.filter(or_(
            and_(AuditLog.history_scoped.is_(True), AuditLog.history_owner_id.in_(owner_ids)),
            and_(AuditLog.history_scoped.is_(False), AuditLog.user_id.in_(managed_ids)),
        ))
    # A later success on any mailbox resolves the user's lead, without exposing
    # that mailbox's identity. Timestamp + ID gives stable same-time ordering.
    newer = aliased(AuditLog)
    resolved = db.session.query(newer.id).filter(
        func.coalesce(newer.history_user_id, newer.user_id) == uid,
        newer.action == 'fetch_code', newer.status == 'success', newer.requested_at <= now,
        or_(newer.requested_at > AuditLog.requested_at,
            and_(newer.requested_at == AuditLog.requested_at, newer.id > AuditLog.id))).exists()
    pending = base.filter(AuditLog.status == 'not_found', ~resolved).with_entities(
        uid.label('uid'), func.count(AuditLog.id).label('misses'),
        func.min(AuditLog.requested_at).label('first_miss'),
        func.max(AuditLog.requested_at).label('last_miss')).group_by(uid).having(func.count(AuditLog.id) >= 2).subquery()
    latest = base.with_entities(uid.label('uid'), func.max(AuditLog.requested_at).label('last_attempt')).group_by(uid).subquery()
    query = db.session.query(User, pending.c.misses, pending.c.first_miss,
        pending.c.last_miss, latest.c.last_attempt).join(pending, User.id == pending.c.uid).join(latest, User.id == latest.c.uid).filter(
        User.role == 'user', latest.c.last_attempt <= now - timedelta(minutes=5))
    # Current ownership must also match: transferred/deleted users are not leads
    # for the former administrator, even when they retain historic aggregates.
    if owner_ids:
        query = query.filter(User.parent_admin_id.in_(owner_ids))
    if search:
        pattern = '%' + search + '%'
        query = query.filter(or_(User.username.ilike(pattern), User.display_name.ilike(pattern), User.note.ilike(pattern)))
    return query.order_by(pending.c.last_miss.desc(), User.id)
