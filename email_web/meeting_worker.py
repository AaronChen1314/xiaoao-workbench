"""Database claims with a durable invocation boundary and fenced completion.

The caller supplies its Flask app: importing this module never imports app.py
or starts another thread. Unknown creates are held for administrator review.
"""
from __future__ import annotations
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, text
from sqlalchemy.orm import load_only
from idle_schedule import idle_recovery_delay
from meeting_provider import TencentMeetingProvider, MeetingProviderError

logger = logging.getLogger(__name__)
_worker_wakeup = threading.Event()


def _notify_lane_safe(lane: str):
    try:
        from pg_notify import notify_lane
        notify_lane(lane)
    except Exception:
        pass


def _parse_meeting_time(value: str):
    try:
        if not isinstance(value, str):
            return None
        parsed = datetime.fromisoformat((value or "").replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


def _lock_meeting_schedule(credential_id=None):
    from models import db
    if db.engine.dialect.name == "postgresql":
        db.session.execute(
            text("SELECT pg_advisory_xact_lock(9127341, :cred_key)"),
            {"cred_key": int(credential_id or 0)},
        )


def wake_worker():
    """Interrupt idle backoff after a local submission or completed kick."""
    _worker_wakeup.set()
    _notify_lane_safe("meeting")


def poll_delays():
    def seconds(name, default, upper):
        try:
            return max(1.0, min(float(os.environ.get(name, default)), upper))
        except (ValueError, OverflowError):
            return float(default)
    active = seconds('MEETING_WORKER_POLL_SECONDS', '2', 30)
    # A wake event is emitted for every user submission. Keep the fallback
    # check longer than Neon's five-minute scale-to-zero window so an empty
    # queue does not keep the database compute active indefinitely.
    return active, max(active, seconds('MEETING_WORKER_IDLE_SECONDS', '900', 900))


def maintenance_interval():
    """Return the bounded stale-task/outbox recovery interval in seconds."""
    try:
        return max(60.0, min(float(os.environ.get('MEETING_WORKER_MAINTENANCE_SECONDS', '900')), 900.0))
    except (ValueError, OverflowError):
        return 900.0


def recover_stale(now=None, lease_seconds=300):
    from models import MeetingBooking, db
    now = now or datetime.utcnow()
    cutoff = now - timedelta(seconds=lease_seconds)
    rows = (MeetingBooking.query.filter(MeetingBooking.status.in_(['creating', 'cancelling', 'updating', 'reconciling']),
            or_(MeetingBooking.claimed_at < cutoff, MeetingBooking.claimed_at.is_(None)))
            .options(load_only(MeetingBooking.id, MeetingBooking.status,
                               MeetingBooking.cancel_requested, MeetingBooking.invocation_started_at))
            .with_for_update(skip_locked=True).all())
    for booking in rows:
        if booking.status == 'reconciling':
            booking.status = 'cancel_failed' if booking.cancel_requested else 'remote_unknown'
            booking.error_code = 'VERIFY_INCONCLUSIVE'
        elif booking.status == 'creating':
            # Before the durable call marker it is safe to recover. Once marked,
            # even a crash before the actual network call must remain unknown.
            booking.status = 'pending' if booking.invocation_started_at is None else 'remote_unknown'
            booking.error_code = None if booking.status == 'pending' else 'REMOTE_UNKNOWN'
        elif booking.status == 'updating':
            booking.status = 'update_pending' if booking.invocation_started_at is None else 'remote_unknown'
            booking.error_code = None if booking.status == 'update_pending' else 'UPDATE_REMOTE_UNKNOWN'
        else:
            booking.status = 'cancel_pending' if booking.invocation_started_at is None else 'cancel_failed'
            booking.error_code = None if booking.status == 'cancel_pending' else 'CANCEL_REMOTE_UNKNOWN'
        booking.claim_token = None
        booking.updated_at = now
    db.session.commit()
    from meeting_notifications import enqueue_failure
    for booking in rows:
        if booking.status == 'remote_unknown': enqueue_failure(booking)
    return len(rows)


def claim_task(allow_create=False, preferred_id=None, *, on_pending=None):
    from models import MeetingBooking, MeetingCredential, MeetingSettings, db
    from flask import current_app
    from sqlalchemy import select
    from sqlalchemy.orm import aliased
    statuses = ['cancel_pending', 'update_pending'] + (['pending'] if allow_create else [])
    # This is only a cheap hint. The account lock and CAS below remain the
    # authoritative claim boundary when work actually exists.
    if not db.session.query(MeetingBooking.id).filter(MeetingBooking.status.in_(statuses)).first():
        db.session.rollback()
        return None
    if on_pending:
        on_pending()
    if db.engine.dialect.name == 'postgresql':
        # One claim boundary shared by every worker process.
        db.session.execute(text('SELECT pg_advisory_xact_lock(9127342)'))
    inflight_alias = aliased(MeetingBooking)
    in_flight = select(inflight_alias.id).where(
        inflight_alias.credential_id.is_not_distinct_from(MeetingBooking.credential_id),
        inflight_alias.status.in_(['creating', 'cancelling', 'updating', 'reconciling']),
    ).correlate(MeetingBooking).exists()
    query = db.session.query(MeetingBooking.id, MeetingBooking.status).filter(
        MeetingBooking.status.in_(statuses),
        ~in_flight,
    )
    if not current_app.testing:
        now = datetime.utcnow()
        previous = aliased(MeetingBooking)
        same_account = previous.credential_id.is_not_distinct_from(MeetingBooking.credential_id)
        uncertain = select(previous.id).where(
            same_account, previous.status.in_(["remote_unknown", "cancel_failed", "update_failed"]),
            previous.updated_at >= now - timedelta(minutes=10),
        ).correlate(MeetingBooking).exists()
        rate_limited = select(MeetingCredential.id).where(
            MeetingCredential.id == MeetingBooking.credential_id,
            MeetingCredential.rate_limited_until.isnot(None),
            MeetingCredential.rate_limited_until > now,
        ).correlate(MeetingBooking).exists()
        # Keep the platform's historical configured delay and enforce the
        # default delay independently for scoped credentials.
        configured = db.session.query(MeetingSettings.risk_cooldown_seconds).filter_by(id=1).scalar()
        cooldown = max(1, min(int(configured if configured is not None else 5), 300))
        query = query.filter(or_(MeetingBooking.status != "pending", (~uncertain) & (~rate_limited)))
        for wait, platform in ((cooldown, True), (5, False)):
            recent = select(previous.id).where(same_account,
                previous.invocation_started_at >= now - timedelta(seconds=wait),
            ).correlate(MeetingBooking).exists()
            in_group = MeetingBooking.credential_id.is_(None) if platform else MeetingBooking.credential_id.is_not(None)
            query = query.filter(or_(~in_group, ~recent))
    booking = None
    if preferred_id is not None:
        booking = query.filter_by(id=preferred_id).with_for_update(skip_locked=True).first()
    if booking is None:
        booking = query.order_by(MeetingBooking.created_at, MeetingBooking.id).with_for_update(skip_locked=True).first()
    if booking is None:
        db.session.rollback()
        return None
    original, token, booking_id = booking.status, str(uuid.uuid4()), booking.id
    status = {'pending':'creating','update_pending':'updating','cancel_pending':'cancelling'}[original]
    # CAS also protects SQLite test databases where FOR UPDATE is a no-op.
    changed = MeetingBooking.query.filter_by(id=booking_id, status=original).update({
        'status': status, 'claim_token': token, 'claimed_at': datetime.utcnow(),
        'updated_at': datetime.utcnow(), 'invocation_started_at': None}, synchronize_session=False)
    db.session.commit()
    return (booking_id, token, original) if changed == 1 else None


def prepare_invocation(claim):
    from models import MeetingBooking, MeetingAccess, MeetingCredential, User, db
    booking_id, token, original = claim
    booking = MeetingBooking.query.filter_by(id=booking_id, claim_token=token).with_for_update().first()
    if booking is None:
        db.session.rollback()
        return None
    if original == 'pending':
        user = db.session.get(User, booking.user_id)
        access = MeetingAccess.query.filter_by(user_id=booking.user_id, enabled=True).first()
        if booking.credential_id:
            from meeting_scope import can_book_with
            permitted = can_book_with(user, db.session.get(MeetingCredential, booking.credential_id))
        else:
            permitted = bool(user and user.is_active and (user.is_admin or access)
                             and (user.is_system_admin or (not user.is_admin and not user.effective_team
                                                          and user.parent_admin_id is None and not user.is_independent_user)))
        if booking.request_id.startswith('qq-'):
            from models import QQUserBinding
            permitted = permitted and bool(QQUserBinding.query.filter_by(user_id=booking.user_id, status='active').first())
        if booking.cancel_requested or not permitted or (booking.start_time <= datetime.utcnow() and not (booking.kind == 'instant' and booking.end_time > datetime.utcnow())):
            booking.status = 'cancelled' if booking.cancel_requested else 'failed'
            booking.error_code = None if booking.cancel_requested else ('ACCESS_REVOKED' if not permitted else 'START_TIME_PASSED')
            booking.cancelled_at = datetime.utcnow() if booking.cancel_requested else None
            booking.claim_token = None
            db.session.commit()
            if booking.status == 'failed':
                from meeting_notifications import enqueue_failure
                enqueue_failure(booking)
            return None
        if not booking.remote_subject:
            booking.remote_subject = booking.title[:195] + ' [CAY:' + str(uuid.uuid4()) + ']'
    elif not booking.provider_meeting_id:
        # Absence of an id is not evidence that no meeting exists.
        booking.status, booking.error_code = 'remote_unknown', 'REMOTE_UNKNOWN'
        booking.claim_token = None
        db.session.commit()
        return None
    invitees = []
    if os.environ.get('TMEET_INVITEES_ENABLED', 'false').lower() == 'true':
        invitees = [link.contact.tmeet_openid for link in getattr(booking, 'contact_links', [])
                    if getattr(link, 'contact', None) and link.contact.tmeet_openid]
    snapshot = dict(id=booking_id, token=token, original=original, title=booking.title if original == 'update_pending' else booking.remote_subject or booking.title,
                    start_time=booking.start_time, end_time=booking.end_time,
                    meeting_id=booking.provider_meeting_id, invitees=invitees,
                    credential_id=booking.credential_id, user_id=booking.user_id)
    booking.invocation_started_at = booking.updated_at = datetime.utcnow()
    db.session.commit()
    # Do not keep a database connection or transaction open during CLI I/O.
    return snapshot


def finish_success(snapshot, info):
    from models import MeetingBooking, MeetingCredential, db
    _lock_meeting_schedule(snapshot.get('credential_id'))
    booking = MeetingBooking.query.filter_by(id=snapshot['id'], claim_token=snapshot['token']).with_for_update().first()
    if booking is None:
        db.session.rollback()
        return False
    now = datetime.utcnow()
    if snapshot['original'] == 'update_pending':
        from models import MeetingChange
        booking.status = 'confirmed'
        booking.previous_start_time = booking.previous_end_time = None
        MeetingChange.query.filter_by(booking_id=booking.id,revision=booking.revision).update({'status':'applied'})
    elif snapshot['original'] == 'pending':
        booking.provider_meeting_id = str(info['meeting_id'])
        booking.provider_meeting_code = str(info['meeting_code'])
        booking.provider_join_url = info['join_url']
        booking.status = 'cancel_pending' if booking.cancel_requested else 'confirmed'
    else:
        booking.status, booking.cancelled_at = 'cancelled', now
    booking.claim_token = None
    booking.error_code = booking.error_message = None
    booking.updated_at = now
    if booking.credential_id:
        cred = db.session.get(MeetingCredential, booking.credential_id)
        if cred:
            cred.auth_status = 'authenticated'
            cred.last_success_at = now
            cred.last_checked_at = now
            cred.consecutive_failures = 0
            cred.rate_limited_until = None
            cred.last_error_code = None
            cred.last_error_message = None
    # QQ outbox insertion and provider completion are one durable transaction.
    # Losing the process after this commit cannot lose an invitation/reminder.
    from qq_notifications import enqueue as enqueue_qq, schedule_reminders as schedule_qq_reminders
    if snapshot['original'] == 'pending' and booking.status == 'confirmed':
        enqueue_qq(booking, 'booking_confirmed', commit=False)
        schedule_qq_reminders(booking, commit=False)
    elif snapshot['original'] == 'update_pending':
        enqueue_qq(booking, 'booking_changed', commit=False)
        schedule_qq_reminders(booking, commit=False)
    elif booking.status == 'cancelled':
        enqueue_qq(booking, 'booking_cancelled', commit=False)
    db.session.commit()
    from meeting_operations import audit
    audit("provider_success", f"预约 {booking.id} 官方 CLI 操作成功：{snapshot['original']}")
    if snapshot['original'] == 'pending' and booking.status == 'confirmed':
        from meeting_notifications import enqueue_confirmation
        enqueue_confirmation(booking)
    elif snapshot['original'] == 'update_pending':
        from meeting_notifications import enqueue
        enqueue(booking, 'booking_changed')
    elif snapshot['original'] != 'pending' and booking.status == 'cancelled':
        from meeting_notifications import enqueue
        enqueue(booking, 'booking_cancelled')
    _notify_lane_safe('notifications')
    return True


def finish_error(snapshot, exc):
    from models import MeetingBooking, db
    booking = MeetingBooking.query.filter_by(id=snapshot['id'], claim_token=snapshot['token']).with_for_update().first()
    if booking is None:
        db.session.rollback()
        return
    if snapshot['original'] == 'update_pending':
        from models import MeetingChange
        booking.status = 'remote_unknown' if exc.remote_unknown else 'update_failed'
        MeetingChange.query.filter_by(booking_id=booking.id,revision=booking.revision).update({'status':'unknown' if exc.remote_unknown else 'failed'})
    elif snapshot['original'] == 'pending':
        booking.status = 'remote_unknown' if exc.remote_unknown else 'failed'
    else:
        booking.status = 'cancel_failed'
    now = datetime.utcnow()
    booking.claim_token = None
    booking.error_code = ('UPDATE_REMOTE_UNKNOWN' if snapshot['original'] == 'update_pending' else 'CANCEL_REMOTE_UNKNOWN') if snapshot['original'] != 'pending' and exc.remote_unknown else exc.code
    # Provider error messages are controlled strings, never stderr/commands.
    booking.error_message = str(exc)
    booking.updated_at = now
    err_text = f"{exc.code or ''} {exc}"
    is_auth_error = exc.code in {'NOT_AUTHENTICATED', 'AUTH_EXPIRED', 'AUTH_ERROR'} or any(
        tok in err_text for tok in ('Not logged in', 'Session has expired', 'RefreshToken: expired', '授权已失效', '未授权')
    )
    is_rate_limit = exc.code in {'RATE_LIMITED', 'TENCENT_429'} or '429' in err_text or '限流' in err_text
    if booking.credential_id:
        from models import MeetingCredential
        cred = db.session.get(MeetingCredential, booking.credential_id)
        if cred:
            cred.last_checked_at = now
            cred.last_error_at = now
            cred.last_error_code = 'AUTH_EXPIRED' if is_auth_error else (exc.code or 'CLI_ERROR')
            cred.last_error_message = str(exc)[:255]
            if is_auth_error:
                cred.auth_status = 'expired'
            else:
                failures = int(cred.consecutive_failures or 0) + 1
                cred.consecutive_failures = failures
                if is_rate_limit:
                    backoff = min(900, 30 * (2 ** min(failures - 1, 5)))
                    cred.rate_limited_until = now + timedelta(seconds=backoff)
                elif failures >= 3:
                    backoff = min(600, 60 * (2 ** min(failures - 3, 4)))
                    cred.rate_limited_until = now + timedelta(seconds=backoff)
    elif is_auth_error:
        from models import MeetingSettings
        settings = db.session.get(MeetingSettings, 1)
        if settings and settings.auth_ok is not False:
            settings.auth_ok = False
    db.session.commit()
    if snapshot['original'] in {'pending','update_pending'}:
        from meeting_notifications import enqueue_failure
        enqueue_failure(booking)
    _notify_lane_safe('notifications')
    logger.warning("meeting_create_failed booking_id=%s code=%s", booking.id, exc.code)


def run_once(app, provider=None, *, allow_create=None, preferred_id=None, recover=True, on_pending=None):
    custom_provider = provider is not None
    default_provider = provider or TencentMeetingProvider()
    if allow_create is None:
        allow_create = os.environ.get('TMEET_CREATE_RETRY_SAFE', 'false').lower() == 'true'
    with app.app_context():
        from models import MeetingCredential, db
        from meeting_notifications import wake_mailer
        if not app.config.get('TENCENT_MEETING_ENABLED'):
            return False
        if recover: recover_stale()
        claim = claim_task(allow_create, preferred_id, on_pending=on_pending)
        if not claim:
            return False
        snapshot = prepare_invocation(claim)
        if snapshot is None:
            return True
        active_provider = default_provider
        scoped_cred = None
        if not custom_provider and snapshot.get('credential_id'):
            from meeting_scope import scoped_provider
            cred = db.session.get(MeetingCredential, snapshot['credential_id'])
            try:
                active_provider = scoped_provider(cred)
                scoped_cred = (cred.scope_type, cred.scope_id)
            except MeetingProviderError as exc:
                db.session.remove()
                finish_error(snapshot, exc)
                wake_mailer()
                return True
        db.session.remove()
        try:
            if snapshot['original'] == 'update_pending':
                if snapshot.get('invitees'):
                    active_provider.update_meeting(snapshot['meeting_id'], snapshot['title'], snapshot['start_time'], snapshot['end_time'], snapshot['invitees'])
                else:
                    active_provider.update_meeting(snapshot['meeting_id'], snapshot['title'], snapshot['start_time'], snapshot['end_time'])
                info = {}
            elif snapshot['original'] == 'pending':
                if snapshot.get('invitees'):
                    info = active_provider.create_meeting(snapshot['title'], snapshot['start_time'], snapshot['end_time'], snapshot['invitees'])
                else:
                    info = active_provider.create_meeting(snapshot['title'], snapshot['start_time'], snapshot['end_time'])
                # Protect against incomplete custom providers too.
                if not all(info.get(k) for k in ('meeting_id', 'meeting_code', 'join_url')):
                    raise MeetingProviderError('REMOTE_UNKNOWN', 'Incomplete create result', remote_unknown=True)
            else:
                active_provider.cancel_meeting(snapshot['meeting_id'])
                info = {}
        except MeetingProviderError as exc:
            finish_error(snapshot, exc)
            wake_mailer()
            return True
        # An unexpected exception or DB commit failure deliberately leaves the
        # durable marker intact; next recovery holds it as remote_unknown.
        finish_success(snapshot, info)
        if isinstance(active_provider, TencentMeetingProvider) and not app.testing:
            try:
                if scoped_cred:
                    from meeting_auth import _archive_scope_cli_state
                    _archive_scope_cli_state(*scoped_cred, credential_id=snapshot.get('credential_id'))
                else:
                    from meeting_auth import _archive_cli_state
                    _archive_cli_state()
            except Exception:
                logger.error('CLI credential archive failed; retrying on next successful operation')
        wake_mailer()
        db.session.remove()
        return True


def main(app, *, isolated=False):
    from worker_health import start as start_health, progress, ready
    qq_background = os.environ.get('QQ_BACKGROUND_WORKER', 'false').lower() == 'true'
    if isolated:start_health(['meeting'])
    elif qq_background: start_health(['meeting', 'mail'] + (['qq', 'secretary'] if app.config.get('QQ_ASSISTANT_ENABLED') else []))
    from meeting_notifications import start_mailer
    if not isolated:start_mailer(app)
    # QQ timing is owned by the independent deployed background process.
    # Enabling the new UI must not silently add another daemon in Gunicorn.
    if not isolated and os.environ.get('QQ_BACKGROUND_WORKER', 'false').lower() == 'true':
        from qq_notifications import start_worker as start_qq_worker
        start_qq_worker(app)
    with app.app_context():
        from meeting_auth import _restore_cli_state
        _restore_cli_state()
    ready()
    delay, idle_limit = poll_delays()
    maintenance_seconds = maintenance_interval()
    idle_delay = delay
    pending = False
    def mark_pending():
        nonlocal pending
        pending = True
    next_recovery = 0
    next_verify = 0
    next_archive = 0
    while True:
        progress('meeting')
        # Clear before doing work so a submission during the cycle is retained.
        _worker_wakeup.clear()
        pending = False
        try:
            recovery = time.monotonic() >= next_recovery
            worked = run_once(app, recover=recovery, on_pending=mark_pending)
            if recovery: next_recovery = time.monotonic() + maintenance_seconds
            if time.monotonic() >= next_archive:
                next_archive = time.monotonic() + maintenance_seconds
                with app.app_context():
                    from meeting_operations import archive_finished_meetings
                    archive_finished_meetings()
            if not worked and time.monotonic() >= next_verify:
                with app.app_context():
                    from meeting_operations import reconcile_one, repair_outbox
                    repair_outbox()
                    reconcile_one({'_lock_meeting_schedule':_lock_meeting_schedule,'parse_meeting_time':_parse_meeting_time})
                next_verify = time.monotonic() + maintenance_seconds
        except Exception:
            # Keep the loop alive after a DB/CLI incident; do not log secrets.
            logger.error('Meeting worker cycle failed; durable task state retained')
            worked = False
        if not worked:
            wait = delay if pending else idle_delay
            if not pending and idle_delay >= idle_limit:
                wait = idle_recovery_delay(idle_limit)
            progress('meeting', wait)
            signalled = _worker_wakeup.wait(wait)
            idle_delay = delay if signalled or pending else min(idle_limit, idle_delay * 2)
        else:
            idle_delay = delay


if __name__ == '__main__':
    from app import app
    main(app)
