"""Durable notification pause; no browser-controlled execution or process commands."""
from datetime import datetime


def notifications_paused():
    from models import RuntimeControl, db
    row=db.session.get(RuntimeControl,'notifications',populate_existing=True)
    return bool(row and row.paused)


def set_notifications_paused(paused, actor):
    from models import RuntimeControl, db
    if not actor.is_system_admin:raise PermissionError('SYSTEM_ADMIN_REQUIRED')
    if not isinstance(paused,bool):raise ValueError('INVALID_PAUSE_STATE')
    # The existing account-wide schedule lock serializes initial row creation.
    row=RuntimeControl.query.filter_by(key='notifications').with_for_update().first()
    if row is None:row=RuntimeControl(key='notifications');db.session.add(row)
    row.paused,row.updated_at,row.updated_by_id=paused,datetime.utcnow(),actor.id
    db.session.commit()
    return {'paused':row.paused,'updated_at':row.updated_at.isoformat()+'Z'}
