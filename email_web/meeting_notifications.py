"""Idempotent email outbox for V2 meeting events.

Notifications are deliberately independent of meeting creation. A mail
failure changes only the notification row and never the booking state.
"""
from __future__ import annotations

import os
import json
import smtplib
import ssl
from datetime import datetime, timedelta
from email.message import EmailMessage
from sqlalchemy import and_, case, func, or_

from models import MeetingBooking, MeetingNotification, MeetingPreference, User, db
from idle_schedule import idle_recovery_delay
from shared_io import Lease


def _notify_notifications_lane():
    try:
        from pg_notify import notify_lane
        notify_lane('notifications')
    except Exception:
        pass


def notification_email(user: User) -> str:
    if not user: return ""
    preference = db.session.get(MeetingPreference, user.id)
    return (preference.email if preference and preference.email else
            user.username + "@qq.com" if user.username.isdigit() else user.alert_email or user.bound_email or "").strip()


def _recipient(user: User) -> str:
    if not user: return ""
    preference = db.session.get(MeetingPreference, user.id)
    return "" if preference and not preference.email_enabled else notification_email(user)


def snapshot(booking):
    return json.dumps({"title": booking.title, "start": booking.start_time.isoformat(),
        "end": booking.end_time.isoformat(), "code": booking.provider_meeting_code,
        "url": booking.provider_join_url}, ensure_ascii=False)


def enqueue_failure(booking, event="booking_failed"):
    count = 0
    from models import MeetingAuthAccess
    # Failure alerts are independent of normal meeting reminders. Send only to
    # system administrators and explicitly delegated OAuth operators; never
    # broadcast to unrelated users.
    delegated = {row.user_id for row in MeetingAuthAccess.query.filter_by(enabled=True).all()}
    recipients = []
    for user in User.query.filter(User.is_active_flag.is_(True)).all():
        if (user.is_system_admin or user.id in delegated) and notification_email(user):
            recipients.append(user)
    for user in recipients:
        row = MeetingNotification(booking_id=booking.id, user_id=user.id, event=event,
            revision=booking.revision, channel="email", scheduled_at=datetime.utcnow(), snapshot_json=snapshot(booking))
        from sqlalchemy.exc import IntegrityError
        try:
            with db.session.begin_nested():
                db.session.add(row); db.session.flush()
            count += 1
        except IntegrityError:
            pass
    db.session.commit()
    wake_mailer()
    if count > 0:
        _notify_notifications_lane()
    return count


def enqueue(booking: MeetingBooking, event: str, *, scheduled_at=None, user_ids=None) -> int:
    scheduled_at = scheduled_at or datetime.utcnow()
    # One delivery: To the booking owner; selected system users are real Cc headers.
    ids = [booking.user_id]
    count = 0
    for user_id in sorted(set(ids)):
        if not _recipient(db.session.get(User, user_id)):
            continue
        row = MeetingNotification(booking_id=booking.id, user_id=user_id, event=event,
                                  revision=booking.revision, channel="email", scheduled_at=scheduled_at, snapshot_json=snapshot(booking))
        try:
            with db.session.begin_nested():
                db.session.add(row)
                db.session.flush()
            count += 1
        except __import__("sqlalchemy").exc.IntegrityError:
            pass
    db.session.commit()
    if event in {"booking_confirmed", "booking_changed"} and booking.status == "confirmed" and os.environ.get("MEETING_EMAIL_NOTIFICATION_ENABLED", "false").lower() == "true":
        schedule_reminders(booking)
    wake_mailer()
    if count > 0:
        _notify_notifications_lane()
    return count


