"""Authenticated reminder settings, bounded operational views, transactional policy history."""
import hashlib
import json
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from flask import Blueprint,abort,current_app,jsonify,redirect,render_template,request
from flask_login import login_required,current_user
from push_policy import (BASE,EXTRA,DEFAULTS,EVENTS,NAMES,profile,read,save,apply,validate,
                         local_day,utc,slot,daily_at,now_utc)

WAIT={'pending','email_pending','retry','email_retry','sending','email_sending'}
BAD={'failed','unknown','email_unknown','delivery_unknown','dead','permanent_failure'}
OK={'sent','email_sent','delivered','accepted'}


def allowed():
    from permissions_catalog import user_has_permission
    return current_user.is_authenticated and current_user.is_active and current_app.config.get('SECRETARY_CENTER_ENABLED',True) and user_has_permission(current_user,'secretary.use')


def who(admin):
    if not current_user.is_active or not (current_user.is_system_admin if admin else allowed()):abort(403)


def stamp(t):
    return t.isoformat()+'Z' if t else None


def version(obj):
    return hashlib.sha256(json.dumps(obj,sort_keys=True,default=str).encode()).hexdigest()


def registry():
    from models import PushRule
    return {r.scope:json.loads(r.value) for r in PushRule.query.all()}


def _safe_notification_policy(user):
    try:
        from personal_email_service import get_unified_notification_policy
        return get_unified_notification_policy(user)
    except Exception:
        from models import QQUserBinding
        from reminder_channel import details
        qq_bound = QQUserBinding.query.filter_by(user_id=user.id, status='active').first() is not None
        addr, issue = details(user)
        email_state = {
            'email': addr or '',
            'configured': bool(addr),
            'email_enabled': bool(addr and not issue),
            'status': 'ready' if (addr and not issue) else ('unconfigured' if not addr else 'error'),
            'status_label': '已配置可用' if (addr and not issue) else ('未配置' if not addr else issue),
            'last_error': issue or '',
        }
        if qq_bound:
            return {
                'qq_bound': True,
                'qq_label': '已绑定 QQ 机器人',
                'email_state': email_state,
                'active_strategy': 'qq_primary_email_fallback',
                'strategy_label': 'QQ 优先 · 邮件兜底',
                'summary': '已绑定 QQ 机器人：QQ 优先通知，发送失败时自动通过邮件备用兜底',
            }
        return {
            'qq_bound': False,
            'qq_label': '未绑定 QQ 机器人',
            'email_state': email_state,
            'active_strategy': 'email_only',
            'strategy_label': '个人通知邮箱',
            'summary': '未绑定 QQ 机器人：将通过个人通知邮箱发送提醒与会议通知',
        }


def _meeting_item_meta(booking, now):
    from secretary_agenda import join_url as sanitize_join_url
    duration = int(round((booking.end_time - booking.start_time).total_seconds() / 60)) if (booking.start_time and booking.end_time) else 60
    can_edit = bool(
        booking.status in ('confirmed', 'pending')
        and not booking.cancel_requested
        and booking.start_time
        and booking.start_time > now
        and (booking.status != 'confirmed' or bool(booking.provider_meeting_id))
    )
    can_cancel = bool(
        booking.status in ('confirmed', 'pending', 'creating', 'failed')
        and not booking.cancel_requested
    )
    team_name = ''
    if getattr(booking, 'team', None) and getattr(booking.team, 'name', None):
        team_name = booking.team.name
    return {
        'entity_kind': 'meeting',
        'id': booking.id,
        'title': booking.title,
        'start_time': stamp(booking.start_time),
        'end_time': stamp(booking.end_time),
        'duration_minutes': duration,
        'status': booking.status,
        'revision': booking.revision,
        'provider_meeting_code': booking.provider_meeting_code or '',
        'join_url': sanitize_join_url(booking.provider_join_url),
        'team_name': team_name,
        'can_edit': can_edit,
        'can_cancel': can_cancel,
    }


