"""Bounded read-only reconciliation and administrator operations."""
import csv
import hashlib
import io
import json
import os
import shutil
import uuid
from datetime import datetime, timedelta
from flask import abort, flash, jsonify, render_template, request, Response
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.orm import selectinload
from itsdangerous import BadData, URLSafeTimedSerializer


def audit(action, message, user=None):
    from models import LogManager
    LogManager.add_log(user, action='meeting_'+action, status='info', message=message, module='meeting', target_object='腾讯会议管理')


def verify_remote(booking_id, api, provider=None, automatic=False):
    from models import db, MeetingBooking, MeetingCredential
    from meeting_provider import TencentMeetingProvider, MeetingProviderError
    pre_cred_id = db.session.query(MeetingBooking.credential_id).filter_by(id=booking_id).scalar()
    lock_fn = api['_lock_meeting_schedule']
    try:
        lock_fn(pre_cred_id)
    except TypeError:
        lock_fn()
    booking = MeetingBooking.query.filter_by(id=booking_id).with_for_update().first()
    if not booking or booking.status not in {'remote_unknown','cancel_failed','update_failed'}:
        db.session.rollback(); return {'error':'该记录无需核实或正在处理'},409
    if MeetingBooking.query.filter(
        MeetingBooking.credential_id.is_not_distinct_from(booking.credential_id),
        MeetingBooking.status.in_(['creating','cancelling','updating','reconciling']),
    ).first():
        db.session.rollback(); return {'error':'账号正在处理其他任务'},409
    now = datetime.utcnow()
    if automatic and (booking.verify_attempts >= 3 or (booking.verified_at and booking.verified_at > now-timedelta(minutes=10))):
        db.session.rollback(); return {'error':'核实冷却中'},409
    token, original = str(uuid.uuid4()), booking.status
    booking.status='reconciling'; booking.claim_token=token; booking.claimed_at=now
    booking.verified_at=now; booking.verify_attempts+=1
    data = dict(remote_id=booking.provider_meeting_id, subject=booking.remote_subject, changed=bool(booking.previous_start_time), title=booking.title,
                start=booking.start_time,end=booking.end_time,error=booking.error_code)
    credential_id = booking.credential_id
    db.session.commit()
    try:
        if provider is None and credential_id is not None:
            from meeting_scope import scoped_provider
            provider = scoped_provider(db.session.get(MeetingCredential, credential_id), timeout=15)
        provider = provider or TencentMeetingProvider(timeout=15)
        db.session.remove()
        if data['remote_id']:
            info=provider.get_meeting(data['remote_id'])
        else:
            if not data['subject']: raise MeetingProviderError('VERIFY_INCONCLUSIVE','缺少唯一标识，需人工核实')
            matches=[m for m in provider.list_meetings(data['start'],data['end']) if m.get('subject')==data['subject']]
            if len(matches)!=1: raise MeetingProviderError('VERIFY_INCONCLUSIVE','没有唯一匹配，保留待核实状态')
            info=provider._info({'data':{'meeting_info_list':matches}})
        if original == 'cancel_failed':
            if not data['remote_id'] or str(info['meeting_id']) != str(data['remote_id']):
                raise MeetingProviderError('VERIFY_INCONCLUSIVE', '无法确认远端会议标识')
            state = info.get('status')
            if state in ('已取消', 'MEETING_STATE_CANCELLED'):
                from meeting_worker import finish_success
                if not finish_success({'id': booking_id, 'token': token, 'original': 'cancel_pending'}, info):
                    return {'error': '记录已被更新'}, 409
                return {'status': 'cancelled', 'message': '腾讯会议已确认取消'}, 200
            if state in ('已结束', 'MEETING_STATE_ENDED'):
                raise MeetingProviderError('CANCEL_NOT_COMPLETED', '腾讯会议已结束，取消未生效')
            if state in ('待开始', '进行中', 'MEETING_STATE_INIT', 'MEETING_STATE_STARTED'):
                raise MeetingProviderError('CANCEL_NOT_COMPLETED', '腾讯会议仍保留此预约，取消尚未生效')
            raise MeetingProviderError('VERIFY_INCONCLUSIVE', '腾讯会议尚未确认取消结果')
        if data['changed'] and info.get('subject')!=data['title']:
            raise MeetingProviderError('VERIFY_SUBJECT_MISMATCH','远端主题未确认，需人工核实')
        start=api['parse_meeting_time'](str(info['start_time']))
        end=api['parse_meeting_time'](str(info['end_time']))
        if abs((start-data['start']).total_seconds())>1 or abs((end-data['end']).total_seconds())>1:
            raise MeetingProviderError('VERIFY_WINDOW_MISMATCH','远端时间不一致，需人工核实')
        booking=MeetingBooking.query.filter_by(id=booking_id,claim_token=token).with_for_update().first()
        if not booking: return {'error':'记录已被更新'},409
        booking.provider_meeting_id=str(info['meeting_id']);booking.provider_meeting_code=str(info['meeting_code']);booking.provider_join_url=info['join_url']
        booking.status='confirmed';booking.claim_token=None;booking.error_code=booking.error_message=None
        booking.previous_start_time=booking.previous_end_time=None;booking.updated_at=now
        if credential_id is not None:
            cred = db.session.get(MeetingCredential, credential_id)
            if cred:
                cred.last_success_at = now
                cred.last_checked_at = now
                cred.consecutive_failures = 0
                cred.rate_limited_until = None
                cred.last_error_code = None
                cred.last_error_message = None
        db.session.commit()
        from meeting_notifications import enqueue
        enqueue(booking,'booking_changed' if data['changed'] else 'booking_confirmed')
        audit('verify',f'预约 {booking_id} 只读核实成功')
        return {'status':'confirmed','message':'只读查询已确认远端会议'},200
    except Exception as exc:
        booking=MeetingBooking.query.filter_by(id=booking_id,claim_token=token).first()
        code=exc.code if isinstance(exc,MeetingProviderError) else 'VERIFY_UNAVAILABLE'
        message=str(exc) if isinstance(exc,MeetingProviderError) else '核实暂不可用，未重复操作远端会议'
        if booking:
            booking.status=original;booking.claim_token=None;booking.error_code=code;booking.error_message=message
            db.session.commit()
        return {'error':message,'code':code},409