def _message(booking, user, event, saved=None) -> EmailMessage:
    data = json.loads(saved) if saved else json.loads(snapshot(booking))
    original_event = data.get('original_event', event) if event.startswith('qq_fallback_') else event
    subject = {"booking_confirmed": "腾讯会议预约成功", "booking_changed": "腾讯会议预约已变更",
               "booking_cancelled": "腾讯会议预约已取消", "meeting_reminder": "腾讯会议即将开始", "series_reminder": "周期会议提前两天提醒", "mail_delivery_alert": "腾讯会议邮件通知异常：请检查发送记录", "booking_failed": "腾讯会议创建异常：请立即检查"}.get(original_event, "腾讯会议通知")
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = os.environ.get("ALERT_SMTP_USERNAME", "")
    fallback_email = str(data.get("fallback_email") or "").strip()
    message["To"] = fallback_email or (notification_email(user) if event in {"booking_failed", "mail_delivery_alert"} else _recipient(user))
    if event not in {"booking_failed", "mail_delivery_alert"} and not event.startswith("qq_fallback_"):
        cc=sorted({_recipient(item.user) for item in booking.recipients if item.user_id!=booking.user_id and _recipient(item.user)})
        cc=[address for address in cc if address!=message['To']]
        if cc: message['Cc']=', '.join(cc)
    message['Message-ID']=f'<meeting-{booking.id}-{event}-{booking.revision}-{user.id}@email-fetcher.local>'
    start = datetime.fromisoformat(data['start']) + timedelta(hours=8)
    end = datetime.fromisoformat(data['end']) + timedelta(hours=8)
    code = str(data.get('code') or '')
    if len(code) == 9 and code.isdigit(): code = '-'.join(code[i:i+3] for i in range(0,9,3))
    body = [f"会议：{data['title']}", f"开始时间（北京时间）：{start:%Y-%m-%d %H:%M}",
            f"结束时间（北京时间）：{end:%Y-%m-%d %H:%M}",
            f"预约人：{booking.user.display_name or booking.user.username}",
            f"#腾讯会议：{code or '尚未生成（未完成远端创建）'}"]
    if data.get('removed_participant'):
        body = body[:4] + ['你的参会邀请已移除，请以新的参会安排为准。']
    elif data.get('url'): body.append(f"会议链接：{data['url']}")
    if original_event == 'booking_cancelled': body.insert(0, '该预约已取消，请勿按原安排参会。')
    if original_event in {"meeting_reminder", "series_reminder"}:
        body.insert(0, "会议即将开始，请提前准备。")
    if event.startswith("qq_fallback_"):
        body.insert(0, "QQ 主动消息发送失败，已切换邮件通知。")
    if event in {"booking_failed", "mail_delivery_alert"}:
        body += [f"预约编号：{booking.id}", f"状态：{booking.status}", f"错误码：{booking.error_code or 'UNKNOWN'}", "请登录网站核实。远端状态不明时请勿重复创建。"]
    message.set_content("\n".join(body))
    return message


def smtp_error_code(exc, phase='connect'):
    if isinstance(exc,smtplib.SMTPAuthenticationError): return 'SMTP_AUTH_REJECTED'
    if isinstance(exc,smtplib.SMTPRecipientsRefused): return 'SMTP_RECIPIENT_REJECTED'
    if isinstance(exc,smtplib.SMTPSenderRefused): return 'SMTP_SENDER_REJECTED'
    if isinstance(exc,smtplib.SMTPDataError): return 'SMTP_DATA_REJECTED'
    if isinstance(exc,(TimeoutError, __import__('socket').timeout)): return 'SMTP_'+phase.upper()+'_TIMEOUT'
    if isinstance(exc,ssl.SSLError): return 'SMTP_TLS_ERROR'
    if isinstance(exc,smtplib.SMTPServerDisconnected): return 'SMTP_DISCONNECTED'
    if isinstance(exc,OSError): return 'SMTP_NETWORK_ERROR'
    if isinstance(exc,ValueError): return 'SMTP_CONFIG_INVALID'
    return 'SMTP_ERROR'


def smtp_config():
    return dict(host=os.environ.get('ALERT_SMTP_HOST','smtp.qq.com').strip() or 'smtp.qq.com',
        port=int(os.environ.get('ALERT_SMTP_PORT','465')),
        username=os.environ.get('ALERT_SMTP_USERNAME','').strip(),
        password=os.environ.get('ALERT_SMTP_AUTH_CODE','').strip())


