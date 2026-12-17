"""Scoped occurrence changes and Beijing calendar reporting."""
import json
from datetime import datetime, timedelta, date
from flask import abort, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import and_, or_
from sqlalchemy.orm import selectinload


def current_meetings(query, now):
    from models import MeetingBooking
    query=query.filter(MeetingBooking.archived_at.is_(None))
    unresolved = ("pending", "creating", "cancel_pending", "cancelling", "update_pending",
        "updating", "remote_unknown", "reconciling", "update_failed", "cancel_failed")
    criterion = or_(MeetingBooking.status.in_(unresolved),
        and_(MeetingBooking.status == "confirmed", MeetingBooking.end_time >= now))
    return query.filter(criterion), query.filter(~criterion)

def next_confirmed_meeting(bookings, now):
    from models import MeetingBooking
    return bookings.filter(MeetingBooking.status == 'confirmed', MeetingBooking.start_time >= now).order_by(
        MeetingBooking.start_time, MeetingBooking.id
    ).first()


def register(app, api):
    from meeting_binding import register_binding_routes
    register_binding_routes(app, api)
    from models import db, MeetingBooking, MeetingSeries, MeetingChange
    from meeting_scope import active_team, booking_scope, can_manage_team, matches_booking

    def owned(booking):
        return matches_booking(current_user, booking) and (
            booking.user_id == current_user.id or current_user.is_system_admin
            or can_manage_team(current_user, active_team(current_user))
        )

    @app.route('/api/meeting/my-list')
    @login_required
    def meeting_my_list():
        if not api['meeting_calendar_allowed'](current_user): abort(403)
        query = booking_scope(MeetingBooking.query.filter_by(user_id=current_user.id, hidden_at=None), current_user)
        now = datetime.utcnow()
        recent = request.args.get('view') == 'recent'
        rows = (current_meetings(query, now)[0].order_by(MeetingBooking.start_time, MeetingBooking.id)
            if recent else query.order_by(MeetingBooking.start_time.desc())).limit(100).all()
        can_verify_remote = bool(current_user.is_system_admin or can_manage_team(current_user, active_team(current_user)))
        history = render_template('meeting_list.html', bookings=rows, meeting_now=now, can_verify_remote=can_verify_remote)
        if request.args.get('include_next') == '1':
            next_card = render_template('meeting_next.html', next_meeting=next_confirmed_meeting(query, now))
            return jsonify(history_html=history, next_html=next_card)
        return history

    @app.get('/meeting/history')
    @login_required
    def personal_meeting_history():
        return redirect(url_for('meeting_overview', scope='mine'))

    @app.route('/admin/meeting/bookings/<int:booking_id>/verify', methods=['POST'])
    @login_required
    def meeting_verify_remote(booking_id):
        booking = db.session.get(MeetingBooking, booking_id)
        team = active_team(current_user)
        can_verify = current_user.is_system_admin or can_manage_team(current_user, team)
        if not can_verify or not matches_booking(current_user, booking, allow_team_credentials=True):
            abort(403)
        from meeting_operations import verify_remote
        result, code = verify_remote(booking_id, api)
        return jsonify(result), code

    @app.route('/meeting/bookings/<int:booking_id>/edit')
    @login_required
    def meeting_edit_page(booking_id):
        if not api['meeting_access_allowed'](current_user): abort(403)
        booking = db.session.get(MeetingBooking, booking_id)
        if not owned(booking): abort(403)
        return render_template('meeting_edit.html', booking=booking)

    @app.route('/api/meeting/bookings/<int:booking_id>/update', methods=['POST'])
    @login_required
    def meeting_update_api(booking_id):
        denied = api['meeting_access_response']()
        if denied: return denied
        data = request.get_json(silent=True)
        if not isinstance(data, dict): return jsonify(error='请求必须是 JSON 对象'), 400
        key = str(data.get('request_id') or '').strip()
        from meeting_titles import meeting_title
        try: title = meeting_title(data)
        except ValueError as exc: return jsonify(error=str(exc)),400
        start = api['parse_meeting_time'](data.get('start_time'))
        try: minutes = int(data.get('duration_minutes'))
        except (TypeError, ValueError): minutes = 0
        if not key or len(key)>64 or not title or not start or minutes not in {30,60,90,120,150,180,210,240}:
            return jsonify(error='主题、时间、时长或请求标识无效'),400
        payload = json.dumps({'title': title, 'start_time': start.isoformat(), 'duration_minutes': minutes}, sort_keys=True)
        max_future_days = api['meeting_settings']().max_future_days
        pre_cred_id = db.session.query(MeetingBooking.credential_id).filter_by(id=booking_id).scalar()
        try:
            api['_lock_meeting_schedule'](pre_cred_id)
        except TypeError:
            api['_lock_meeting_schedule']()
        booking = MeetingBooking.query.filter_by(id=booking_id).with_for_update().first()
        if not owned(booking): return jsonify(error='无权修改该会议'),403
        change = MeetingChange.query.filter_by(request_id=key).first()
        if change:
            if change.booking_id != booking_id or change.user_id != current_user.id: return jsonify(error='请求标识不可用'),403
            if change.payload_json != payload: return jsonify(error='重复请求内容不同'),409
            return jsonify(booking=api['_meeting_payload'](booking), idempotent=True)
        if booking.status not in {'pending','confirmed'} or booking.cancel_requested:
            return jsonify(error='仅可修改等待创建或已确认的未来会议；待核实记录须先核实'),409
        now = datetime.utcnow()
        if start <= now or booking.start_time <= now or start > now + timedelta(days=max_future_days):
            return jsonify(error='只能修改未来的会议，且不能超过预约范围'),400
        try: revision = int(data.get('revision'))
        except (ValueError, TypeError): return jsonify(error='请刷新后提交最新版本'),409
        if revision != booking.revision: return jsonify(error='会议已变更，请刷新后再修改'),409
        end = start + timedelta(minutes=minutes)
        conflict = api['meeting_conflict'](start,end,exclude_id=booking.id, credential_id=booking.credential_id)
        if conflict: return api['_meeting_conflict_response'](conflict)
        if booking.status == 'confirmed':
            if not booking.provider_meeting_id: return jsonify(error='远端会议标识缺失，需先核实'),409
            booking.previous_start_time, booking.previous_end_time = booking.start_time, booking.end_time
            booking.status = 'update_pending'
        booking.title, booking.start_time, booking.end_time = title, start, end
        booking.revision += 1
        booking.hidden_at = None
        booking.updated_at = now
        db.session.add(MeetingChange(request_id=key,booking_id=booking.id,user_id=current_user.id,
            payload_json=payload,revision=booking.revision,status='pending' if booking.status=='update_pending' else 'applied'))
        # Unsent reminders for the old revision must not be delivered.
        from models import MeetingNotification
        MeetingNotification.query.filter(MeetingNotification.booking_id==booking.id,MeetingNotification.event.in_(['meeting_reminder','series_reminder']),MeetingNotification.status.in_(['pending','retry'])).update({'status':'superseded'})
        from qq_notifications import supersede
        supersede(booking.id, commit=False)
        db.session.commit()
        if booking.status == 'pending':
            from meeting_notifications import enqueue
            enqueue(booking,'booking_changed')
        api['_kick_inline_meeting_worker'](booking.id)
        return jsonify(booking=api['_meeting_payload'](booking)),202

    @app.route('/meeting/series')
    @login_required
    def meeting_series_page():
        if not app.config.get("MEETING_SERIES_ENABLED", False): abort(404)
        if not api['meeting_series_allowed'](current_user): abort(403)
        # System administrators use this page for their own series; audit is separate.
        booking_ids = booking_scope(MeetingBooking.query, current_user).with_entities(MeetingBooking.series_id)
        rows = MeetingSeries.query.filter(MeetingSeries.user_id == current_user.id, MeetingSeries.id.in_(booking_ids)).options(selectinload(MeetingSeries.bookings)).order_by(MeetingSeries.id.desc()).limit(100).all()
        return render_template('meeting_series.html',series=rows,meeting_now=datetime.utcnow())

    @app.route('/api/meeting/series/<int:series_id>/shift',methods=['POST'])
    @login_required
    def meeting_series_shift(series_id):
        if not app.config.get("MEETING_SERIES_ENABLED", False): return jsonify(error="周期会议功能暂时关闭"),503
        denied=api['meeting_access_response']()
        if denied: return denied
        if not api['meeting_series_allowed'](current_user): return jsonify(error="没有周期会议调整权限"),403
        data=request.get_json(silent=True)
        if not isinstance(data,dict): return jsonify(error='请求无效'),400
        ids=data.get('booking_ids');key=str(data.get('request_id') or '')
        try: minutes=int(data.get('shift_minutes'))
        except (ValueError,TypeError): return jsonify(error='调整分钟数无效'),400
        if not isinstance(ids,list) or not ids or len(ids)>50 or any(type(i)!=int for i in ids) or len(set(ids))!=len(ids) or not key or len(key)>40 or abs(minutes)>43200 or minutes==0:
            return jsonify(error='请选择场次、调整分钟数和请求标识'),400
        payload=json.dumps({'ids':sorted(ids),'minutes':minutes},sort_keys=True)
        pre_cred_id = db.session.query(MeetingBooking.credential_id).filter_by(series_id=series_id).first()
        pre_cred_id = pre_cred_id[0] if pre_cred_id else None
        try:
            api['_lock_meeting_schedule'](pre_cred_id)
        except TypeError:
            api['_lock_meeting_schedule']()
        series=db.session.get(MeetingSeries,series_id)
        if not series or (series.user_id!=current_user.id and not current_user.is_system_admin): return jsonify(error='无权操作'),403
        rows = booking_scope(MeetingBooking.query.filter(MeetingBooking.series_id == series_id,
                              MeetingBooking.id.in_(ids)), current_user).order_by(MeetingBooking.id).with_for_update().all()
        if len(rows) != len(ids):
            return jsonify(error='所选场次不属于当前账号的系列'), 403
        previous=MeetingChange.query.filter_by(request_id=key+'-'+str(min(ids))).first()
        if previous:
            if previous.user_id!=current_user.id or previous.payload_json!=payload: return jsonify(error='请求标识不可用'),409
            return jsonify(idempotent=True),200
        now=datetime.utcnow();delta=timedelta(minutes=minutes);buffer=timedelta(minutes=api['meeting_settings']().buffer_minutes)
        windows=[]
        for b in rows:
            if b.status not in {'pending','confirmed'} or b.cancel_requested or b.start_time<=now or (b.status=='confirmed' and not b.provider_meeting_id): return jsonify(error='仅可调整未来等待创建或已确认的场次'),409
            start,end=b.start_time+delta,b.end_time+delta
            if start<=now or start>now+timedelta(days=api['meeting_settings']().max_future_days): return jsonify(error='调整时间超出范围'),400
            # Include selected old windows: remote updates are serial, not atomic.
            conflict=api['meeting_conflict'](start,end,exclude_id=b.id, credential_id=b.credential_id)
            if conflict: return api['_meeting_conflict_response'](conflict)
            if any(start<e+buffer and end+buffer>s for s,e in windows): return jsonify(error='调整后的场次互相冲突'),409
            windows.append((start,end))
        from models import MeetingNotification
        for b,(start,end) in zip(rows,windows):
            if b.status=='confirmed':
                b.previous_start_time,b.previous_end_time=b.start_time,b.end_time;b.status='update_pending'
            b.start_time,b.end_time=start,end;b.revision+=1;b.updated_at=now;b.hidden_at=None
            db.session.add(MeetingChange(request_id=key+'-'+str(b.id),booking_id=b.id,user_id=current_user.id,payload_json=payload,revision=b.revision,status='pending' if b.status=='update_pending' else 'applied'))
            MeetingNotification.query.filter(MeetingNotification.booking_id==b.id,MeetingNotification.event.in_(['meeting_reminder','series_reminder']),MeetingNotification.status.in_(['pending','retry'])).update({'status':'superseded'})
            from qq_notifications import supersede
            supersede(b.id, commit=False)
        db.session.commit()
        from meeting_notifications import enqueue
        for b in rows:
            if b.status=='pending': enqueue(b,'booking_changed')
        from meeting_operations import audit
        audit('series_shift',f'系列 {series_id} 调整 {len(rows)} 场，偏移 {minutes} 分钟',current_user)
        api['_kick_inline_meeting_worker']()
        return jsonify(message='冲突检查通过，已提交调整；远端逐场串行执行，请查看各场状态'),202