def _memo_item_meta(memo, parent_rules=None):
    from secretary_repeats import payload as repeat_payload
    rp = repeat_payload(memo)
    rule = rp['repeat']
    until = rp['repeat_until']
    if memo.repeat_parent_id and parent_rules and memo.repeat_parent_id in parent_rules:
        parent_spec = parent_rules[memo.repeat_parent_id]
        if rule == 'none':
            rule = parent_spec.get('rule', 'none')
        if not until:
            until = parent_spec.get('until')
    return {
        'entity_kind': 'memo',
        'id': memo.id,
        'text': memo.text,
        'due_at': stamp(memo.due_at),
        'deadline_at': stamp(memo.deadline_at),
        'priority': memo.priority,
        'status': memo.status,
        'revision': memo.revision,
        'repeat': rule,
        'repeat_until': until,
        'repeat_parent_id': memo.repeat_parent_id,
        'repeat_occurrence_at': stamp(memo.repeat_occurrence_at),
        'is_recurring': bool(memo.repeat_parent_id or (rule and rule != 'none')),
        'can_edit': True,
    }


def timeline(user,pref,values,person,now,admin=False):
    from models import db,SecretaryDelivery as D,QQNotificationDelivery as Q,SecretaryMemo as M,MeetingBooking
    from secretary_preferences import window_after
    from secretary import _memo_version
    local=local_day(now,pref)
    end=now+timedelta(days=7)
    until=datetime.fromisoformat(person['until']) if person.get('until') else now
    items=[]
    if not values['enabled']:return []
    from models import QQUserBinding
    from reminder_channel import recipient as _recipient
    qq=values['qq_enabled'] and QQUserBinding.query.filter_by(user_id=user.id,status='active').first() is not None
    mail=values['email_enabled'] and bool(_recipient(user))
    seen_memo_ids=set()
    seen_meeting_ids=set()

    def add(event,at,label,kind,token=None,channel='',expires=None,extra=None):
        if not channel:
            channel='QQ' if qq else '邮件'
        at=window_after(pref,max(until,at),work=event=='memo_reminder')
        if now<=at<end and (not expires or at<expires):
            entry=dict(event=event,at=stamp(at),label=label,kind=kind,token=token,channel=channel)
            if extra:
                entry.update(extra)
            items.append(entry)

    for model,src in ((D,'s'),(Q,'q')):
        q=model.query.filter(model.user_id==user.id,model.scheduled_at>=now,model.scheduled_at<end,
                             model.status.in_(WAIT)).order_by(model.scheduled_at)
        for row in q.limit(80):
            if src=='q' and row.event!='meeting_reminder':continue
            if row.event in EVENTS and not values[EVENTS[row.event][1]]:continue
            token=f'{src}:{row.id}' if not row.invocation_started_at and not row.attempts and not getattr(row,'email_attempts',0) else None
            ch='邮件' if row.status.startswith('email') or not row.target_openid or not values['qq_enabled'] else 'QQ'
            if src=='q':
                booking=row.booking
                if not booking or booking.status in ('cancelled','cancel_pending','cancelling') or booking.hidden_at or booking.archived_at:
                    continue
                if booking.id in seen_meeting_ids:
                    continue
                seen_meeting_ids.add(booking.id)
                extra=_meeting_item_meta(booking, now) if not admin else {'entity_kind':'meeting','id':booking.id}
                add(row.event,row.scheduled_at,NAMES.get(row.event,'通知') if admin else booking.title,'已排队',token,ch,booking.start_time,extra=extra)
            else:
                extra=None
                label=NAMES.get(row.event,'通知')
                if row.memo_id:
                    memo=db.session.get(M, row.memo_id)
                    if not memo or memo.status!='open' or memo.reminder_suppressed:
                        continue
                    if memo.id in seen_memo_ids:
                        continue
                    seen_memo_ids.add(memo.id)
                    extra=_memo_item_meta(memo) if not admin else {'entity_kind':'memo','id':memo.id}
                    if not admin:
                        label=memo.text[:50]
                elif row.event in ('morning_brief','weather_brief','weekly','monthly','overdue'):
                    extra={'entity_kind':'digest','can_skip':True}
                add(row.event,row.scheduled_at,label,'已排队',token,ch,row.expires_at,extra=extra)

    if values['memo_enabled'] or values['deadline_enabled']:
        memos=M.query.filter(M.user_id==user.id,M.status=='open',M.reminder_suppressed.is_(False),
            ((M.due_at>=now)&(M.due_at<end))|((M.deadline_at>=now)&(M.deadline_at<end+timedelta(days=7)))).limit(100).all()
        parent_ids={m.repeat_parent_id for m in memos if m.repeat_parent_id}
        parent_rules={}
        if parent_ids:
            for p_row in M.query.filter(M.id.in_(parent_ids)).all():
                if p_row.repeat_json:
                    try:
                        parent_rules[p_row.id]=json.loads(p_row.repeat_json)
                    except ValueError:
                        pass
        for m in memos:
            if m.id in seen_memo_ids:
                continue
            for e,t in [('memo_reminder',m.due_at),('deadline',m.deadline_at-timedelta(minutes=values['deadline_minutes']) if m.deadline_at else None)]:
                if t and t>=now and values[EVENTS[e][1]]:
                    if e=='deadline' and m.due_at and abs((m.due_at-t).total_seconds())<300 and values['memo_enabled']:continue
                    if m.id in seen_memo_ids:
                        break
                    token=f'{e}#{m.id}#{_memo_version(m)}'
                    decision=person.get('slots',{}).get(token)
                    if decision=='skip':continue
                    if decision=='later':t+=timedelta(minutes=30)
                    seen_memo_ids.add(m.id)
                    extra=_memo_item_meta(m, parent_rules) if not admin else {'entity_kind':'memo','id':m.id}
                    add(e,t,NAMES[e] if admin else m.text[:50],'预计',token,expires=m.deadline_at if e=='deadline' else None,extra=extra)

    if not admin and values['meeting_reminders_enabled']:
        from meeting_scope import booking_scope
        bookings=booking_scope(
            MeetingBooking.query.filter(
                MeetingBooking.user_id==user.id,
                MeetingBooking.status.in_(['confirmed','pending','update_pending']),
                MeetingBooking.hidden_at.is_(None),
                MeetingBooking.archived_at.is_(None),
                MeetingBooking.start_time>=now,
                MeetingBooking.start_time<end,
            ),
            user,
        ).order_by(MeetingBooking.start_time, MeetingBooking.id).limit(40).all()
        lead=timedelta(minutes=values.get('meeting_reminder_minutes',10))
        for b in bookings:
            if b.id in seen_meeting_ids:
                continue
            seen_meeting_ids.add(b.id)
            remind_at=max(now, b.start_time - lead)
            add('meeting_reminder', remind_at, b.title, '预计', None, expires=b.end_time, extra=_meeting_item_meta(b, now))

    for offset in range(8):
        day=local.date()+timedelta(days=offset)
        for event in ('morning_brief','weather_brief','weekly','monthly','overdue'):
            if not values[EVENTS[event][1]] or (event=='weather_brief' and not pref.location_name):continue
            when=daily_at(day,event,values,person,local.tzinfo)
            if not when or when<local or when>=local+timedelta(days=7):continue
            if any(i['event']==event and local_day(datetime.fromisoformat(i['at'][:-1]),pref).date()==day for i in items):continue
            expires=min(utc(when)+timedelta(hours=4),utc(datetime.combine(day+timedelta(days=1),datetime.min.time(),local.tzinfo)))
            add(event,utc(when),NAMES[event],'有逾期时' if event=='overdue' else '预计',slot(event,day),expires=expires,extra={'entity_kind':'digest','can_skip':True})
    return sorted(items,key=lambda i:i['at'])[:100]