def smtp_probe():
    smtp=None;phase='connect'
    try:
        cfg=smtp_config()
        if not cfg['username'] or not cfg['password']: return 'SMTP_CONFIG_INCOMPLETE'
        smtp=smtplib.SMTP_SSL(cfg['host'],cfg['port'],timeout=10,context=ssl.create_default_context())
        phase='login';smtp.login(cfg['username'],cfg['password'])
        phase='noop';smtp.noop()
        return 'ok'
    except Exception as exc: return smtp_error_code(exc,phase)
    finally:
        if smtp:
            try: smtp.close()
            except Exception: pass


def _fallback_window(row, now):
    if not row.event.startswith('qq_fallback_'):return now
    data=json.loads(row.snapshot_json or '{}')
    if data.get('original_event')!='meeting_reminder':return now
    from models import SecretaryPreference,QQNotificationDelivery
    from secretary_preferences import delivery_after
    source=db.session.get(QQNotificationDelivery,data.get('qq_delivery_id')) if type(data.get('qq_delivery_id')) is int else None
    # An external invitee without a site user must not inherit the organizer's
    # private preferences merely because the legacy mail row uses their ID.
    if not source or not source.user_id or source.user_id!=row.user_id:return now
    pref=db.session.get(SecretaryPreference,source.user_id,populate_existing=True)
    return delivery_after(pref,now,'meeting_reminder')


