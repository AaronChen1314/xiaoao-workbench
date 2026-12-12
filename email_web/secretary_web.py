"""User-scoped web controls for the same durable secretary used by QQ."""
from datetime import datetime
import re

from flask import Blueprint, abort, current_app, has_request_context, jsonify, make_response, render_template, request
from flask_login import current_user, login_required


def can_open_xiaoao_secretary():
    from permissions_catalog import user_has_permission
    if not (
        current_app.config.get('SECRETARY_CENTER_ENABLED', True)
        and current_app.config.get('QQ_ASSISTANT_ENABLED', False)
        and current_user.is_authenticated
        and user_has_permission(current_user, 'qq.assistant.use')
    ):
        return False
    has_binding = getattr(request, '_xiaoao_secretary_qq_bound', None) if has_request_context() else None
    if has_binding is None:
        has_binding = getattr(current_user._get_current_object(), '_cached_has_active_qq_binding', None)
    if has_binding is None:
        has_binding = current_user.qq_bindings.filter_by(status='active').first() is not None
    return bool(has_binding)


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
        from meeting_notifications import _recipient
        prefs = s.preferences(current_user)
        from secretary_forecast import status as forecast_status, delivery_evidence
        deliveries = SecretaryDelivery.query.filter_by(user_id=current_user.id).order_by(SecretaryDelivery.id.desc()).limit(30).all()
        view = request.args.get('view', 'all')
        if view == 'all':
            meetings = MeetingBooking.query.filter_by(user_id=current_user.id, status='confirmed').filter(
                MeetingBooking.end_time > datetime.utcnow()).order_by(MeetingBooking.start_time).limit(20).all()
        elif view == 'overdue':
            meetings = []
        else:
            from secretary_tasks import period
            start, end, _ = period(current_user, 'today' if view == 'focus' else view)
            meetings = MeetingBooking.query.filter_by(user_id=current_user.id, status='confirmed').filter(
                MeetingBooking.start_time >= start, MeetingBooking.start_time < end).order_by(MeetingBooking.start_time).limit(20).all()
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
        data=body({'text','due_at','deadline_at','priority','repeat','repeat_until','status','expected_revision'});data['memo_id']=memo_id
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

    @bp.post('/api/secretary/test')
    @login_required
    @limiter.limit('4 per hour')
    def test_notification():
        import secretary as s
        from models import db
        from meeting_notifications import _recipient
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
