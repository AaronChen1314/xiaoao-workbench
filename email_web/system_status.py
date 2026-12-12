"""Admin diagnostics with bounded, sanitized evidence and durable recovery controls."""
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import re
import socket
import threading
import time

from flask import Blueprint, abort, current_app, jsonify, render_template, request
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.orm import joinedload

SERVICES=('meeting-web-stage.service','portal-web-stage.service','qq-worker-stage.service',
    'qq-gateway-stage.service','secretary-worker-stage.service','notification-worker-stage.service','meeting-provider-proxy.service')
UNIFIED_SERVICES=('meeting-web-stage.service','portal-web-stage.service','meeting-unified-worker.service',
    'qq-gateway-stage.service','meeting-provider-proxy.service','meeting-monitor-daemon.service')
HOST_FIELDS=('memory_total','memory_available','swap_used','disk_total','disk_free','cpu_percent',
             'network_received_per_second','network_sent_per_second')
ERROR_HELP={
    'QQ_BINDING_REVOKED':'QQ 绑定已撤销，请先核对收件账号。',
    'QQ_DISABLED_BY_USER':'用户关闭了 QQ 通知。',
    'QQ_OUTBOUND_SECRET_MISSING':'QQ 发送服务配置不完整，需管理员检查服务器配置。',
    'SMTP_AUTH_REJECTED':'邮件服务拒绝登录，请核对 SMTP 授权。',
    'SMTP_CONFIG_INCOMPLETE':'SMTP 配置不完整。',
    'SECRETARY_EMAIL_FAILED':'邮件发送未获成功回执，请核对通知邮箱。',
    'RECIPIENT_REVOKED':'用户或 QQ 绑定已停用，旧通知已失效。',
    'WEATHER_UNAVAILABLE':'天气服务暂不可用，可稍后重试。',
}
TEAM_AUDIT_ACTIONS = {
    'team_admin_invite_created': '发出管理员邀请',
    'team_admin_invite_reissued': '重发管理员邀请',
    'team_admin_invite_revoked': '撤销管理员邀请',
    'team_admin_invite_accepted': '激活管理员账号',
    'team_handoff': '调整主备管理员',
    'member_organization_change': '调整成员角色或团队',
    'member_roster_import': '批量导入成员',
    'permission_template': '应用权限模板',
    'permission_grant': '授予邮箱权限',
    'permission_revoke': '撤销邮箱权限',
    'meeting_access_bulk_grant': '批量授予会议权限',
    'meeting_access_bulk_revoke': '批量撤销会议权限',
    'bulk_users_enable': '批量启用成员',
    'bulk_users_disable': '批量停用成员',
    'bulk_users_note': '批量更新成员备注',
}
_probe_slot=threading.BoundedSemaphore(1)
_probe_cache={}


def code(value):
    value=str(value or '')
    return value if re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}',value) else ('UNCLASSIFIED_ERROR' if value else None)


def stamp(value):return value.isoformat()+'Z' if value else None


def number(value):
    if isinstance(value,bool) or not isinstance(value,(int,float)):return None
    import math
    return value if math.isfinite(value) and value>=0 else None