def send_due(limit=5) -> int:
    from runtime_controls import notifications_paused
    now = datetime.utcnow()
    from secretary_preferences import reconsider_deferred,deferred_condition
    sent = 0
    import time
    deadline=time.monotonic()+20
    enabled = os.environ.get("MEETING_EMAIL_NOTIFICATION_ENABLED", "false").lower() == "true"
    due = and_(MeetingNotification.channel == 'email', MeetingNotification.status.in_(['pending', 'retry']),
               MeetingNotification.scheduled_at <= now)
    if not enabled:
        due = and_(due, or_(MeetingNotification.event == 'booking_failed', MeetingNotification.event.like('qq_fallback_%')))
    # Usually there is nothing to send. Avoid three UPDATEs, commits and long
    # full-row SELECTs on every idle cycle. Recovery still runs when eligible.
    actionable = or_(due,
        and_(MeetingNotification.channel == 'email', MeetingNotification.status == 'sending',
             MeetingNotification.claimed_at < now-timedelta(minutes=2)),
        and_(MeetingNotification.channel == 'email', MeetingNotification.status == 'delivery_unknown',
             MeetingNotification.error_code == 'MAIL_DELIVERY_UNKNOWN',
             MeetingNotification.mail_provider == 'resend',
             MeetingNotification.first_attempt_at > now-timedelta(hours=23),
             MeetingNotification.attempts < 3))
    if not enabled:
        actionable = or_(actionable, and_(MeetingNotification.channel == 'email', or_(MeetingNotification.event == 'mail_delivery_alert', MeetingNotification.event.like('qq_fallback_%')),
                                         MeetingNotification.status.in_(['pending', 'retry'])))
    deferred=and_(MeetingNotification.channel=='email',deferred_condition(MeetingNotification))
    if not enabled:deferred=and_(deferred,MeetingNotification.event.like('qq_fallback_%'))
    if not db.session.query(MeetingNotification.id).filter(or_(actionable,deferred)).first():
        return 0
    if notifications_paused(): return 0
    with Lease('notification') as lease:
        if not lease.acquired:
            return 0
        reconsider_deferred(MeetingNotification,now)
        # A crash after SMTP submission is ambiguous: do not automatically resend.
        MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.status == 'sending',
            MeetingNotification.claimed_at < now-timedelta(minutes=2)).update(
            {'status':'delivery_unknown','error_code':'MAIL_DELIVERY_UNKNOWN'})
        # Retry only Resend's frozen HTTP requests inside the documented idempotency window.
        MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.status=='delivery_unknown',
            MeetingNotification.error_code=='MAIL_DELIVERY_UNKNOWN',MeetingNotification.mail_provider=='resend',
            MeetingNotification.first_attempt_at>now-timedelta(hours=23),MeetingNotification.attempts<3).update(
            {'status':'retry','scheduled_at':now})
        db.session.commit()
        query = MeetingNotification.query.filter(MeetingNotification.channel == 'email')
        if not enabled:
            # Normal meeting mail and operational mail_alert notifications are both
            # disabled. Keep only explicit creation-failure alerts, which are the
            # separate safety notification requested by the product. Retire any
            # legacy mail_alert rows so they cannot keep sending after the switch.
            MeetingNotification.query.filter(MeetingNotification.channel == 'email', MeetingNotification.event == "mail_delivery_alert",
                MeetingNotification.status.in_(["pending", "retry"])).update({"status": "superseded", "error_code": "MEETING_MAIL_DISABLED"}, synchronize_session=False)
            db.session.commit()
            query = query.filter(or_(MeetingNotification.event == "booking_failed", MeetingNotification.event.like('qq_fallback_%')))
        rows = (query.filter(MeetingNotification.status.in_(["pending", "retry"]),
                MeetingNotification.scheduled_at <= now).order_by(case((MeetingNotification.event.in_(["booking_failed", "mail_delivery_alert"]), 0), else_=1), case((MeetingNotification.attempts == 0, 0), else_=1), MeetingNotification.id.desc()).limit(limit).all())
        smtp_conn = None
        smtp_cfg_key = None
        try:
            for row in rows:
                from worker_health import progress
                progress('mail')
                if time.monotonic()>deadline: break
                row=MeetingNotification.query.filter_by(id=row.id, channel='email').populate_existing().with_for_update().first()
                if row.status not in {'pending','retry'}:
                    db.session.rollback();continue
                if row.event.startswith('qq_fallback_'):
                    from flask import current_app
                    if not current_app.config.get('QQ_ASSISTANT_ENABLED'):
                        db.session.rollback(); continue
                    try:
                        saved = json.loads(row.snapshot_json or '{}')
                    except (ValueError,TypeError):
                        saved = None
                    if (not isinstance(saved,dict) or
                            saved.get('original_event') not in {'booking_confirmed','booking_changed','booking_cancelled','meeting_reminder'} or
                            not all(isinstance(saved.get(key),str) and saved[key] for key in ('title','start','end','fallback_email'))):
                        row.status='failed';row.error_code='INVALID_QQ_FALLBACK_SNAPSHOT';db.session.commit();continue
                    try:
                        saved_start = datetime.fromisoformat(saved['start'])
                        saved_end = datetime.fromisoformat(saved['end'])
                        if saved_end <= saved_start: raise ValueError('Invalid notification window')
                    except (ValueError,TypeError,OverflowError):
                        row.status='failed';row.error_code='INVALID_QQ_FALLBACK_SNAPSHOT';db.session.commit();continue
                    original = saved.get('original_event')
                    if (row.revision != row.booking.revision or
                        (original == 'meeting_reminder' and (row.booking.status != 'confirmed' or row.booking.start_time <= now)) or
                        (original in {'booking_changed','booking_confirmed'} and (row.booking.status != 'confirmed' or row.booking.end_time <= now)) or
                        (original == 'booking_cancelled' and row.booking.status != 'cancelled')):
                        row.status='superseded';db.session.commit();continue
                if row.event.startswith('qq_fallback_') and saved.get('original_event')=='meeting_reminder':
                    postponed=_fallback_window(row,datetime.utcnow())
                    if postponed>datetime.utcnow():
                        row.scheduled_at=postponed;row.error_code='PREFERENCE_DEFERRED';row.claimed_at=datetime.utcnow();db.session.commit();continue
                # Retire legacy per-Cc rows and old reminders before any SMTP call.
                if row.event not in {'booking_failed','mail_delivery_alert'} and not row.event.startswith('qq_fallback_') and row.user_id != row.booking.user_id:
                    row.status='superseded';db.session.commit();continue
                if row.event in {'meeting_reminder','series_reminder'} and (row.revision!=row.booking.revision or row.booking.status!='confirmed' or row.booking.start_time<=now):
                    row.status='superseded';db.session.commit();continue
                from meeting_mail_http import provider, payload, send, MailHTTPError
                transport=provider()
                if transport!='smtp':
                    import uuid
                    if row.mail_provider and row.mail_provider!=transport:
                        row.status='delivery_unknown';row.error_code='MAIL_TRANSPORT_CHANGED';db.session.commit();continue
                    if row.first_attempt_at and row.first_attempt_at<datetime.utcnow()-timedelta(hours=23):
                        row.status='delivery_unknown';row.error_code='HTTP_IDEMPOTENCY_EXPIRED';db.session.commit();continue
                    try:
                        if not row.http_payload_json:
                            row.http_payload_json=json.dumps(payload(_message(row.booking,db.session.get(User,row.user_id),row.event,row.snapshot_json)),ensure_ascii=False)
                            row.delivery_key=str(uuid.uuid4());row.mail_provider=transport
                    except MailHTTPError as exc:
                        row.error_code=exc.code;db.session.commit();continue
                # Atomic claim prevents simultaneous web processes sending the same row.
                changed = MeetingNotification.query.filter_by(id=row.id, status=row.status).update(
                    {"status": "sending", "claimed_at": now, "attempts": row.attempts+1}, synchronize_session=False)
                db.session.commit()
                if changed != 1: continue
                db.session.refresh(row)
                user = db.session.get(User, row.user_id)
                if notifications_paused():
                    row.status='retry';row.scheduled_at=datetime.utcnow()+timedelta(seconds=30)
                    row.attempts=max(0,row.attempts-1);db.session.commit();break
                postponed=_fallback_window(row,datetime.utcnow())
                if postponed>datetime.utcnow():
                    row.status='retry';row.scheduled_at=postponed;row.error_code='PREFERENCE_DEFERRED'
                    row.claimed_at=datetime.utcnow();row.attempts=max(0,row.attempts-1);db.session.commit();continue
                if transport!='smtp':
                    if not row.first_attempt_at: row.first_attempt_at=datetime.utcnow();db.session.commit()
                    try:
                        row.provider_message_id=send(json.loads(row.http_payload_json),row.delivery_key,transport)
                        row.status,row.sent_at,row.error_code='sent',datetime.utcnow(),None;sent+=1
                    except MailHTTPError as exc:
                        row.status='delivery_unknown' if exc.unknown else ('retry' if exc.retry and row.attempts<3 else 'failed')
                        row.error_code=exc.code;row.scheduled_at=datetime.utcnow()+timedelta(seconds=5*row.attempts)
                    db.session.commit();continue
                submitted = False;phase='connect'
                try:
                    cfg=smtp_config()
                    message=_message(row.booking,user,row.event,row.snapshot_json)
                    message.replace_header('Message-ID',f'<meeting-{row.id}@email-fetcher.local>')
                    if not cfg['username'] or not cfg['password'] or not message['To']:
                        raise ValueError('incomplete SMTP configuration')
                    key = (cfg['host'], cfg['port'], cfg['username'], cfg['password'])
                    if smtp_conn is not None and smtp_cfg_key != key:
                        try: smtp_conn.close()
                        except Exception: pass
                        smtp_conn = None
                    if smtp_conn is None:
                        smtp_conn=smtplib.SMTP_SSL(cfg['host'],cfg['port'],timeout=10,context=ssl.create_default_context())
                        phase='login';smtp_conn.login(cfg['username'],cfg['password'])
                        smtp_cfg_key = key
                    phase='send';submitted=True
                    refused=smtp_conn.send_message(message)
                    row.status,row.sent_at,row.error_code='sent',datetime.utcnow(),('SMTP_PARTIAL_RECIPIENTS' if refused else None)
                    sent+=1
                except Exception as exc:
                    rejected=isinstance(exc,(smtplib.SMTPRecipientsRefused,smtplib.SMTPSenderRefused,smtplib.SMTPDataError))
                    row.status='delivery_unknown' if submitted and not rejected else ('retry' if row.attempts<3 else 'failed')
                    row.error_code='SMTP_DELIVERY_UNKNOWN' if row.status=='delivery_unknown' else smtp_error_code(exc,phase)
                    row.scheduled_at=datetime.utcnow()+timedelta(seconds=min(60,15*row.attempts))
                    if smtp_conn is not None and not isinstance(exc, smtplib.SMTPRecipientsRefused):
                        try: smtp_conn.close()
                        except Exception: pass
                        smtp_conn = None; smtp_cfg_key = None
                db.session.commit()
        finally:
            # Receipt of SMTP DATA success is authoritative; QUIT/close errors cannot undo it.
            if smtp_conn is not None:
                try: smtp_conn.close()
                except Exception: pass
        return sent


