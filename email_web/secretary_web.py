"""User-scoped web controls for the same durable secretary used by QQ."""
from datetime import datetime
import re

from flask import Blueprint, abort, current_app, jsonify, make_response, render_template, request
from flask_login import current_user, login_required


def can_open_xiaoao_secretary():
    from permissions_catalog import user_has_permission
    return bool(
        current_app.config.get('SECRETARY_CENTER_ENABLED', True)
        and current_app.config.get('QQ_ASSISTANT_ENABLED', False)
        and current_user.is_authenticated
        and user_has_permission(current_user, 'qq.assistant.use')
        and current_user.qq_bindings.filter_by(status='active').first() is not None
    )


def create_blueprint(limiter):
    bp = Blueprint('secretary_center', __name__)
    bp.add_app_template_global(can_open_xiaoao_secretary)

    @bp.before_request
    def available():
        from permissions_catalog import user_has_permission
        center_enabled = current_app.config.get('SECRETARY_CENTER_ENABLED', True)
        if request.endpoint == 'secretary_center.page' and request.args.get('entry') == 'xiaoao':
            if not can_open_xiaoao_secretary():
                response = make_response(render_template('xiaoao_preview.html'), 403)
                response.headers['Cache-Control'] = 'private, no-store'
                response.vary.add('Cookie')
                return response
        if not center_enabled:
            abort(404)
        if current_user.is_authenticated and not user_has_permission(current_user, 'secretary.use'):
            if request.path.startswith('/api/'):
                return jsonify(error='当前账号未开通个人秘书权限，请联系团队管理员。', code='PERMISSION_DENIED'), 403
            abort(403)

    @bp.errorhandler(Exception)
    def errors(exc):
        from secretary import SecretaryError
        from models import db
        if isinstance(exc, SecretaryError):
            db.session.rollback()
            return jsonify(error=exc.message, code=exc.code), exc.status
        # Preserve Flask's normal handling of HTTP and unexpected errors.
        from werkzeug.exceptions import HTTPException
        if isinstance(exc, HTTPException): return exc
        raise exc

    def body(allowed):
        value = request.get_json(silent=True)
        if not isinstance(value, dict) or set(value)-set(allowed):
            abort(400, '请求参数无效')
        return value

    @bp.get('/secretary')
    @login_required
    def page():
        return render_template('secretary.html')

    @bp.get('/api/secretary/center')
    @login_required
    def center():
        import secretary as s
        from models import QQUserBinding, SecretaryDelivery, MeetingBooking, QQNotificationDelivery, db
        from reminder_channel import recipient as _recipient
        prefs = s.preferences(current_user)
        from secretary_forecast import status as forecast_status, delivery_evidence
        deliveries = SecretaryDelivery.query.filter_by(user_id=current_user.id).order_by(SecretaryDelivery.id.desc()).limit(30).all()
        meetings = MeetingBooking.query.filter_by(user_id=current_user.id, status='confirmed').filter(
            MeetingBooking.end_time > datetime.utcnow()).order_by(MeetingBooking.start_time).limit(20).all()
        view=request.args.get('view','all')
        if view != 'all':
            from secretary_tasks import period
            start,end,_=period(current_user,'today' if view=='focus' else view)
            meetings=[] if view=='overdue' else MeetingBooking.query.filter_by(user_id=current_user.id,status='confirmed').filter(
                MeetingBooking.start_time>=start,MeetingBooking.start_time<end).order_by(MeetingBooking.start_time).limit(20).all()
        def stamp(v): return v.isoformat()+'Z' if v else None
        result = dict(preferences=prefs, weather_status=forecast_status(s.get_or_create_preference(current_user)), **s.memo_list(current_user, include_done=True, filters={key:request.args.get(key) for key in ('q','view','status_filter') if key in request.args}),
            channels={'qq_bound': QQUserBinding.query.filter_by(user_id=current_user.id,status='active').count()>0,
                      'email_ready': bool(_recipient(current_user))},
            deliveries=[{'id':r.id,'event':r.event,'status':r.status,'error_code':r.error_code,
                         'scheduled_at':stamp(r.scheduled_at),'sent_at':stamp(r.sent_at),
                         'weather':delivery_evidence(r.payload_json) if r.event=='weather_brief' else None} for r in deliveries],
            meetings=[{'id':r.id,'title':r.title,'start_time':stamp(r.start_time),
                       'end_time':stamp(r.end_time)} for r in meetings])
        response=jsonify(result);response.headers['Cache-Control']='private, no-store';return response

    @bp.get('/api/secretary/workbench')
    @login_required
    def workbench():
        import json as _json
        from datetime import timedelta
        import secretary as s
        from models import (
            MeetingBooking,
            QQNotificationDelivery,
            QQUserBinding,
            SecretaryDelivery,
            SecretaryMemo,
            db,
        )
        from push_center import (
            WAIT,
            _meeting_item_meta,
            _memo_item_meta,
            _safe_notification_policy,
            snapshot as push_snapshot,
            timeline as push_timeline,
        )
        from push_policy import profile as push_profile, read as push_read
        from secretary_forecast import status as forecast_status
        from secretary_tasks import period, query_memos

        view = request.args.get('view', 'upcoming')
        if view not in {'upcoming', 'today', 'tomorrow', 'week', 'all', 'overdue'}:
            abort(400, '视图参数无效')

        now = s._utc_now()
        pref = s.get_or_create_preference(current_user, commit=True)
        tz = s._tz(pref.timezone)
        stamp = lambda v: v.isoformat() + 'Z' if v else None

        if view == 'upcoming':
            start, end = now, now + timedelta(days=7)
        elif view == 'all':
            start, end = now, now + timedelta(days=180)
        elif view == 'overdue':
            start, end = now, now
        else:
            start, end, _ = period(current_user, view, now)

        person = push_read(f'user:{current_user.id}')
        values, _, _, _ = push_profile(current_user, pref)
        qq_bound = QQUserBinding.query.filter_by(user_id=current_user.id, status='active').first() is not None
        default_channel = 'QQ' if (qq_bound and values.get('qq_enabled')) else '邮件'

        items = []
        seen_meeting_ids = set()
        seen_memo_ids = set()

        # 1. Upcoming / in-window meetings (deduplicated with queued meeting reminders)
        if view != 'overdue':
            from meeting_scope import booking_scope
            meeting_q = booking_scope(
                MeetingBooking.query.filter(
                    MeetingBooking.user_id == current_user.id,
                    MeetingBooking.status.in_(['confirmed', 'pending', 'update_pending']),
                    MeetingBooking.hidden_at.is_(None),
                    MeetingBooking.archived_at.is_(None),
                    MeetingBooking.end_time > start,
                    MeetingBooking.start_time < end,
                ),
                current_user,
            ).order_by(MeetingBooking.start_time.asc(), MeetingBooking.id.asc()).limit(60).all()

            booking_ids = [b.id for b in meeting_q]
            queued_meeting_reminders = {}
            if booking_ids:
                for qrow in QQNotificationDelivery.query.filter(
                    QQNotificationDelivery.user_id == current_user.id,
                    QQNotificationDelivery.event == 'meeting_reminder',
                    QQNotificationDelivery.booking_id.in_(booking_ids),
                    QQNotificationDelivery.status.in_(WAIT),
                ).order_by(QQNotificationDelivery.scheduled_at.asc()).all():
                    if qrow.booking_id not in queued_meeting_reminders:
                        queued_meeting_reminders[qrow.booking_id] = qrow

            lead = timedelta(minutes=values.get('meeting_reminder_minutes', 10))
            for b in meeting_q:
                if b.id in seen_meeting_ids:
                    continue
                seen_meeting_ids.add(b.id)
                meta = _meeting_item_meta(b, now)
                meta.pop('entity_kind', None)
                qrow = queued_meeting_reminders.get(b.id)
                token = None
                reminder_at = max(now, b.start_time - lead) if b.start_time else None
                channel = default_channel
                if qrow:
                    if not qrow.invocation_started_at and not qrow.attempts:
                        token = f'q:{qrow.id}'
                    reminder_at = qrow.scheduled_at
                    channel = '邮件' if not qrow.target_openid or not values.get('qq_enabled') else 'QQ'
                items.append({
                    'kind': 'meeting',
                    **meta,
                    'at': stamp(b.start_time),
                    'reminder_at': stamp(reminder_at),
                    'channel': channel,
                    'event': 'meeting_reminder',
                    'token': token,
                })

        # 2. Actionable open memos (deduplicated across due_at, deadline_at, and queued SecretaryDelivery)
        if view == 'overdue':
            memo_rows = (
                query_memos(current_user)
                .filter(SecretaryMemo.deadline_at < now)
                .limit(80)
                .all()
            )
        else:
            from sqlalchemy import and_, or_
            memo_rows = (
                SecretaryMemo.query.filter(
                    SecretaryMemo.user_id == current_user.id,
                    SecretaryMemo.status == 'open',
                    or_(
                        and_(SecretaryMemo.due_at >= start, SecretaryMemo.due_at < end),
                        and_(SecretaryMemo.deadline_at >= start, SecretaryMemo.deadline_at < end),
                    ),
                )
                .order_by(SecretaryMemo.due_at.asc(), SecretaryMemo.deadline_at.asc(), SecretaryMemo.id.asc())
                .limit(100)
                .all()
            )

        parent_ids = {m.repeat_parent_id for m in memo_rows if m.repeat_parent_id}
        parent_rules = {}
        if parent_ids:
            for prow in SecretaryMemo.query.filter(SecretaryMemo.id.in_(parent_ids)).all():
                if prow.repeat_json:
                    try:
                        parent_rules[prow.id] = _json.loads(prow.repeat_json)
                    except ValueError:
                        pass

        memo_ids = [m.id for m in memo_rows]
        queued_memo_deliveries = {}
        if memo_ids:
            for drow in SecretaryDelivery.query.filter(
                SecretaryDelivery.user_id == current_user.id,
                SecretaryDelivery.memo_id.in_(memo_ids),
                SecretaryDelivery.status.in_(WAIT),
            ).order_by(SecretaryDelivery.scheduled_at.asc()).all():
                if drow.memo_id not in queued_memo_deliveries:
                    queued_memo_deliveries[drow.memo_id] = drow

        for m in memo_rows:
            if m.id in seen_memo_ids:
                continue
            seen_memo_ids.add(m.id)
            meta = _memo_item_meta(m, parent_rules)
            meta.pop('entity_kind', None)
            drow = queued_memo_deliveries.get(m.id)
            token = None
            channel = default_channel
            event = 'memo_reminder' if m.due_at else 'deadline'
            if drow:
                if not drow.invocation_started_at and not drow.attempts and not getattr(drow, 'email_attempts', 0):
                    token = f's:{drow.id}'
                channel = '邮件' if drow.status.startswith('email') or not drow.target_openid or not values.get('qq_enabled') else 'QQ'
                event = drow.event
            else:
                token = f'{event}#{m.id}#{s._memo_version(m)}'
            at_dt = m.due_at or m.deadline_at
            items.append({
                'kind': 'memo',
                **meta,
                'at': stamp(at_dt),
                'label': m.text[:60],
                'channel': channel,
                'event': event,
                'token': token,
            })

        # 3. Upcoming digests (from push_center.timeline, strictly deduplicated)
        if view in {'upcoming', 'today', 'tomorrow', 'week', 'all'}:
            tl = push_timeline(current_user, pref, values, person, now)
            seen_digests = set()
            for entry in tl:
                if entry.get('entity_kind') != 'digest':
                    continue
                at_str = entry.get('at')
                if not at_str:
                    continue
                at_dt = datetime.fromisoformat(at_str.replace('Z', ''))
                if not (start <= at_dt < end):
                    continue
                dkey = (entry.get('event'), entry.get('token') or at_str[:10])
                if dkey in seen_digests:
                    continue
                seen_digests.add(dkey)
                items.append({
                    'kind': 'digest',
                    'event': entry['event'],
                    'at': at_str,
                    'label': entry['label'],
                    'token': entry.get('token'),
                    'channel': entry.get('channel', default_channel),
                    'can_skip': True,
                })

        items.sort(key=lambda x: (x.get('at') or '9999', 0 if x['kind'] == 'meeting' else (1 if x['kind'] == 'memo' else 2)))

        # Overdue & unscheduled buckets (also actionable memo items)
        base_open = query_memos(current_user)
        overdue_rows = base_open.filter(SecretaryMemo.deadline_at < now).limit(20).all()
        unscheduled_rows = base_open.filter(SecretaryMemo.due_at.is_(None), SecretaryMemo.deadline_at.is_(None)).limit(30).all()

        extra_parent_ids = {m.repeat_parent_id for m in overdue_rows + unscheduled_rows if m.repeat_parent_id} - set(parent_rules)
        if extra_parent_ids:
            for prow in SecretaryMemo.query.filter(SecretaryMemo.id.in_(extra_parent_ids)).all():
                if prow.repeat_json:
                    try:
                        parent_rules[prow.id] = _json.loads(prow.repeat_json)
                    except ValueError:
                        pass

        def _pack_memo(m):
            meta = _memo_item_meta(m, parent_rules)
            meta.pop('entity_kind', None)
            return {'kind': 'memo', **meta, 'at': stamp(m.due_at or m.deadline_at), 'label': m.text[:60]}

        reminder_state = push_snapshot(False)
        policy = _safe_notification_policy(current_user)

        result = {
            'view': view,
            'timezone': tz.key,
            'generated_at': stamp(now),
            'items': items,
            'overdue_memos': [_pack_memo(m) for m in overdue_rows],
            'unscheduled_memos': [_pack_memo(m) for m in unscheduled_rows],
            'preferences': s.preferences(current_user, commit=False),
            'notification_policy': policy,
            'reminder_center': reminder_state,
            'weather_status': forecast_status(pref),
        }
        response = jsonify(result)
        response.headers['Cache-Control'] = 'private, no-store'
        return response

    @bp.get('/api/secretary/agenda')
    @login_required
    def agenda():
        from secretary_agenda import agenda as read_agenda
        # Identity is always the authenticated account, never a request ID.
        if set(request.args)-{'view'}:abort(400,'日程参数无效')
        response=jsonify(read_agenda(current_user,request.args.get('view','today')))
        response.headers['Cache-Control']='private, no-store'
        return response

    settings_keys = {'timezone','location','morning_enabled','morning_time','evening_enabled','evening_time',
        'temperature_drop_threshold','enabled','qq_enabled','email_enabled','meeting_reminders_enabled','meeting_reminder_minutes','quiet_enabled','quiet_start','quiet_end','work_hours_only','work_start','work_end','work_days','notification_interval_minutes'}

    @bp.post('/api/secretary/settings')
    @login_required
    @limiter.limit('30 per minute')
    def settings():
        import secretary as s
        from models import LogManager, db
        result = s.update_preferences(current_user, body(settings_keys), commit=False)
        LogManager.add_log(
            current_user._get_current_object(),
            action='secretary_preferences_update',
            status='success',
            message='更新个人秘书提醒与偏好设置',
            module='secretary',
            target_object='个人秘书设置',
            visible_to_admin=True,
            commit=False,
        )
        db.session.commit()
        return jsonify(preferences=result, message='设置已保存，QQ 与网页同步生效。')

    @bp.get('/secretary/outlook')
    @login_required
    @limiter.limit('6 per minute')
    def outlook():
        from datetime import timezone
        import secretary as s
        from secretary_forecast import get_forecast, ForecastUnavailable
        from secretary_outlook import build, describe, condition
        pref = s.get_or_create_preference(current_user)
        try:
            now = datetime.now(timezone.utc)
            today = now.astimezone(s._tz(pref.timezone)).date()
            forecast = get_forecast(pref,now=now)
            report = build(forecast,pref,today)
            from secretary_weather_updates import official
            report['official'] = official(pref,now.astimezone(s._tz(pref.timezone)))
            week = []
            for day in forecast.get('future') or [forecast['tomorrow']]:
                hours = [dict(h,label=condition(h['code'])) for h in day.get('hours',[])]
                week.append(dict(describe(day),hours=hours,low=day.get('low'),high=day.get('high')))
            response = make_response(render_template('secretary_outlook.html',r=report,week=week))
        except (ForecastUnavailable,ValueError):
            response = make_response('天气预报暂不可用，请稍后刷新。',503)
        response.headers['Cache-Control']='private, no-store'
        return response

    @bp.get('/api/secretary/weather')
    @login_required
    @limiter.limit('6 per minute')
    def weather():
        response=jsonify(__import__('secretary').current_weather(current_user))
        response.headers['Cache-Control']='private, no-store'
        return response

    @bp.post('/api/secretary/reset')
    @login_required
    def reset():
        import secretary as s
        from models import db
        body(set())
        # Fixed defaults require no weather/geocoding service and retain memos/history.
        defaults=dict(timezone='Asia/Shanghai',enabled=True,qq_enabled=True,
            email_enabled=True,meeting_reminders_enabled=True,meeting_reminder_minutes=10,
            morning_enabled=True,morning_time='08:00',evening_enabled=True,evening_time='20:30',temperature_drop_threshold=5)
        if current_app.config.get('SECRETARY_TASKS_ENABLED',True):
            from secretary_preferences import WINDOW_DEFAULTS
            defaults.update(WINDOW_DEFAULTS)
        result=s.update_preferences(current_user,defaults,commit=False,default_location=True)
        db.session.commit()
        return jsonify(preferences=result,message='已恢复默认设置，备忘录和发送记录已保留。')

    @bp.post('/api/secretary/memos')
    @login_required
    @limiter.limit('30 per minute')
    def memo_create():
        result=__import__('secretary').memo_create_web(current_user,body({'text','due_at','deadline_at','priority','repeat','repeat_until','request_id'}))
        if not result.get('idempotent'):
            try:
                from models import LogManager
                memo_id = (result.get('memo') or {}).get('id') or result.get('id')
                LogManager.add_log(
                    current_user._get_current_object(),
                    action='secretary_memo_create',
                    status='success',
                    message='创建个人秘书备忘',
                    module='secretary',
                    target_object=f'备忘 #{memo_id}' if memo_id else '个人秘书备忘',
                    visible_to_admin=True,
                )
            except Exception:
                pass
        return jsonify(result),200 if result.get('idempotent') else 201

    @bp.post('/api/secretary/memos/<int:memo_id>')
    @login_required
    def memo_update(memo_id):
        data=body({'text','due_at','deadline_at','priority','repeat','repeat_until','status','expected_revision','edit_scope'});data['memo_id']=memo_id
        res = __import__('secretary').memo_change(current_user,data,data.get('status'))
        try:
            from models import LogManager
            st = data.get('status')
            act = 'secretary_memo_delete' if st == 'deleted' else ('secretary_memo_complete' if st in {'done', 'archived'} else 'secretary_memo_update')
            LogManager.add_log(
                current_user._get_current_object(),
                action=act,
                status='success',
                message=f'更新个人秘书备忘 #{memo_id}',
                module='secretary',
                target_object=f'备忘 #{memo_id}',
                visible_to_admin=True,
            )
        except Exception:
            pass
        return jsonify(res)

    @bp.delete('/api/secretary/memos/<int:memo_id>')
    @login_required
    def memo_delete(memo_id):
        raw = request.get_json(silent=True)
        if raw is not None and (not isinstance(raw, dict) or set(raw) - {'edit_scope', 'expected_revision'}):
            abort(400, '请求参数无效')
        data = dict(raw or {})
        if 'edit_scope' not in data and request.args.get('edit_scope'):
            data['edit_scope'] = request.args.get('edit_scope')
        if 'expected_revision' not in data and request.args.get('expected_revision'):
            try:
                data['expected_revision'] = int(request.args.get('expected_revision'))
            except ValueError:
                abort(400, '请求参数无效')
        data['memo_id'] = memo_id
        res = __import__('secretary').memo_change(current_user, data, 'deleted')
        try:
            from models import LogManager
            LogManager.add_log(
                current_user._get_current_object(),
                action='secretary_memo_delete',
                status='success',
                message=f'删除个人秘书备忘 #{memo_id}',
                module='secretary',
                target_object=f'备忘 #{memo_id}',
                visible_to_admin=True,
            )
        except Exception:
            pass
        return jsonify(res)

    @bp.post('/api/secretary/test')
    @login_required
    @limiter.limit('4 per hour')
    def test_notification():
        import secretary as s
        from models import db
        from reminder_channel import recipient as _recipient
        data=body({'request_id'})
        nonce=str(data.get('request_id',''))
        if not re.fullmatch(r'[A-Za-z0-9_-]{16,64}',nonce): abort(400)
        pref=s.get_or_create_preference(current_user)
        if not pref.enabled or not (pref.qq_enabled or pref.email_enabled):
            return jsonify(error='请先启用个人秘书和至少一个通知渠道。'),409
        targets=s._bindings(current_user) if pref.qq_enabled else []
        if not targets and pref.email_enabled and _recipient(current_user):targets=[None]
        if not targets:return jsonify(error='请先绑定 QQ，或在个人中心配置并启用通知邮箱。'),409
        for binding in targets:
            s._insert_delivery(current_user,binding,'self_test',f'web-test:{current_user.id}:{nonce}:{binding.id if binding else "email"}',
                datetime.utcnow(),'小奥同学通知测试\n这是一条由你在个人秘书中心发起的测试通知。',pref=pref)
        db.session.commit()
        return jsonify(message='测试已排队；可在发送记录查看结果。排队不代表已送达。'),202

    return bp
