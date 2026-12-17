"""Personal delivery windows, separate from platform rate limits."""
from datetime import datetime, timedelta, timezone

WINDOW_DEFAULTS = {'quiet_enabled':False,'quiet_start':'22:00','quiet_end':'07:00',
    'work_hours_only':False,'work_start':'09:00','work_end':'18:00','work_days':'0,1,2,3,4',
    'notification_interval_minutes':0}


def update(row, body):
    from secretary import SecretaryError, _time
    from secretary_tasks import require_enabled
    if set(WINDOW_DEFAULTS).intersection(body):require_enabled()
    values={key:getattr(row,key) for key in WINDOW_DEFAULTS}
    for key in ['quiet_enabled','work_hours_only']:
        if key in body:
            if type(body[key]) is not bool:raise SecretaryError('INVALID_SETTING','通知时段开关必须是布尔值。')
            values[key]=body[key]
    for key in ['quiet_start','quiet_end','work_start','work_end']:
        if key in body:values[key]=_time(body[key],WINDOW_DEFAULTS[key])
    if 'work_days' in body:
        days=body['work_days']
        if not isinstance(days,str) or not days or len(days)>20 or any(value not in {'0','1','2','3','4','5','6'} for value in days.split(',')):
            raise SecretaryError('INVALID_SETTING','工作日请使用0至6，逗号分隔（0为周一）。')
        values['work_days']=','.join(sorted(set(days.split(','))))
    if 'notification_interval_minutes' in body:
        value=body['notification_interval_minutes']
        if type(value) is not int or not 0<=value<=120:
            raise SecretaryError('INVALID_SETTING','备忘通知间隔应为0至120分钟。')
        values['notification_interval_minutes']=value
    if values['quiet_start']==values['quiet_end'] or values['work_start']>=values['work_end']:
        raise SecretaryError('INVALID_SETTING','免打扰起止时间不能相同，工作开始应早于结束。')
    # Work-only plus quiet must leave an actual allowed minute on a workday.
    if values['work_hours_only'] and values['quiet_enabled']:
        def minutes(value):return int(value[:2])*60+int(value[3:])
        ws,we,qs,qe=[minutes(values[key]) for key in ['work_start','work_end','quiet_start','quiet_end']]
        if not any(not(qs<=m<qe if qs<qe else m>=qs or m<qe) for m in range(ws,we)):
            raise SecretaryError('INVALID_SETTING','免打扰覆盖了全部工作时间，请调整其中一个时段。')
    if values['notification_interval_minutes']!=row.notification_interval_minutes:
        row.notification_not_before=None
    for key,value in values.items():setattr(row,key,value)


def deferred_condition(model):
    from models import SecretaryPreference
    from sqlalchemy import and_
    newer=SecretaryPreference.query.filter(SecretaryPreference.user_id==model.user_id,
        SecretaryPreference.updated_at>model.claimed_at).exists()
    return and_(model.error_code=='PREFERENCE_DEFERRED',model.claimed_at.isnot(None),newer,
        model.status.in_(['pending','retry','email_pending','email_retry']))


def reconsider_deferred(model, now):
    """A committed preference change wakes deferred jobs without a network call.

    No preference-row locks are acquired here; sending retains its second gate.
    Only previously due jobs carrying our fixed defer marker are reconsidered.
    """
    from models import db
    condition=deferred_condition(model)
    if not db.session.query(model.id).filter(condition).first():return
    model.query.filter(condition).update(
            {'scheduled_at':now,'error_code':None,'claimed_at':None},synchronize_session=False)
    db.session.commit()


def window_after(pref, now, *, work=False):
    """Earliest allowed instant; DST transitions use real local roundtrips."""
    from secretary import _tz
    if not pref or not pref.quiet_enabled and not(work and pref.work_hours_only):return now
    tz=_tz(pref.timezone)
    candidate=now.replace(tzinfo=timezone.utc).astimezone(tz)
    for _ in range(20):
        clock=candidate.strftime('%H:%M')
        if pref.quiet_enabled:
            qs,qe=pref.quiet_start,pref.quiet_end
            quiet=qs<=clock<qe if qs<qe else clock>=qs or clock<qe
            if quiet:
                day=candidate.date()+timedelta(days=1 if qs>qe and clock>=qs else 0)
                # Preserve the second occurrence of a repeated wall-clock hour
                # on this day; fold=0 would move the boundary into the past.
                fold=candidate.fold if day==candidate.date() else 0
                local=datetime.combine(day,datetime.strptime(qe,'%H:%M').time(),tz).replace(fold=fold)
                candidate=local.astimezone(timezone.utc).astimezone(tz)
                continue
        if work and pref.work_hours_only and (str(candidate.weekday()) not in pref.work_days.split(',') or not pref.work_start<=clock<pref.work_end):
            day=candidate.date()
            if str(candidate.weekday()) in pref.work_days.split(',') and clock<pref.work_start:pass
            else:
                day+=timedelta(days=1)
                for _ in range(7):
                    if str(day.weekday()) in pref.work_days.split(','):break
                    day+=timedelta(days=1)
            fold=candidate.fold if day==candidate.date() else 0
            candidate=datetime.combine(day,datetime.strptime(pref.work_start,'%H:%M').time(),tz).replace(fold=fold).astimezone(timezone.utc).astimezone(tz)
            continue
        return max(now,candidate.astimezone(timezone.utc).replace(tzinfo=None))
    # Invalid persisted legacy data must defer safely, not bypass user's window.
    return now+timedelta(days=1)


def delivery_after(pref, now, event, *, reserve=False):
    # Tests initiated by the user are immediate; daily reports keep their own
    # chosen times. Only memos use work hours and spacing. QQ meeting reminders
    # honor quiet hours; transactional invitations/cancellations stay immediate.
    if event not in {'memo_reminder','morning_brief','weather_brief','meeting_reminder','weekly','monthly','overdue','deadline'}:return now
    from push_policy import defer
    now=defer(pref,now,event)
    candidate=window_after(pref,now,work=event=='memo_reminder')
    if pref and event=='memo_reminder' and pref.notification_interval_minutes:
        candidate=max(candidate,pref.notification_not_before or now)
        candidate=window_after(pref,candidate,work=True)
        if reserve and candidate<=now:pref.notification_not_before=now+timedelta(minutes=pref.notification_interval_minutes)
    return candidate