def records(admin,now,zone):
    from models import db,SecretaryDelivery,QQNotificationDelivery,MeetingNotification
    from sqlalchemy import func
    today=utc(now.replace(tzinfo=timezone.utc).astimezone(zone).replace(hour=0,minute=0,second=0,microsecond=0))
    stats=dict(total=0,ok=0,bad=0,wait=0)
    trend=[0]*7
    results=[]
    for model,src in ((SecretaryDelivery,'s'),(QQNotificationDelivery,'q'),(MeetingNotification,'m')):
        q=model.query
        if not admin:q=q.filter_by(user_id=current_user.id)
        for st,count in q.with_entities(model.status,func.count()).filter(model.scheduled_at>=today,
            model.scheduled_at<today+timedelta(days=1)).group_by(model.status):
            stats['total']+=count
            for key,group in [('ok',OK),('bad',BAD),('wait',WAIT)]:
                if st in group:stats[key]+=count
        if admin:
            import sqlalchemy as sa
            day=func.date(model.sent_at+sa.text("interval '8 hours'")) if db.engine.dialect.name=='postgresql' else func.date(model.sent_at,'+8 hours')
            for dt,count in q.with_entities(day,func.count()).filter(model.sent_at>=today-timedelta(days=6)).group_by(day):
                i=(datetime.fromisoformat(str(dt)).date()-(today+timedelta(hours=8)).date()).days+6
                if 0<=i<7:trend[i]+=count
        for row in q.order_by(model.scheduled_at.desc(),model.id.desc()).limit(250):
            st=row.status
            mail=src=='m' or src=='s' and (st.startswith('email') or row.email_attempts>0)
            if src in ('s','q') and st=='sent' and row.provider_message_id:st='accepted'
            event='会议邮件兜底' if row.event.startswith('qq_fallback') else NAMES.get(row.event,'其他通知')
            results.append(dict(id=f'{src}:{row.id}',user=row.user_id,event=event,status=st,
                channel='邮件' if mail else 'QQ',at=stamp(row.scheduled_at),sent=stamp(row.sent_at),
                error=row.error_code or '',attempts=row.attempts+getattr(row,'email_attempts',0),
                retry=src=='s' and st=='failed' and not row.invocation_started_at and not row.attempts and
                not row.email_attempts and row.expires_at and row.expires_at>now,
                group='ok' if st in OK else 'bad' if st in BAD else 'wait' if st in WAIT else 'other'))
    return dict(stats=stats,trend=trend,logs=sorted(results,key=lambda x:x['at'],reverse=True)[:500])