def runtime_snapshot():
    path=Path(os.environ.get('RUNTIME_HEALTH_FILE','/var/lib/meeting-site/runtime-health.json'))
    try:
        if path.stat().st_size>65536:raise ValueError()
        value=json.loads(path.read_text());updated=number(value.get('updated_at'))
        if updated is None:raise ValueError()
        age=max(0,time.time()-updated)
        host=value.get('host',{});services=value.get('services',{})
        raw_provider=value.get('provider_transport',{})
        transport={'state':'current' if age<95 and raw_provider.get('state')=='current' else 'unavailable',
            'throttled':raw_provider.get('throttled') is True}
        for field in ['limits','active','queued','peak_active','completed','rejected','errors']:
            transport[field]={kind:number(raw_provider.get(field,{}).get(kind)) for kind in ['model','stt']}
        transport['last_result']={}
        for kind in ['model','stt']:
            item=raw_provider.get('last_result',{}).get(kind)
            if not isinstance(item,dict):transport['last_result'][kind]=None;continue
            at=number(item.get('at'));elapsed=number(item.get('elapsed_ms'));error=item.get('error_code')
            if at is None or not 0<at<=time.time()+60:transport['last_result'][kind]=None;continue
            error=error if isinstance(error,str) and re.fullmatch(r'(?:CLIENT_DISCONNECTED|RESPONSE_LIMIT|PROVIDER_TIMEOUT|TRANSPORT_ERROR|UPSTREAM_HTTP_[45][0-9]{2})',error) else None
            transport['last_result'][kind]={'at':at,'failed':item.get('failed') is True,'error_code':error,
                'elapsed_ms':elapsed if elapsed is not None and elapsed<=120000 else None}
        io={}
        for kind in ['weather','notification']:
            raw=value.get('shared_io',{}).get(kind,{})
            io[kind]={'state':'current' if age<95 and raw.get('state')=='current' else 'unavailable',
                **{field:number(raw.get(field)) for field in ['active','limit','completed']}}
        raw_backup=value.get('backup',{})
        err_code=raw_backup.get('last_error_code')
        err_summary=raw_backup.get('last_error_summary')
        stage=raw_backup.get('last_stage')
        backup={'state':raw_backup.get('state') if age<95 and raw_backup.get('state') in
            {'verified','stale','failed','running','unavailable','unverified'} else 'unavailable',
            **{key:number(raw_backup.get(key)) for key in ['last_backup_at','archive_bytes','last_restore_check_at','last_attempt_at']},
            **{key:raw_backup.get(key) is True for key in ['readback_verified','full_restore_verified']},
            'last_error_code':err_code[:80] if isinstance(err_code,str) and err_code.strip() else None,
            'last_error_summary':err_summary[:240] if isinstance(err_summary,str) and err_summary.strip() else None,
            'last_stage':stage[:40] if isinstance(stage,str) and stage.strip() else None}
        active_services = UNIFIED_SERVICES if services.get('meeting-unified-worker.service',{}).get('state')=='active' else SERVICES
        return {'state':'current' if age<95 else 'stale','age_seconds':round(age),
            'provider_transport':transport,'shared_io':io,'backup':backup,
            'host':{key:number(host.get(key)) for key in HOST_FIELDS},
            'services':{unit:{'state':services.get(unit,{}).get('state') if services.get(unit,{}).get('state') in
                {'active','inactive','failed','activating','deactivating'} else 'unknown',
                **{key:number(services.get(unit,{}).get(key)) for key in ['memory_current','observed_peak','restarts']}}
                for unit in active_services},
            'pressure_detected':value.get('throttled') is True,
            'warnings':[s for s in value.get('warnings',[]) if s in {'MEMORY_PRESSURE_SUSTAINED','DISK_LOW'}],
            'suggested_limits':{key:number(value.get('limits',{}).get(key)) for key in ['model','stt','weather','notification']}}
    except (OSError,ValueError,TypeError,AttributeError):return {'state':'unavailable','host':{},'services':{}}


def scoped_query(model):
    from models import User
    if current_user.is_system_admin:return model.query
    allowed=current_user.managed_user_query().with_entities(User.id)
    return model.query.filter(model.user_id.in_(allowed))


def qq_snapshot():
    path=Path(os.environ.get('QQ_HEALTH_FILE','/var/lib/meeting-site/qq-health.json'))
    try:
        if path.stat().st_size>4096:raise ValueError()
        value=json.loads(path.read_text());updated=number(value.get('updated_at'))
        if updated is None:raise ValueError()
        age=max(0,time.time()-updated)
        def observed_at(raw):
            # The health probe stores only platform event times in seconds.
            # Keep timestamps bounded and never expose message IDs or payloads.
            value=number(raw)
            if value is None or value<=0 or value>time.time()+60:return None
            return stamp(datetime.utcfromtimestamp(value))
        inbound_at=observed_at(value.get('lastInboundAt'))
        outbound_at=observed_at(value.get('lastOutboundAt'))
        return {'state':'checked' if value.get('state')=='checked' and age<=180 else 'unverified',
            'age_seconds':round(age),'checked_at':stamp(datetime.utcfromtimestamp(updated)),
            'configured':value.get('configured') is True,'running':value.get('running') is True,
            'connected':value.get('connected') is True,'error_code':code(value.get('error_code')),
            'last_inbound_at':inbound_at,'last_outbound_at':outbound_at,
            'inbound_evidence':'observed' if inbound_at else 'none',
            'outbound_evidence':'observed' if outbound_at else 'none'}
    except (OSError,ValueError,TypeError,AttributeError,OverflowError):return {'state':'unverified'}


