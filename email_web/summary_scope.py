"""Bounded authorization fingerprints for process-local statistical caches.

These are cache partitions, never an authorization decision. Every request still
passes the original route checks and the loader's original database filters.
"""
import hashlib
import json

from sqlalchemy import and_, Boolean, cast, literal, or_, select, String, union_all

MAX_SCOPE_ROWS = 4096


def fingerprint(actor):
    # Local imports retain the existing isolated test/application registries.
    from models import db, User, EmailConfig, SYSTEM_ADMIN_USERNAME, user_email_permissions
    if not actor or not actor.is_authenticated:
        return None
    current = select(User.id.label('uid'), (User.username == SYSTEM_ADMIN_USERNAME).label('protected'),
        User.role.label('role'), User.parent_admin_id.label('parent'),
        User.is_active_flag.label('active')).where(User.id == actor.id, User.is_active_flag.is_(True)).cte('summary_actor')
    system = or_(current.c.protected.is_(True), current.c.role == 'system_admin')
    admin = or_(system, current.c.role == 'admin')
    member_filter = or_(system, User.id == current.c.uid, and_(admin, User.parent_admin_id == current.c.uid))
    member_ids = select(User.id).select_from(User).join(current, literal(True)).where(member_filter)
    own_grants = select(user_email_permissions.c.email_id).where(user_email_permissions.c.user_id == actor.id)
    email_filter = or_(system, and_(admin, EmailConfig.owner_admin_id == current.c.uid), EmailConfig.id.in_(own_grants))
    # One statement means one database snapshot and one cache-hit round trip.
    # Each branch is separately bounded; subqueries keep LIMIT portable to
    # both SQLite tests and PostgreSQL. Only scalar permission metadata leaves
    # the database, never ORM user/mailbox objects or their credential columns.
    empty_role, empty_flag = cast(literal(None), String), cast(literal(None), Boolean)
    branches = [
        select(literal(0).label('kind'), current.c.uid.label('uid'), current.c.parent.label('related'), current.c.role.label('role'), current.c.protected.label('flag')),
        select(literal(1), User.id, User.parent_admin_id, User.role, User.is_active_flag).select_from(User).join(current, literal(True)).where(member_filter).order_by(User.id),
        select(literal(2), EmailConfig.id, EmailConfig.owner_admin_id, empty_role, empty_flag).select_from(EmailConfig).join(current, literal(True)).where(email_filter).order_by(EmailConfig.id),
        select(literal(3), user_email_permissions.c.user_id, user_email_permissions.c.email_id, empty_role, empty_flag).where(
            user_email_permissions.c.user_id.in_(member_ids)).order_by(user_email_permissions.c.user_id, user_email_permissions.c.email_id),
    ]
    selections = []
    for branch in branches:
        limited = branch.limit(MAX_SCOPE_ROWS+1).subquery()
        selections.append(select(*limited.c))
    combined = union_all(*selections).subquery()
    rows = db.session.execute(select(*combined.c).order_by(combined.c.kind, combined.c.uid, combined.c.related)
        .execution_options(summary_scope_projection=True)).all()
    if not rows or rows[0].kind != 0:
        return None
    counts = {}
    for row in rows:
        counts[row.kind] = counts.get(row.kind, 0)+1
        if counts[row.kind] > MAX_SCOPE_ROWS:
            # A truncated scope must never share a key with another scope.
            # Fall back to the original uncached loader for larger teams.
            return None
    return hashlib.sha256(json.dumps(['summary-scope-v1', [list(row) for row in rows]], separators=(',', ':')).encode()).hexdigest()