def snapshot(admin):
    from models import db,User,Team,SecretaryPreference as P,PushRevision,QQUserBinding,MeetingPreference
    from secretary import get_or_create_preference
    from reminder_channel import recipient as _recipient
    now=now_utc()
    data=dict(actor=current_user.id,order=list(EVENTS),events=EVENTS,defaults=DEFAULTS,now=stamp(now))
    if admin:
        rules=registry()
        prefs={p.user_id:p for p in P.query.all()}
        data.update(teams={str(t.id):t.name for t in Team.query.filter_by(status='active')},
                    system=rules.get('system',{}),users=[],schedule=[])
        qq={u for u, in db.session.query(QQUserBinding.user_id).filter_by(status='active')}
        mail={u.id for u in User.query.filter_by(is_active_flag=True) if _recipient(u)}
        for u in User.query.filter_by(is_active_flag=True).order_by(User.id):
            p=prefs.get(u.id)
            v,src,locks,_=profile(u,p,rules)
            data['users'].append(dict(id=u.id,name=u.display_name or u.username,team=u.team_id,
                values=v,sources=src,locks=locks,qq=u.id in qq,email=u.id in mail))
            if p and v['enabled'] and ((u.id in qq and v['qq_enabled']) or (u.id in mail and v['email_enabled'])):
                local=local_day(now,p)
                person=rules.get(f'user:{u.id}',{})
                from secretary_preferences import window_after
                for e in ('morning_brief','weather_brief','weekly','monthly','overdue'):
                    if not v[EVENTS[e][1]]:continue
                    for offset in range(8):
                        dt=daily_at(local.date()+timedelta(days=offset),e,v,person,local.tzinfo)
                        if dt and dt>local:
                            start=utc(dt)
                            at=window_after(p,max(start,datetime.fromisoformat(person['until']) if person.get('until') else start))
                            if at<start+timedelta(hours=4) and local_day(at,p).date()==dt.date() and at<now+timedelta(days=7):
                                data['schedule'].append(dict(at=stamp(at),event=e,user=u.id,label=NAMES[e],kind='预计'))
                            break
        from models import QQNotificationDelivery,SecretaryDelivery
        for model in (QQNotificationDelivery,SecretaryDelivery):
            query=model.query.filter(model.status.in_(WAIT),model.scheduled_at>=now,model.scheduled_at<now+timedelta(days=7))
            for item in query.order_by(model.scheduled_at).limit(300):
                if item.user_id:
                    data['schedule'].append(dict(at=stamp(item.scheduled_at),event=item.event,user=item.user_id,
                        label=NAMES.get(item.event,'其他通知'),kind='已排队'))
        data['schedule'].sort(key=lambda i:i['at'])
        data['history']=[dict(id=r.id,at=stamp(r.created),label=r.label,actor=r.actor) for r in
                         PushRevision.query.filter(PushRevision.label.like('管理%')).order_by(PushRevision.id.desc()).limit(30)]
        data['version']=version([data['users'],rules])
        zone=ZoneInfo('Asia/Shanghai')
    else:
        u=current_user
        p=get_or_create_preference(u,commit=True)
        person=read(f'user:{u.id}')
        v,src,locks,own=profile(u,p)
        zone=ZoneInfo(p.timezone)
        qq=QQUserBinding.query.filter_by(status='active',user_id=u.id).first() is not None
        from reminder_channel import details
        email_address,email_issue=details(u)
        policy=_safe_notification_policy(u)
        email_state=policy.get('email_state') or {}
        if email_state.get('email'):
            email_address=email_state['email']
        if email_state.get('status')=='ready':
            email_issue=''
        elif email_state.get('last_error') or email_state.get('status_label'):
            email_issue=email_state.get('last_error') or email_state.get('status_label')
        data.update(email_address=email_address,email_issue=email_issue,personal_mail=u.is_independent_user,notification_policy=policy)
        mail=bool(email_state.get('email_enabled') and email_state.get('smtp_ready', True)) or (bool(_recipient(u)) and not email_issue)
        ready=(qq and v['qq_enabled']) or (mail and v['email_enabled'])
        data.update(values=v,sources=src,locks=locks,own=list(own),location=p.location_name,
            mode=person.get('mode','自定义'),until=person.get('until'),qq=qq,email=mail,
            schedule=timeline(u,p,v,person,now) if ready else [],version=version([person,v,p.location_name,src]))
    data['timezone']=str(zone)
    data.update(records(admin,now,zone))
    return data