def expire_stale_unknown(now=None, grace_hours=None):
    """Release calendar occupancy for old unknown tasks without a remote id.

    Records are retained for administrator audit. Tasks with a remote id are
    never auto-expired because doing so could hide a live Tencent meeting.
    """
    from models import MeetingBooking, db
    now = now or datetime.utcnow()
    if grace_hours is None:
        grace_hours = max(1, min(int(os.environ.get("MEETING_UNKNOWN_EXPIRY_HOURS", "72")), 720))
    cutoff = now - timedelta(hours=grace_hours)
    rows = MeetingBooking.query.filter(
        MeetingBooking.status.in_(["remote_unknown", "cancel_failed", "update_failed"]),
        MeetingBooking.provider_meeting_id.is_(None),
        MeetingBooking.end_time < cutoff,
    ).with_for_update(skip_locked=True).all()
    for booking in rows:
        booking.status = "failed"
        booking.error_code = "UNKNOWN_EXPIRED"
        booking.error_message = "远端结果长期无法确认，已自动释放本地时间占用；管理员仍可查看记录"
        booking.hidden_at = booking.hidden_at or now
        booking.claim_token = None
        booking.updated_at = now
    if rows:
        db.session.commit()
    return len(rows)
def reconcile_one(api):
    from models import MeetingBooking
    now=datetime.utcnow()
    row=MeetingBooking.query.with_entities(MeetingBooking.id).filter(MeetingBooking.status.in_(['remote_unknown','cancel_failed','update_failed']),
        MeetingBooking.verify_attempts<3, MeetingBooking.updated_at<now-timedelta(minutes=2),
        (MeetingBooking.verified_at.is_(None)) | (MeetingBooking.verified_at<now-timedelta(minutes=10)))\
        .order_by(MeetingBooking.updated_at).first()
    if not row: return False
    verify_remote(row.id,api,automatic=True)
    return True