def failure_record(lane,row):
    error=code(row.error_code)
    retryable=row.status=='failed' and error not in {'INVALID_QQ_FALLBACK_SNAPSHOT','QQ_BINDING_REVOKED','RECIPIENT_REVOKED'}
    if lane=='qq' and (row.fallback_notification_id or row.fallback_queued_at):retryable=False
    expired=(getattr(row,'expires_at',None) and row.expires_at<=datetime.utcnow()) or row.scheduled_at<datetime.utcnow()-timedelta(days=1)
    if expired:retryable=False
    attempt_started = getattr(row, 'invocation_started_at', None) or getattr(row, 'first_attempt_at', None)
    return {'lane':lane,'id':row.id,'status':row.status,'error_code':error,
        'detail':'任务已过期，不再重试。' if expired else ERROR_HELP.get(error,'请结合状态核实配置和任务有效期；结果未知的消息不会自动重复发送。'),
        'attempts':row.attempts,'scheduled_at':stamp(row.scheduled_at),
        'attempt_started_at':stamp(attempt_started),
        'needs_review':bool(not expired and row.status in {'delivery_unknown','email_unknown'}),
        'expired':bool(expired),'retry_allowed':retryable}


def recent_notification_retries():
    from models import AuditLog, MeetingNotification, QQNotificationDelivery, SecretaryDelivery

    since = datetime.utcnow() - timedelta(days=7)
    audits = (AuditLog.query.filter(
        AuditLog.action.in_(('meeting_notification_retry', 'notification_retry')),
        AuditLog.requested_at >= since,
    ).order_by(AuditLog.id.desc()).limit(100).all())
    tracked = {}
    for row in audits:
        match = re.fullmatch(r'重试 (qq|mail|secretary) 通知 #([0-9]+)', row.message or '')
        if match:
            tracked.setdefault((match[1], int(match[2])), row.requested_at)
    states = {
        'pending': 'queued', 'retry': 'queued', 'email_pending': 'queued', 'email_retry': 'queued',
        'sending': 'sending', 'email_sending': 'sending',
        'sent': 'sent', 'email_sent': 'sent', 'failed': 'failed',
        'delivery_unknown': 'review', 'email_unknown': 'review',
        'paused': 'paused', 'superseded': 'superseded', 'email_fallback': 'fallback',
    }
    result = []
    for lane, model in (('qq', QQNotificationDelivery), ('mail', MeetingNotification), ('secretary', SecretaryDelivery)):
        ids = [record_id for (channel, record_id) in tracked if channel == lane]
        if not ids:
            continue
        for row in scoped_query(model).filter(model.id.in_(ids)).all():
            result.append({
                'lane': lane, 'id': row.id, 'state': states.get(row.status, 'review'),
                'requeued_at': stamp(tracked[lane, row.id]), 'sent_at': stamp(row.sent_at),
            })
    return sorted(result, key=lambda row: row['requeued_at'], reverse=True)[:20]


def queue_snapshot():
    from models import SecretaryDelivery,QQNotificationDelivery,MeetingNotification,db
    result={};failures=[]
    for lane,model in [('secretary',SecretaryDelivery),('qq',QQNotificationDelivery),('mail',MeetingNotification)]:
        query=scoped_query(model)
        counts=dict(query.with_entities(model.status,func.count(model.id)).group_by(model.status).all())
        allowed={'pending','retry','sending','sent','failed','delivery_unknown','superseded','paused','email_fallback',
            'email_pending','email_retry','email_sending','email_sent','email_unknown'}
        result[lane]={'counts':{k:v for k,v in counts.items() if k in allowed},
            'pending':sum(counts.get(s,0) for s in ['pending','retry','email_pending','email_retry']),
            'last_success_at':stamp(query.with_entities(func.max(model.sent_at)).scalar())}
        if lane=='mail' and os.environ.get('MEETING_EMAIL_NOTIFICATION_ENABLED','false').lower()!='true':
            result[lane]['note']='常规会议邮件已关闭；仅处理失败告警和 QQ 邮件兜底。'
        rows=query.filter(model.status.in_(['failed','delivery_unknown','email_unknown'])).order_by(model.id.desc()).limit(15).all()
        failures.extend(failure_record(lane,row) for row in rows)
    return result,failures