def enqueue_confirmation(booking):
    return enqueue(booking, "booking_confirmed")


def schedule_reminders(booking):
    if not booking.provider_meeting_code: return 0
    now=datetime.utcnow()
    event='series_reminder' if booking.series_id else 'meeting_reminder'
    advance=timedelta(days=2) if booking.series_id else timedelta(minutes=booking.reminder_minutes)
    scheduled=booking.start_time-advance
    # Created less than two days ahead: send an immediate reminder with the meeting number.
    return enqueue(booking,event,scheduled_at=max(now,scheduled))


def enqueue_reminders(now=None):
    if os.environ.get('MEETING_EMAIL_NOTIFICATION_ENABLED', 'false').lower() != 'true':
        return 0
    now = now or datetime.utcnow()
    rows = MeetingBooking.query.filter(MeetingBooking.status == "confirmed", MeetingBooking.start_time > now).all()
    count = 0
    for booking in rows:
        if booking.provider_meeting_code:
            event='series_reminder' if booking.series_id else 'meeting_reminder'
            scheduled=booking.start_time-(timedelta(days=2) if booking.series_id else timedelta(minutes=booking.reminder_minutes))
            if scheduled<=now: count+=enqueue(booking,event,scheduled_at=now)
    return count


# Mail delivery runs independently of remote meeting creation/cancellation.
import threading
_mail_wakeup = threading.Event()
_mail_started = False
_mail_start_lock = threading.Lock()