def mail_health():
    from models import db, MeetingNotification
    now=datetime.utcnow()
    counts=dict(db.session.query(MeetingNotification.status,func.count(MeetingNotification.id)).filter(MeetingNotification.channel == 'email').group_by(MeetingNotification.status).all())
    overdue=MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.status.in_(['pending','retry']),
        MeetingNotification.scheduled_at<now-timedelta(minutes=1)).count()
    from meeting_mail_http import configured,provider
    return {'provider':provider(),'configured':configured() if provider()!='smtp' else bool(os.environ.get('ALERT_SMTP_USERNAME') and os.environ.get('ALERT_SMTP_AUTH_CODE')),
        'enabled':os.environ.get('MEETING_EMAIL_NOTIFICATION_ENABLED','false').lower()=='true',
        'counts':counts,'overdue':overdue,'delivery_target_seconds':60,
        'notice':'60 秒为服务运行时的发送目标，SMTP 接收和收件箱投递时间可能更长'}


def monitor_mail():
    # Normal meeting mail is intentionally disabled. Do not turn old outbox
    # rows into recurring meeting_mail_alert audit entries in this mode.
    if os.environ.get('MEETING_EMAIL_NOTIFICATION_ENABLED', 'false').lower() != 'true':
        return
    from models import db, AuditLog, MeetingNotification
    health=mail_health()
    if not (health['overdue'] or health['counts'].get('failed') or health['counts'].get('delivery_unknown')): return
    if AuditLog.query.filter(AuditLog.action=='meeting_mail_alert',AuditLog.requested_at>datetime.utcnow()-timedelta(hours=1)).first(): return
    audit('mail_alert',f"邮件需检查：超时 {health['overdue']}，失败 {health['counts'].get('failed',0)}，投递待核实 {health['counts'].get('delivery_unknown',0)}")
    # Use the existing idempotent administrator notification outbox. Never recurse on alert failures.
    row=MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.event.notin_(['booking_failed','mail_delivery_alert']),MeetingNotification.status.in_(['pending','retry','failed','delivery_unknown'])).order_by(MeetingNotification.id).first()
    if row:
        from meeting_notifications import enqueue_failure
        enqueue_failure(row.booking,event="mail_delivery_alert")


def repair_outbox():
    from models import NoticePlan
    from models import MeetingBooking, MeetingNotification, db
    from meeting_notifications import enqueue
    # Bounded compensation for a crash between the booking commit and outbox commit.
    for status,event in [('confirmed','booking_confirmed'),('cancelled','booking_cancelled')]:
        rows=MeetingBooking.query.with_entities(MeetingBooking.id).filter(MeetingBooking.status==status,
            ~NoticePlan.query.filter(NoticePlan.booking_id==MeetingBooking.id).exists(),
            MeetingBooking.updated_at>datetime.utcnow()-timedelta(minutes=15),
            ~MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.booking_id==MeetingBooking.id,
                MeetingNotification.event.in_([event,'booking_changed'] if status=='confirmed' else [event]),MeetingNotification.revision==MeetingBooking.revision).exists())\
            .order_by(MeetingBooking.id).limit(20).all()
        for row in rows:
            booking = db.session.get(MeetingBooking, row.id)
            if booking is not None:
                enqueue(booking,event)


def historical_meeting_query(cutoff=None):
    """Return only meetings safe to remove from historical storage."""
    from models import MeetingBooking
    cutoff = cutoff or datetime.utcnow()
    return MeetingBooking.query.filter(
        MeetingBooking.status.in_(['confirmed', 'cancelled', 'failed']),
        MeetingBooking.start_time <= cutoff,
        MeetingBooking.end_time <= cutoff,
        MeetingBooking.claim_token.is_(None),
        # Expiry releases calendar occupancy but does not confirm the remote result.
        func.coalesce(MeetingBooking.error_code, '') != 'UNKNOWN_EXPIRED',
    )


def archive_finished_meetings(now=None):
    """Hide settled bookings after 72 hours without changing remote state."""
    from models import MeetingBooking, db
    now = now or datetime.utcnow()
    rows = (
        historical_meeting_query(now - timedelta(days=3))
        .filter(MeetingBooking.hidden_at.is_(None))
        .order_by(MeetingBooking.end_time, MeetingBooking.id)
        .limit(100)
        .with_for_update(skip_locked=True)
        .all()
    )
    for booking in rows:
        booking.hidden_at = now
    if rows:
        db.session.commit()
    return len(rows)