def mail_snapshot(smtp):
    """Bounded, metadata-only history; mailbox configuration isn't connectivity."""
    from models import AuditLog, EmailConfig
    emails=EmailConfig.query
    history=AuditLog.query.filter(AuditLog.action=='fetch_code',
        AuditLog.requested_at>=datetime.utcnow()-timedelta(days=30))
    if not current_user.is_system_admin:
        owners = current_user.managed_owner_ids()
        emails=emails.filter(EmailConfig.owner_admin_id.in_(owners))
        # Follow the same immutable event ownership as the existing analytics.
        # Current user/mailbox reassignments must not expose another team's past.
        history=history.filter(AuditLog.history_scoped.is_(True),
            AuditLog.history_owner_id.in_(owners),
            AuditLog.history_email_owner_id.in_(owners),
            AuditLog.visible_to_admin.is_(True))
    latest=history.with_entities(AuditLog.requested_at,AuditLog.status).order_by(
        AuditLog.requested_at.desc(),AuditLog.id.desc()).first()
    last_success=history.filter(AuditLog.status.in_(['success','not_found'])).with_entities(
        func.max(AuditLog.requested_at)).scalar()
    outcome=None
    if latest:
        if latest.status in {'success','not_found'}:outcome=latest.status
        elif latest.status in {'error','failed','failure','timeout','login_failed','auth_failed',
            'connection_failed','network_error','unavailable','auth_error','connect_error'}:outcome='failed'
        else:outcome='unknown'
    return {'configured_accounts':emails.count(),'smtp_configured':bool(smtp['username'] and smtp['password']),
        'live_probe_required':True,'history_window_days':30,
        'last_fetch_at':stamp(latest.requested_at) if latest else None,
        'last_fetch_outcome':outcome,'last_success_at':stamp(last_success),
        'recent_record':bool(latest and latest.requested_at>=datetime.utcnow()-timedelta(hours=24))}


def team_attention():
    from models import MeetingAuthAccess, SYSTEM_ADMIN_USERNAME, Team, User
    from team_admin_invites import private_origin

    if not current_user.is_system_admin or not private_origin(current_app):
        return None
    teams = None
    if current_app.config.get('TEAM_HANDOFF_ENABLED'):
        teams = Team.query.filter_by(status='active').options(
            joinedload(Team.primary_admin), joinedload(Team.backup_admin)).order_by(Team.name, Team.id).all()

    def valid_admin(user, team):
        return (user and user.role == 'admin' and not user.is_system_admin and user.is_active
                and not user.needs_password_setup and user.team_id == team.id)

    needs_successor, invalid_assignments = [], []
    for team in teams or ():
        primary, backup = team.primary_admin, team.backup_admin
        backup_valid = valid_admin(backup, team) and team.backup_admin_id != team.primary_admin_id
        if not backup_valid:
            needs_successor.append(team)
        if not valid_admin(primary, team) or (team.backup_admin_id is not None and not backup_valid):
            invalid_assignments.append(team)
    legacy_oauth = MeetingAuthAccess.query.join(User, User.id == MeetingAuthAccess.user_id).filter(
        MeetingAuthAccess.enabled.is_(True), User.role != 'system_admin',
        User.username != SYSTEM_ADMIN_USERNAME).count()
    return {
        'needs_successor': needs_successor,
        'invalid_assignments': invalid_assignments,
        'handoff_available': teams is not None,
        'legacy_oauth': legacy_oauth,
    }