def wake_mailer():
    _mail_wakeup.set()


def next_mail_delay(maximum=30, now=None):
    """Wait until a scheduled reminder/retry, with a bounded recovery fallback."""
    now = now or datetime.utcnow()
    query = db.session.query(func.min(MeetingNotification.scheduled_at)).filter(
        MeetingNotification.channel == 'email', MeetingNotification.status.in_(['pending', 'retry']))
    if os.environ.get('MEETING_EMAIL_NOTIFICATION_ENABLED', 'false').lower() != 'true':
        query = query.filter(or_(MeetingNotification.event == 'booking_failed', MeetingNotification.event.like('qq_fallback_%')))
    scheduled = query.scalar()
    return maximum if scheduled is None else max(1, min(maximum, (scheduled-now).total_seconds()))


def mail_idle_seconds():
    raw = os.environ.get('MEETING_MAIL_IDLE_SECONDS')
    if raw is None:
        url = os.environ.get('DATABASE_URL', '')
        is_pg = url.startswith(('postgres://', 'postgresql'))
        if not is_pg:
            try:
                from flask import has_app_context
                if has_app_context() and db.engine.dialect.name == 'postgresql':
                    is_pg = True
            except Exception:
                pass
        return 5 if is_pg else 900
    try:
        # Enqueue paths call wake_mailer(), and scheduled messages use their
        # exact due time. The fallback only repairs missed wakeups.
        return max(1, min(900, float(raw)))
    except (ValueError, OverflowError):
        return 900


def start_mailer(app):
    global _mail_started
    with _mail_start_lock:
        if _mail_started: return
        _mail_started = True
    def loop():
        import time
        maximum = mail_idle_seconds()
        next_maintenance = 0
        while True:
            from worker_health import progress
            progress('mail')
            # Do not clear after waiting: an enqueue during this cycle must
            # interrupt the upcoming wait, including an immediate failure alert.
            _mail_wakeup.clear()
            delay = idle_recovery_delay(maximum)
            try:
                with app.app_context():
                    now = time.monotonic()
                    if now >= next_maintenance:
                        enqueue_reminders()
                        from meeting_operations import monitor_mail
                        monitor_mail()
                        next_maintenance = now + maximum
                    send_due()
                    delay = next_mail_delay(idle_recovery_delay(maximum))
                    db.session.remove()
            except Exception:
                app.logger.warning("meeting_notification_cycle_failed")
            progress('mail', delay)
            _mail_wakeup.wait(delay)
    threading.Thread(target=loop, name="meeting-notifications", daemon=True).start()