def failure(message):
    from secretary import SecretaryError
    raise SecretaryError('PUSH_CONFLICT',message,409)


def personal(b,user,p,person):
    from secretary import update_preferences
    action=b.get('action')
    values,_,locks,own=profile(user,p)
    person['own']=dict(own)
    if action=='pause':
        t=b.get('until')
        if not t:person.pop('until',None)
        else:
            try:
                dt=datetime.fromisoformat(t)
                if dt.tzinfo is None:dt=dt.replace(tzinfo=ZoneInfo(p.timezone))
                when=utc(dt)
            except (ValueError,TypeError):abort(400)
            if not now_utc()<when<now_utc()+timedelta(days=366):failure('请选择未来一年内的时间')
            person['until']=when.isoformat()
    elif action=='slot':
        token=b.get('token')
        if token not in [x['token'] for x in timeline(user,p,values,person,now_utc()) if x['token']]:abort(403)
        if b.get('value') not in ('skip','later'):abort(400)
        if '#' in token:
            event,ident,_=token.split('#')
            if EVENTS[event][1] in locks:abort(403)
            slots=person.setdefault('slots',{})
            if b['value']=='later':
                if slots.get(token)=='later':failure('这次提醒已经延后')
                if event=='deadline' and values['deadline_minutes']<=30:failure('延后将超过截止时间')
            slots[token]=b['value']
            if len(slots)>500:failure('单次调整记录已满，请清理历史设置')
        elif '@' in token:
            event,day=token.split('@')
            if EVENTS[event][1] in locks:abort(403)
            slots=person.setdefault('slots',{})
            if b['value']=='later' and (slots.get(token)=='later' or values[EVENTS[event][2]]>='23:30'):
                failure('仅支持当天延后一次，且不可跨日')
            slots[token]=b['value']
            today=str(local_day(now_utc(),p).date())
            person['slots']={k:v for k,v in slots.items() if '#' in k or k.split('@')[-1]>=today}
        else:
            from models import SecretaryDelivery,QQNotificationDelivery
            src,ident=token.split(':')
            model=SecretaryDelivery if src=='s' else QQNotificationDelivery
            row=model.query.filter_by(id=int(ident),user_id=user.id).with_for_update().populate_existing().first()
            if not row or row.status not in {'pending','email_pending'} or row.invocation_started_at or row.attempts or getattr(row,'email_attempts',0):failure('任务已变化，请刷新')
            if row.event not in EVENTS or EVENTS[row.event][1] in locks:abort(403)
            if b['value']=='skip':row.status='superseded'
            else:
                when=row.scheduled_at+timedelta(minutes=30)
                if when>=(row.expires_at if src=='s' else row.booking.start_time):failure('延后将超过有效时间')
                row.scheduled_at=when
    elif action=='location':
        value=b.get('location')
        if not isinstance(value,str) or not 1<=len(value.strip())<=100:abort(400)
        update_preferences(user,{'location':value},commit=False)
    elif action=='reset':
        field=b.get('field')
        if field:
            if not isinstance(field,str) or field not in DEFAULTS:abort(400)
            person['own'].pop(field,None)
        else:
            for key in ['own','until','slots','saved']:person.pop(key,None)
            person['own']={}
        person['mode']='自定义'
    elif action=='mode':
        mode=b.get('mode')
        if mode not in ['精简','智能','全面','自定义']:abort(400)
        if person.get('mode','自定义')=='自定义':person['saved']=dict(own)
        if mode=='自定义':person['own']=person.get('saved',own)
        else:
            on={'memo_reminder','meeting_reminder','deadline'}
            if mode!='精简':on|={'morning_brief','weather_brief','followup'}
            if mode=='全面':on=set(EVENTS)
            person['own'].update({e[1]:k in on for k,e in EVENTS.items() if e[1] not in locks})
            for k,v in {'enabled':True,'report':'精简' if mode=='精简' else '详细' if mode=='全面' else '标准',
                        'weather_am':mode!='精简','agenda_enabled':mode!='精简','notification_interval_minutes':5 if mode=='智能' else 0}.items():
                if k not in locks:person['own'][k]=v
        person['mode']=mode
    elif action=='patch':
        patch=b.get('patch')
        validate(patch)
        if patch.keys() & locks.keys():abort(403)
        person['own'].update(patch)
        person['mode']='自定义'
    else:abort(400)