def statistics_period(args, now=None):
    now = now or datetime.utcnow()
    period = args.get('period','all')
    if period not in {'all','day','week','month'}: raise ValueError('统计周期无效')
    local = now+timedelta(hours=8)
    anchor = date.fromisoformat(args['date']) if args.get('date') else local.date()
    start=end=None
    if period=='day': start=anchor;end=start+timedelta(days=1)
    if period=='week': start=anchor-timedelta(days=anchor.weekday());end=start+timedelta(days=7)
    if period=='month':
        start=anchor.replace(day=1)
        end=date(start.year+1,1,1) if start.month==12 else date(start.year,start.month+1,1)
    return period, start, end


def statistics(args, now=None, *, query=None, breakdown_limit=None):
    from models import MeetingBooking
    period, start, end = statistics_period(args, now)
    if query is None:
        query = MeetingBooking.query
    query=query.filter(MeetingBooking.archived_at.is_(None))
    if start:
        query=query.filter(MeetingBooking.start_time >= datetime.combine(start,datetime.min.time())-timedelta(hours=8),
                           MeetingBooking.start_time < datetime.combine(end,datetime.min.time())-timedelta(hours=8))
    kind=args.get('kind');status=args.get('status');uid=args.get('user_id')
    if kind=='series': query=query.filter(MeetingBooking.series_id.isnot(None))
    elif kind=='scheduled': query=query.filter(MeetingBooking.kind=='scheduled',MeetingBooking.series_id.is_(None))
    elif kind=='instant': query=query.filter_by(kind='instant')
    elif kind: raise ValueError('会议类型无效')
    if status: query=query.filter_by(status=status)
    if uid:
        if not uid.isdigit(): raise ValueError('用户编号无效')
        query=query.filter_by(user_id=int(uid))
    from models import db, User
    from sqlalchemy import func, case, and_
    b=MeetingBooking
    duration=(func.extract('epoch',b.end_time-b.start_time)/60 if db.engine.dialect.name=='postgresql'
              else (func.julianday(b.end_time)-func.julianday(b.start_time))*1440)
    columns=[func.count(b.id).label('count'),func.coalesce(func.sum(duration),0).label('duration_minutes'),
        func.count(func.distinct(b.user_id)).label('users'),func.count(func.distinct(b.series_id)).label('series')]
    for label,condition in [('confirmed',b.status=='confirmed'),('cancelled',b.status=='cancelled'),('failed',b.status=='failed'),
        ('remote_unknown',b.status.in_(['remote_unknown','cancel_failed','update_failed'])),
        ('processing', b.status.in_(['pending','creating','update_pending','updating','cancel_pending','cancelling','reconciling'])),('instant',b.kind=='instant'),
        ('scheduled',and_(b.kind=='scheduled',b.series_id.is_(None))),('recurring',b.series_id.isnot(None))]:
        columns.append(func.coalesce(func.sum(case((condition,1),else_=0)),0).label(label))
    def values(row):
        result=dict(row._mapping)
        result['duration_minutes']=int(round(result['duration_minutes']))
        return result
    totals=values(query.with_entities(*columns).one())
    attempted=totals['confirmed']+totals['failed']+totals['cancelled']
    totals['success_rate']=round(totals['confirmed']*100/attempted,2) if attempted else 0
    totals['failure_rate']=round(totals['failed']*100/attempted,2) if attempted else 0
    totals['cancel_rate']=round(totals['cancelled']*100/attempted,2) if attempted else 0
    totals['cli_calls']=attempted
    totals['cli_timeouts']=query.filter(MeetingBooking.error_code.in_(['TIMEOUT','CLI_TIMEOUT'])).count()
    users=[]
    by_user = query.join(User,b.user_id==User.id).with_entities(b.user_id,User.username,User.display_name,*columns).group_by(b.user_id,User.username,User.display_name)
    by_user = by_user.order_by(func.count(b.id).desc(), b.user_id).limit(breakdown_limit) if breakdown_limit else by_user.order_by(b.user_id)
    for row in by_user.all():
        result=values(row);result['label']=result.pop('display_name') or result['username'];result.pop('username');users.append(result)
    day=(func.date(b.start_time+db.text("INTERVAL '8 hours'")) if db.engine.dialect.name=='postgresql'
         else func.date(b.start_time,'+8 hours'))
    daily=[]
    by_day = query.with_entities(day.label('date'),*columns).group_by(day)
    by_day = by_day.order_by(day.desc()).limit(breakdown_limit) if breakdown_limit else by_day.order_by(day)
    for row in by_day.all():
        result=values(row);result['date']=str(result['date']);daily.append(result)
    return {'scope':'MeetingBooking','timezone':'Asia/Shanghai','period':period,
        'from':str(start) if start else None,'until_exclusive':str(end) if end else None,
        'duration_basis':'预约时长（含已取消和失败记录），非实际通话时长','totals':totals,
        'by_user':users,'daily':daily}