def history_snapshot(rows):
    """Bind confirmation to the exact records and versions shown in the preview."""
    values = [(b.id, b.status, b.revision, b.start_time.isoformat(),
               b.end_time.isoformat(), b.updated_at.isoformat()) for b in rows]
    return hashlib.sha256(json.dumps(values, separators=(',', ':')).encode()).hexdigest()


def purge_historical_meetings(rows):
    """Delete locked, confirmed historical rows in the caller's transaction."""
    from models import MeetingBooking, MeetingChange, MeetingNotification, MeetingRecipient, MeetingSeries, QQActionRequest, QQNotificationDelivery, MeetingContactLink
    if not rows:
        return 0
    booking_ids = [row.id for row in rows]
    series_ids = {row.series_id for row in rows if row.series_id is not None}
    # Explicitly remove dependent rows because these legacy foreign keys do
    # not all use ON DELETE CASCADE in existing deployments.
    deleted = 0
    for offset in range(0, len(booking_ids), 500):
        batch = booking_ids[offset:offset + 500]
        QQActionRequest.query.filter(QQActionRequest.booking_id.in_(batch)).update({'booking_id':None},synchronize_session=False)
        for model in (QQNotificationDelivery, MeetingContactLink):
            model.query.filter(model.booking_id.in_(batch)).delete(synchronize_session=False)
        for model in (MeetingNotification, MeetingRecipient, MeetingChange):
            model.query.filter(model.booking_id.in_(batch)).delete(synchronize_session=False)
        deleted += MeetingBooking.query.filter(MeetingBooking.id.in_(batch)).delete(synchronize_session=False)
    series_ids = sorted(series_ids)
    for offset in range(0, len(series_ids), 500):
        MeetingSeries.query.filter(
            MeetingSeries.id.in_(series_ids[offset:offset + 500]),
            ~MeetingBooking.query.filter(MeetingBooking.series_id == MeetingSeries.id).exists(),
        ).delete(synchronize_session=False)
    return int(deleted or 0)