def edit(admin,b):
    import sqlalchemy as sa
    from models import db,User,Team,PushRevision,SecretaryPreference
    from secretary import get_or_create_preference
    if db.engine.dialect.name=='postgresql':
        db.session.execute(sa.text('SELECT pg_advisory_xact_lock(9127341)'))
    state=snapshot(admin)
    if state['version']!=b.get('version'):failure('设置已在其他窗口变更，请刷新后再试')
    actor=current_user.id
    action=b.get('action')
    prefix='管理' if admin else '个人'
    changes={}
    users=[]
    if action=='undo':
        if type(b.get('id'))!=int:abort(400)
        rev=db.session.get(PushRevision,b['id'])
        if not rev or rev.actor!=actor or not rev.label.startswith(prefix):abort(403)
        after=json.loads(rev.after_json)
        if any(read(k)!=v for k,v in after.items()):failure('此版本之后已有修改，不能覆盖')
        changes=json.loads(rev.before_json)
        if admin:users=User.query.filter_by(is_active_flag=True).all()
        else:
            if set(changes)!={f'user:{actor}'}:abort(403)
            users=[current_user]
        title='撤销设置'
    elif not admin:
        users=[current_user]
        key=f'user:{actor}'
        p=get_or_create_preference(current_user)
        person=read(key)
        personal(b,current_user,p,person)
        changes[key]=person
        title='修改提醒'
    elif action=='policy':
        kind=b.get('kind')
        scope=b.get('scope')
        patch=b.get('patch')
        if kind not in ('defaults','force','release','clear'):abort(400)
        validate(patch)
        if scope=='system':
            keys=['system']
            users=User.query.filter_by(is_active_flag=True).all()
        elif scope=='team':
            team=b.get('team')
            if type(team)!=int or not Team.query.filter_by(id=team,status='active').first():abort(400)
            keys=[f'team:{team}']
            users=User.query.filter_by(team_id=team,is_active_flag=True).all()
        elif scope=='users':
            ids=b.get('ids')
            if not isinstance(ids,list) or not 1<=len(ids)<=500 or any(type(i)!=int for i in ids):abort(400)
            users=User.query.filter(User.id.in_(ids),User.is_active_flag.is_(True)).all()
            if len(users)!=len(set(ids)):failure('用户范围已变化')
            keys=[f'user:{u.id}' for u in users]
        else:abort(400)
        for key in keys:
            rule=read(key)
            layer='force' if kind in ('force','release') else 'defaults'
            dest=rule.setdefault(layer,{})
            if kind in ('release','clear'):
                for field in patch:dest.pop(field,None)
            else:dest.update(patch)
            changes[key]=rule
        title=f'{scope} · {kind} · '+','.join(patch)
    elif action=='halt':
        if type(b.get('value'))!=bool:abort(400)
        users=User.query.filter_by(is_active_flag=True).all()
        changes['system']={**read('system'),'halt':b['value']}
        title='暂停秘书推送' if b['value'] else '恢复秘书推送'
    elif action=='template':
        event,value=b.get('event'),b.get('value')
        if not isinstance(event,str) or event not in EVENTS or event in ('weather_brief','meeting_reminder','followup') or not isinstance(value,str) or len(value)>60:abort(400)
        rule=read('system')
        rule.setdefault('templates',{})[event]=value.strip()
        changes['system']=rule
        title='修改标题前缀 · '+NAMES[event]
    elif action=='retry':
        from models import SecretaryDelivery
        from secretary import _invalid
        if type(b.get('id'))!=int:abort(400)
        row=SecretaryDelivery.query.filter_by(id=b.get('id')).with_for_update().first()
        if not row or row.status!='failed' or row.invocation_started_at or row.sent_at or row.attempts or row.email_attempts or _invalid(row,now_utc()):
            failure('无法确认未发出，已阻止重试')
        row.status='pending' if row.target_openid else 'email_pending'
        row.scheduled_at=now_utc()
        title='重排未调用任务'
    else:abort(400)
    before={k:read(k) for k in changes}
    # Freeze old overrides before changing defaults or releasing forced policy.
    old_rules=registry()
    prefs={p.user_id:p for p in SecretaryPreference.query.filter(SecretaryPreference.user_id.in_([u.id for u in users])).all()}
    for u in users:
        k=f'user:{u.id}'
        if 'own' not in old_rules.get(k,{}):
            own=profile(u,prefs.get(u.id),old_rules)[3]
            if k in changes and 'own' not in changes[k]:changes[k]['own']=own
            if k not in changes:save(k,{**old_rules.get(k,{}),'own':own})
            if k in before:before[k]['own']=own
    for k,v in changes.items():save(k,v)
    rules=registry()
    changed=0
    for u in users:
        p=prefs.get(u.id) or get_or_create_preference(u)
        v=profile(u,p,rules)[0]
        if any(getattr(p,k)!=v[k] for k in BASE) or not admin:changed+=1
        if not admin or any(getattr(p,k)!=v[k] for k in BASE):apply(u,p,v)
    rev=PushRevision(actor=actor,label=(prefix+' · '+title+f' · {len(users)} 人')[:160],
        before_json=json.dumps(before),after_json=json.dumps(changes))
    db.session.add(rev)
    db.session.flush()
    ident=rev.id
    db.session.commit()
    return dict(id=ident,changed=changed,undo=action not in ('retry','location','slot'))