def create_blueprint(limiter):
    bp=Blueprint('system_center',__name__)

    @bp.before_request
    @login_required
    def guard():
        if not current_app.config.get('SYSTEM_STATUS_ENABLED',True):abort(404)
        if not current_user.is_system_admin:abort(403)

    @bp.get('/system-status')
    def page():
        from gateway import is_gateway_operator
        return render_template('system-status.html', gateway_console_visible=is_gateway_operator(),
                               team_attention=team_attention())

    @bp.get('/system-status/team-audit')
    def team_audit():
        from models import AuditLog, User

        if not current_user.is_system_admin:
            abort(403)
        action = request.args.get('action', '')
        if action and action not in TEAM_AUDIT_ACTIONS:
            abort(400, description='请选择有效的审计事件。')
        page = max(1, min(request.args.get('page', 1, type=int) or 1, 10000))
        query = AuditLog.query.filter(AuditLog.action.in_([action] if action else TEAM_AUDIT_ACTIONS))
        pagination = query.options(joinedload(AuditLog.user).load_only(User.username)).order_by(
            AuditLog.requested_at.desc(), AuditLog.id.desc()).paginate(page=page, per_page=30, error_out=False)
        rows = []
        for entry in pagination.items:
            actor = entry.user.username if entry.user else '未知'
            target = ''
            detail = entry.message or ''
            if entry.action in {'permission_grant', 'permission_revoke'}:
                target = f'成员 #{entry.user_id}' if entry.user_id else '成员已移除'
                if entry.email_config_id:
                    target += f' · 邮箱 #{entry.email_config_id}'
                actor = '未知'
                if detail.startswith('操作人：') and '；' in detail:
                    actor, detail = detail.removeprefix('操作人：').split('；', 1)
                if entry.status == 'success':
                    detail += ' · ' + ('未授权 → 已授权' if entry.action == 'permission_grant' else '已授权 → 未授权')
            rows.append(dict(entry=entry, actor=actor, target=target, detail=detail))
        return render_template('team_audit.html', rows=rows, pagination=pagination,
                               labels=TEAM_AUDIT_ACTIONS, action=action)

    @bp.after_request
    def private(response):
        response.headers['Cache-Control']='private, no-store';return response

    @bp.get('/api/system/status')
    @limiter.limit('30 per minute')
    def status():
        from models import MeetingSettings,db
        from runtime_controls import notifications_paused
        from meeting_notifications import smtp_config
        import worker_health
        queue,failures=queue_snapshot();setting=db.session.get(MeetingSettings,1);smtp=smtp_config()
        is_sys = current_user.is_system_admin
        return jsonify(checked_at=stamp(datetime.utcnow()),
            runtime=runtime_snapshot() if is_sys else {'state':'scoped','host':{},'services':{},'warnings':[]},
            qq=qq_snapshot() if is_sys else {'state':'scoped'},
            worker=worker_health.public_status() if is_sys else {'state':'scoped','stalled_lanes':[]},
            queues=queue,failures=failures,retry_progress=recent_notification_retries(),
            notifications_paused=notifications_paused(),can_operate=is_sys,
            oauth={'last_recorded_authenticated':setting.auth_ok if setting else None,
                   'checked_at':stamp(setting.worker_seen_at) if setting else None},
            mail=mail_snapshot(smtp),
            probes={key:dict(value['result']) for key,value in _probe_cache.items() if is_sys and key in {'oauth','smtp','qq'} and time.monotonic()-value['at']<300})

    @bp.post('/api/system/notifications')
    @limiter.limit('10 per minute')
    def pause():
        if not current_user.is_system_admin:abort(403)
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or set(body)!={'paused'} or not isinstance(body['paused'],bool):abort(400)
        from app import _lock_meeting_schedule
        from runtime_controls import set_notifications_paused
        _lock_meeting_schedule()
        result=set_notifications_paused(body['paused'],current_user)
        from meeting_operations import audit
        audit('notifications_pause' if body['paused'] else 'notifications_resume','系统状态页更新通知开关',current_user)
        return jsonify(**result,message='后续通知已暂停；已开始发送的消息可能完成。' if body['paused'] else '通知已恢复，将继续处理有效任务。')

    @bp.post('/api/system/retry')
    @limiter.limit('10 per minute')
    def retry():
        body=request.get_json(silent=True)
        if not isinstance(body,dict) or set(body)!={'lane','id'} or not isinstance(body['lane'],str) or isinstance(body['id'],bool) or not isinstance(body['id'],int):abort(400)
        from models import SecretaryDelivery,QQNotificationDelivery,MeetingNotification,User,db
        lane=body['lane'];model={'secretary':SecretaryDelivery,'qq':QQNotificationDelivery,'mail':MeetingNotification}.get(lane)
        if model is None:abort(400)
        row=scoped_query(model).filter(model.id==body['id']).with_for_update().first()
        if row is None:abort(404)
        target=db.session.get(User,row.user_id) if row.user_id else None
        if target is not None and not target.is_active:
            db.session.rollback();return jsonify(error='收件账号已停用，不能重试。'),409
        if not failure_record(lane,row)['retry_allowed']:
            db.session.rollback();return jsonify(error='该任务已处理、正在执行或结果未知，不能直接重复发送。'),409
        now=datetime.utcnow()
        if lane=='secretary':
            from secretary import _invalid
            if _invalid(row,now):db.session.rollback();return jsonify(error='任务已失效，请从个人秘书中心核对最新安排。'),409
            row.status='email_pending' if row.email_attempts else 'retry'
        elif lane=='qq':
            from qq_notifications import _obsolete,_target_revoked
            if _obsolete(row,now) or _target_revoked(row):
                db.session.rollback();return jsonify(error='会议或收件人已变更，旧通知不能重试。'),409
            if row.fallback_notification_id or row.fallback_queued_at:
                db.session.rollback();return jsonify(error='该消息已进入邮件兜底，请查看对应邮件任务，避免重复通知。'),409
            row.status='retry'
        else:row.status='retry'
        row.scheduled_at=now
        if hasattr(row,'claim_token'):row.claim_token=None
        if hasattr(row,'invocation_started_at'):row.invocation_started_at=None
        from models import LogManager
        LogManager.add_log(current_user, action='meeting_notification_retry', status='info',
                           module='meeting', target_object='腾讯会议管理',
                           message=f'重试 {lane} 通知 #{row.id}', commit=False)
        db.session.commit()
        return jsonify(message='已重新排队，可在近期重试进度查看结果。'),202

    @bp.post('/api/system/check/<kind>')
    @limiter.limit('6 per minute')
    def check(kind):
        if not current_user.is_system_admin:abort(403)
        if kind not in {'oauth','smtp','qq'}:abort(404)
        if request.get_json(silent=True) not in ({},None):abort(400)
        prior=_probe_cache.get(kind)
        if prior and time.monotonic()-prior['at']<30:return jsonify(prior['result'])
        if not _probe_slot.acquire(blocking=False):return jsonify(error='其他检查正在进行，请稍后再试。'),429
        try:
            if kind=='oauth':
                from meeting_provider import TencentMeetingProvider
                from models import MeetingSettings,db
                try:ok=TencentMeetingProvider(timeout=12).auth_status()['authenticated'];error=None
                except Exception:ok=False;error='OAUTH_CHECK_UNAVAILABLE'
                result={'state':'authenticated' if ok else 'unverified','error_code':error}
                row=db.session.get(MeetingSettings,1)
                if row is not None and error is None:row.auth_ok=ok;row.worker_seen_at=datetime.utcnow();db.session.commit()
            elif kind=='smtp':
                from meeting_notifications import smtp_probe
                outcome=smtp_probe();result={'state':'connected' if outcome=='ok' else 'failed','error_code':None if outcome=='ok' else code(outcome)}
            else:
                # TCP admission and gateway health are distinct from QQ receipt.
                try:
                    with socket.create_connection(('127.0.0.1',18789),timeout=2):pass
                    recent=qq_snapshot()
                    result={'state':'gateway_reachable','bot_state':'connected' if recent.get('state')=='checked' and recent.get('connected') else 'unverified',
                        'bot_checked_at':recent.get('checked_at'),'message':'网关端口可达；平台状态来自最近的官方 health 检查，不能代替消息送达回执。'}
                except OSError:result={'state':'unreachable','bot_state':'unverified','error_code':'QQ_GATEWAY_UNREACHABLE'}
            result['checked_at']=stamp(datetime.utcnow());_probe_cache[kind]={'at':time.monotonic(),'result':result}
            return jsonify(result)
        finally:_probe_slot.release()

    return bp