def register(app, api):
    from models import db, MeetingBooking, MeetingChange, MeetingNotification, QQNotificationDelivery, Team, User

    def admin():
        if not current_user.is_system_admin: abort(403)

    from meeting_scope import active_team, availability, booking_scope, can_manage_team, canonical_team_owners, credential_for, team_booking_scope, team_credentials, team_permission
    from models import MeetingCredential, TeamMembership

    def overview_access():
        if request.args.get("scope") in {"mine", "legacy_mine"} and current_user.is_active:
            return
        team = active_team(current_user)
        if not (can_manage_team(current_user, team) or current_user.is_system_admin or (not team and current_user.is_admin)):
            if not team or not team_permission(current_user, team, 'team.overview.view'):
                abort(403)

    def overview_id(value):
        if len(value) > 10 or not value.isascii() or not value.isdecimal() or not 0 < int(value) <= 2**31 - 1:
            abort(400, description='筛选编号无效。')
        return int(value)

    def attention(team):
        from models import NoticeJob
        problem = MeetingBooking.status.in_(["failed", "cancel_failed", "remote_unknown", "update_failed"])
        if not team:
            return problem
        failed = NoticeJob.query.filter(NoticeJob.team_id == team.id,
            NoticeJob.booking_id == MeetingBooking.id, NoticeJob.state.in_(["failed", "unknown"])).exists()
        return db.or_(problem, failed)

    def filtered():
        scope = request.args.get("scope")
        team = active_team(current_user)
        can_team_manage = bool(team and can_manage_team(current_user, team))
        if scope == "legacy_mine":
            q = MeetingBooking.query.filter_by(user_id=current_user.id, credential_id=None)
        elif scope == "mine":
            q = booking_scope(MeetingBooking.query, current_user).filter_by(user_id=current_user.id, hidden_at=None)
        elif can_team_manage or (team and team_permission(current_user, team, 'team.overview.view')):
            q = team_booking_scope(MeetingBooking.query, current_user, include_all_team_credentials=True)
        else:
            q = booking_scope(MeetingBooking.query, current_user)
        if request.args.get("credential_id"):
            req_cred_id = overview_id(request.args["credential_id"])
            if team and scope not in ("mine","legacy_mine"):
                allowed_cred_ids = {c.id for c in team_credentials(team, include_disabled=True)}
            else:
                active_cred = credential_for(current_user)
                allowed_cred_ids = {active_cred.id} if active_cred else set()
            if req_cred_id not in allowed_cred_ids:
                abort(403, description='无权查看其他团队或未授权账号的会议记录。')
            q = q.filter_by(credential_id=req_cred_id)
        term = request.args.get("q", "").strip()[:100]
        if term:
            pattern = "%" + term + "%"
            q = q.filter(db.or_(MeetingBooking.title.ilike(pattern), MeetingBooking.provider_meeting_code.ilike(pattern),
                MeetingBooking.user.has(db.or_(User.display_name.ilike(pattern),User.username.ilike(pattern)))))
        for key in ['status', 'user_id']:
            value = request.args.get(key)
            if value:
                q = q.filter(getattr(MeetingBooking, key) == (overview_id(value) if key == 'user_id' else value))
        kind = request.args.get('kind')
        if kind == 'series':
            q = q.filter(MeetingBooking.series_id.isnot(None))
        elif kind == 'scheduled':
            q = q.filter_by(kind='scheduled', series_id=None)
        elif kind == 'instant':
            q = q.filter_by(kind='instant')
        admin_id=request.args.get('admin_id')
        if admin_id:
            owner_id = overview_id(admin_id)
            if not current_user.is_system_admin and owner_id not in current_user.managed_owner_ids():
                abort(403, description='该团队超出当前管理范围。')
            members = (User.id == owner_id) | (User.parent_admin_id == owner_id)
            if app.config.get('TEAM_HANDOFF_ENABLED'):
                owner_teams = Team.query.filter(
                    Team.status == 'active',
                    (Team.primary_admin_id == owner_id) | (Team.backup_admin_id == owner_id),
                ).all()
                team_ids = [t.id for t in owner_teams]
                admin_user_ids = {aid for t in owner_teams for aid in t.admin_ids()}
                if team_ids:
                    extra_ids = TeamMembership.query.with_entities(TeamMembership.user_id).filter(
                        TeamMembership.team_id.in_(team_ids)
                    )
                    members = members | User.team_id.in_(team_ids) | User.id.in_(extra_ids)
                if admin_user_ids:
                    members = members | User.id.in_(admin_user_ids)
            q = q.filter(MeetingBooking.user_id.in_(User.query.with_entities(User.id).filter(members)))
        for key,op in [('from','ge'),('to','lt')]:
            if request.args.get(key):
                try: d=datetime.fromisoformat(request.args[key])-timedelta(hours=8)
                except ValueError: abort(400)
                q=q.filter(MeetingBooking.start_time>=d if op=='ge' else MeetingBooking.start_time<d+timedelta(days=1))
        period = request.args.get("period")
        now = datetime.utcnow()
        today = (now + timedelta(hours=8)).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(hours=8)
        if period == "today":
            q = q.filter(MeetingBooking.start_time < today + timedelta(days=1), MeetingBooking.end_time > today)
        elif period == "next":
            q = q.filter(MeetingBooking.end_time > now, MeetingBooking.status.notin_(["failed", "cancelled"]))
        elif period == "past":
            q = q.filter(MeetingBooking.end_time <= now)
        elif period == "issues":
            q = q.filter(attention(team))
        elif period:
            abort(400)
        return q.filter(MeetingBooking.archived_at.is_(None))

    @app.post('/admin/meetings/<int:booking_id>/archive-local')
    @login_required
    def archive_local(booking_id):
        from flask import redirect, url_for
        from models import LogManager
        if not current_user.is_active:
            abort(403)
        team = active_team(current_user)
        system = current_user.is_system_admin
        if not system and not can_manage_team(current_user, team):
            abort(403)
        if request.form.get("confirm") != str(booking_id):
            abort(400)
        q = MeetingBooking.query.filter_by(id=booking_id)
        if not system:
            q = team_booking_scope(q,current_user,include_all_team_credentials=True)
        booking = q.with_for_update().first()
        if not booking:
            abort(404)
        if not booking.archived_at:
            booking.archived_at = datetime.utcnow()
            LogManager.add_log(current_user,action="meeting_archive_local",module="meeting",
                target_object=f"booking:{booking.id}",status="success",commit=False,
                message=f"归档本地记录 #{booking.id}，状态 {booking.status}，未取消远端会议")
        db.session.commit()
        flash("本地记录已归档。远端会议和已安排的执行任务保持不变。","success")
        return redirect(url_for("meeting_overview"))

    @app.route('/admin/meeting-overview')
    @login_required
    def meeting_overview():
        overview_access()
        page=max(1,request.args.get('page',1,type=int))
        from meeting_management import statistics
        q = filtered()
        now = datetime.utcnow()
        stats = statistics({}, query=q, breakdown_limit=30)
        from sqlalchemy import case
        upcoming = db.and_(MeetingBooking.end_time > now, MeetingBooking.status.notin_(["failed","cancelled"]))
        rows = (q.options(selectinload(MeetingBooking.user))
                .order_by(case((upcoming, 0), else_=1), case((upcoming, MeetingBooking.start_time)),
                          MeetingBooking.start_time.desc(), MeetingBooking.id.desc())
                .offset((page - 1) * 50).limit(50).all())
        page_ids = [b.id for b in rows]
        changes = {}
        for change in MeetingChange.query.filter(MeetingChange.booking_id.in_(page_ids)).order_by(MeetingChange.id.desc()):
            changes.setdefault(change.booking_id, []).append(change)
        from models import NoticePlan
        team = active_team(current_user)
        descriptions = {p.booking_id:p.settings.get("description") for p in NoticePlan.query.filter(
            NoticePlan.team_id == team.id, NoticePlan.booking_id.in_(page_ids))} if team else {}
        team_creds = team_credentials(team, include_disabled=True) if team else []
        if request.args.get("scope") in ("mine","legacy_mine"):
            active = credential_for(current_user)
            team_creds = [active] if active else []
        accounts = {c.id:c.account_label for c in team_creds}
        issue_count = q.filter(attention(team)).count()
        upcoming_count = q.filter(MeetingBooking.start_time > now,
            MeetingBooking.status.in_(["pending", "creating", "confirmed", "update_pending", "updating"])).count()
        active_ids = q.with_entities(MeetingBooking.id)
        recent_updates = (db.session.query(MeetingChange, MeetingBooking.title)
            .join(MeetingBooking, MeetingBooking.id == MeetingChange.booking_id)
            .filter(MeetingChange.booking_id.in_(active_ids))
            .order_by(MeetingChange.created_at.desc()).limit(5).all())
        qq_counts = dict(db.session.query(QQNotificationDelivery.status, func.count(QQNotificationDelivery.id))
            .filter(QQNotificationDelivery.booking_id.in_(active_ids)).group_by(QQNotificationDelivery.status).all())
        mail, health = [], None
        if app.config.get('MEETING_EMAIL_NOTIFICATION_ENABLED'):
            mail = (MeetingNotification.query.filter_by(channel='email')
                    .filter(MeetingNotification.booking_id.in_(q.with_entities(MeetingBooking.id)))
                    .order_by(MeetingNotification.id.desc()).limit(50).all())
            if current_user.is_system_admin:
                health = mail_health()
        active_teams = Team.query.filter_by(status='active').all() if app.config.get('TEAM_HANDOFF_ENABLED') else []
        admin_query = User.query.filter(User.role.in_(['admin','system_admin']), User.is_active_flag.is_(True))
        if not current_user.is_system_admin:
            admin_query = admin_query.filter(User.id.in_(current_user.managed_owner_ids()))
        admins = canonical_team_owners(admin_query.order_by(User.username).all(), active_teams=active_teams)
        team_names = {}
        if app.config.get('TEAM_HANDOFF_ENABLED'):
            team_names = {t.primary_admin_id: t.name for t in active_teams if t.primary_admin_id}
        filters = {key: request.args[key] for key in ('q', 'admin_id', 'user_id', 'kind', 'status', 'from', 'to', 'credential_id', 'scope', 'period')
                   if request.args.get(key)}
        from models import NoticeJob
        notice_counts = {}
        if team:
            states = db.session.query(NoticeJob.booking_id, NoticeJob.state, db.func.count()).filter(
                NoticeJob.team_id==team.id, NoticeJob.booking_id.in_([b.id for b in rows]),
                NoticeJob.state!="obsolete").group_by(NoticeJob.booking_id,NoticeJob.state)
            for bid,state,n in states:
                label = dict(sent="已发",pending="待发",failed="失败",unknown="待核实",skipped="跳过",sending="发送中").get(state,state)
                notice_counts[bid]=(notice_counts.get(bid,"")+" "+label+str(n)).strip()
        return render_template('meeting_overview.html', notice_counts=notice_counts, bookings=rows, mail=mail, health=health, filters=filters,
                               page=page, total=stats['totals']['count'], stats=stats, admins=admins,
                               team_names=team_names, now=now, upcoming_count=upcoming_count,
                               issue_count=issue_count, changes=changes, accounts=accounts, descriptions=descriptions, credential=credential_for(current_user),
                               team_credentials=team_creds,
                               can_manage=can_manage_team(current_user, team) or current_user.is_system_admin,
                               legacy_archive=request.args.get("scope") == "legacy_mine", recent_updates=recent_updates,
                               qq_sent=qq_counts.get("sent", 0), team=team,
                               meeting_issue=availability(current_user),
                               can_bind=can_manage_team(current_user, team),
                               personal_clear=api["meeting_access_allowed"](current_user))

    @app.route('/admin/meeting-export')
    @login_required
    def meeting_export():
        overview_access()
        query = filtered()
        def generate():
            yield '\ufeff'
            buf=io.StringIO(); writer=csv.writer(buf)
            writer.writerow(['编号','预约人','主题','开始（北京时间）','结束（北京时间）','会议号','状态','系列'])
            yield buf.getvalue();buf.seek(0);buf.truncate()
            for b in query.options(selectinload(MeetingBooking.user)).order_by(MeetingBooking.id).yield_per(200):
                safe=lambda v: "'"+str(v) if str(v).startswith(('=','+','-','@')) else str(v)
                writer.writerow([b.id,safe(b.user.username),safe(b.title),b.start_time+timedelta(hours=8),b.end_time+timedelta(hours=8),b.provider_meeting_code or '',b.status,b.series_id or ''])
                yield buf.getvalue();buf.seek(0);buf.truncate()
        from flask import stream_with_context
        audit('export','导出会议总览',current_user)
        return Response(stream_with_context(generate()),mimetype='text/csv',headers={'Content-Disposition':'attachment; filename=meetings.csv'})

    @app.route('/admin/meeting-mail/health',methods=['GET','POST'])
    @login_required
    def meeting_mail_health():
        admin();result=mail_health()
        if request.method=='POST':
            from meeting_notifications import smtp_probe
            result['smtp']=smtp_probe() if result['provider']=='smtp' else ('HTTP_CONFIG_READY' if result['configured'] else 'HTTP_MAIL_CONFIG_INCOMPLETE')
            audit('smtp_check','SMTP 检查：'+result['smtp'],current_user)
        return jsonify(result)



    @app.route('/admin/meeting/bookings/bulk-cancel', methods=['POST'])
    @login_required
    def meeting_bulk_cancel():
        admin()
        data=request.get_json(silent=True) or request.form
        raw=data.get('booking_ids', []) if hasattr(data,'get') else []
        if isinstance(raw,str): raw=[x for x in raw.split(',') if x.strip()]
        try: ids=sorted({int(x) for x in raw})
        except (TypeError,ValueError): return jsonify(error='会议编号无效'),400
        if not ids or len(ids)>100: return jsonify(error='一次最多选择 100 场会议'),400
        api['_lock_meeting_schedule'](); now=datetime.utcnow()
        rows=booking_scope(MeetingBooking.query.filter(MeetingBooking.id.in_(ids)), current_user).with_for_update().all()
        if len(rows) != len(ids):
            return jsonify(error='存在不属于当前会议账号的会议，未取消任何预约'), 403
        changed=[]; skipped=[]
        for booking in rows:
            if booking.status in {'remote_unknown','reconciling','cancel_failed','update_failed','cancelled','cancelling'}:
                skipped.append(booking.id); continue
            if booking.start_time <= now:
                skipped.append(booking.id); continue
            if booking.status == 'pending' or (booking.status=='failed' and not booking.invocation_started_at):
                booking.status='cancelled'; booking.cancel_requested=True; booking.cancelled_at=now
            elif booking.status in {'creating','confirmed','cancel_pending'}:
                booking.cancel_requested=True
                if booking.status=='confirmed': booking.status='cancel_pending'
                elif booking.status=='cancel_pending': pass
            else:
                skipped.append(booking.id); continue
            booking.updated_at=now; changed.append(booking.id)
        db.session.commit()
        if changed:
            api['_kick_inline_meeting_worker']()
        audit('bulk_cancel',f'管理员批量取消会议：{len(changed)} 场',current_user)
        return jsonify(changed=changed,skipped=skipped)


    def history_signer():
        return URLSafeTimedSerializer(app.secret_key, salt='admin-meeting-history-clear')

    @app.route('/admin/meeting/history/clear-preview', methods=['GET'])
    @login_required
    def preview_all_meeting_history():
        admin()
        cutoff = datetime.utcnow()
        rows = historical_meeting_query(cutoff).with_entities(
            MeetingBooking.id, MeetingBooking.status, MeetingBooking.revision,
            MeetingBooking.start_time, MeetingBooking.end_time, MeetingBooking.updated_at,
        ).order_by(MeetingBooking.id).all()
        token = history_signer().dumps(dict(user_id=current_user.id,
            cutoff=cutoff.isoformat(), count=len(rows), snapshot=history_snapshot(rows)))
        response = jsonify(candidate_count=len(rows), confirmation_token=token)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.route('/admin/meeting/history/clear', methods=['POST'])
    @login_required
    def clear_all_meeting_history():
        admin()
        data = request.get_json(silent=True)
        try:
            token = data.get('confirmation_token') if isinstance(data, dict) else None
            preview = history_signer().loads(token or '', max_age=300)
            if preview['user_id'] != current_user.id:
                raise ValueError('wrong administrator')
            cutoff = datetime.fromisoformat(preview['cutoff'])
        except (BadData, ValueError, KeyError, TypeError):
            return jsonify(error='清理确认无效或已过期，请重新确认数量。'), 400
        try:
            api['_lock_meeting_schedule']()
            rows = historical_meeting_query(cutoff).order_by(MeetingBooking.id).with_for_update().all()
            if len(rows) != preview['count'] or history_snapshot(rows) != preview['snapshot']:
                db.session.rollback()
                return jsonify(error='待清理会议已发生变化，请重新确认数量。'), 409
            deleted_count = purge_historical_meetings(rows)
            from models import LogManager
            LogManager.add_log(current_user, action='meeting_history_clear', status='info',
                message=f'系统管理员一键清除历史会议：确认 {preview["count"]} 场，实际清除 {deleted_count} 场；范围：全站历史会议',
                ip_address=request.remote_addr, commit=False)
            db.session.commit()
        except Exception:
            db.session.rollback()
            app.logger.exception('Administrator meeting history cleanup failed')
            return jsonify(error='清除失败，本次操作已回滚，请稍后重试。'), 500
        message = f'已清除 {deleted_count} 场历史会议。未来预约、进行中、待处理和待核实会议均保留。'
        flash(message, 'success')
        return jsonify(deleted_count=deleted_count, candidate_count=preview['count'], message=message)


    @app.route('/health/ready')
    def meeting_ready():
        from sqlalchemy import text
        from database_health import record, snapshot
        db_ok = False
        try:
            db.session.execute(text('SELECT 1'))
            db_ok = True
        except Exception:
            try:
                db.session.rollback()
            except Exception:
                pass
            db_ok = False
        record(db_ok)
        result = snapshot()
        result['check_mode'] = 'active'
        result['database'] = db_ok
        result['status'] = 'ready' if db_ok else 'unavailable'
        response = jsonify(result)
        response.headers['Cache-Control'] = 'no-store'
        return response, 200 if db_ok else 503

    @app.route('/admin/meeting-readiness')
    @login_required
    def meeting_readiness():
        admin()
        from meeting_auth import status
        return jsonify(database=True,cli=bool(shutil.which(os.environ.get('TMEET_BIN','tmeet'))),
            oauth=status()['status'],smtp=mail_health())