def register(app,limiter):
    bp=Blueprint('push_center',__name__)
    bp.add_app_template_global(allowed,'push_allowed')
    @bp.after_request
    def private(response):
        response.headers['Cache-Control']='private, no-store'
        return response

    @bp.get('/secretary/reminders')
    @bp.get('/reminders')
    def page():
        if not current_user.is_authenticated:
            from urllib.parse import quote
            from flask import flash, url_for
            flash('请先登录后再访问该页面。', 'warning')
            dest = '/secretary'
            return redirect(f"{url_for('login')}?next={quote(dest, safe='')}", code=302)
        who(False)
        return redirect('/secretary#reminders', code=302)

    @bp.route('/api/secretary/reminders',methods=['GET','POST'])
    @bp.route('/api/reminders',methods=['GET','POST'])
    @login_required
    @limiter.limit('90 per minute')
    def api():
        from secretary import SecretaryError
        from models import db
        admin=False
        who(admin)
        try:
            if request.method=='GET':return jsonify(snapshot(admin))
            b=request.get_json(silent=True)
            if not isinstance(b,dict) or len(request.data)>65536 or not isinstance(b.get('action'),str):abort(400)
            return jsonify(edit(admin,b))
        except SecretaryError as e:
            db.session.rollback()
            return jsonify(error=e.message),e.status
    app.register_blueprint(bp)
