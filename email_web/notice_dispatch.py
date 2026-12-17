"""Transactional fan-out for explicitly opted-in meetings, run by the mail worker."""
from datetime import datetime, timedelta
from email.message import EmailMessage
from types import SimpleNamespace
import hashlib
import smtplib
import ssl

LABELS = dict(invite="会议邀请", change="会议变更", cancel="会议取消",
              remove="已移出会议通知", reminder="会前提醒", test="通知邮箱测试")


def fingerprint(b):
    return [b.title,b.start_time.isoformat(),b.end_time.isoformat(),
            b.provider_join_url,b.provider_meeting_code,b.status]


def targets(settings):
    return {(i,c) for i in settings["ids"] for c in settings["channels"]}


def reconcile(now):
    from models import db, NoticePlan as P, NoticeJob as J, MeetingBooking as B
    # Only committed provider outcomes can start a new generation.
    rows=db.session.query(P,B).join(B,P.booking_id==B.id).filter(
        B.status.in_(["confirmed","cancelled"]),B.end_time>now).with_for_update(skip_locked=True)
    for plan,b in rows:
        old=plan.snapshot or {}
        snap=dict(fields=fingerprint(b),settings=plan.settings)
        if old==snap: continue
        before=targets(old["settings"]) if old else set()
        after=targets(plan.settings) if b.status=="confirmed" else set()
        changed=old.get("fields")!=snap["fields"]
        plan.sequence+=1
        plan.snapshot=snap
        for uid,ch in sorted(before|after):
            pair=(uid,ch)
            event=None
            if pair not in after: event="cancel" if b.status=="cancelled" else "remove"
            elif pair not in before: event="invite"
            elif changed: event="change"
            pending=J.query.filter_by(booking_id=b.id,user_id=uid,channel=ch,state="pending")
            if not event: pending=pending.filter_by(event="reminder")
            pending.update(dict(state="obsolete"),synchronize_session=False)
            items=[(event,now)] if event else []
            minutes=plan.settings["minutes"]
            due=b.start_time-timedelta(minutes=minutes)
            if pair in after and minutes and due>now:
                items.append(("reminder",due))
            for kind,at in items:
                key=f"team-{plan.team_id}-{b.id}-{uid}-{ch}-{plan.sequence}-{kind}"
                db.session.add(J(team_id=plan.team_id,booking_id=b.id,user_id=uid,channel=ch,
                    event=kind,sequence=plan.sequence,key=hashlib.sha256(key.encode()).hexdigest(),due=at))
    J.query.filter(J.state=="sending",J.due<now-timedelta(minutes=5)).update(
        dict(state="unknown",reason="发送中断，请确认是否收到"),synchronize_session=False)
    db.session.commit()


def current(j,now):
    from models import db, MeetingBooking as B, MeetingCredential as C, NoticePlan, NoticeJob as J
    if not j.booking_id: return j.event=="test" and j.created>now-timedelta(minutes=10)
    b=db.session.get(B,j.booking_id)
    p=db.session.get(NoticePlan,j.booking_id)
    c=db.session.get(C,b.credential_id) if b and b.credential_id else None
    if not (c and p and c.scope_type=="team" and c.scope_id==p.team_id==j.team_id and
            b.end_time>now and p.snapshot and p.snapshot["fields"]==fingerprint(b)
            and p.settings==p.snapshot["settings"]): return False
    if j.event=="reminder": return b.start_time>now and p.sequence==j.sequence
    if j.event=="cancel": return b.status=="cancelled" and p.sequence==j.sequence
    newer=J.query.filter_by(booking_id=j.booking_id,user_id=j.user_id,channel=j.channel).filter(
        J.sequence>j.sequence,J.event!="reminder").first()
    return not newer and b.status=="confirmed" and (((j.user_id,j.channel) in targets(p.settings)) != (j.event=="remove"))


def content(j,t,b):
    label=LABELS[j.event]
    if not b: return label,f"{t.name}\n会议通知邮箱已配置成功。"
    title=" ".join(b.title.splitlines())
    subject=f"【{label}】{title}"
    start,end=[(dt+timedelta(hours=8)).strftime("%Y-%m-%d %H:%M") for dt in (b.start_time,b.end_time)]
    text=f"{subject}\n团队：{t.name}\n时间：{start} – {end}（北京时间 UTC+8）\n预约人：{b.user.display_name or b.user.username}"
    if j.event not in ("remove","cancel"):
        from models import db, NoticePlan
        plan = db.session.get(NoticePlan, b.id)
        if plan and plan.team_id == t.id and plan.settings.get("description"):
            text += "\n会议说明：" + plan.settings["description"]
        text+=f"\n会议号：{b.provider_meeting_code or '暂无'}\n{b.provider_join_url or ''}"
    return subject,text


def calendar(j,b,body,sender,to):
    def esc(s):
        return s.replace("\\","\\\\").replace("\r","").replace("\n","\\n").replace(";","\\;").replace(",","\\,")
    def fold(line):
        buf=""
        for char in line:
            if len((buf+char).encode())>75:
                yield buf
                buf=" "
            buf+=char
        yield buf
    cancel=j.event in ("remove","cancel")
    method="CANCEL" if cancel else "REQUEST"
    lines=["BEGIN:VCALENDAR","VERSION:2.0","PRODID:-//Xiaoao//Meetings//CN","METHOD:"+method,
        "BEGIN:VEVENT",f"UID:booking-{b.id}@xiaoao.local",f"SEQUENCE:{j.sequence}",
        f"DTSTAMP:{datetime.utcnow():%Y%m%dT%H%M%SZ}",f"DTSTART:{b.start_time:%Y%m%dT%H%M%SZ}",
        f"DTEND:{b.end_time:%Y%m%dT%H%M%SZ}","SUMMARY:"+esc(b.title),"DESCRIPTION:"+esc(body),
        "ORGANIZER:mailto:"+sender,"ATTENDEE:mailto:"+to,"STATUS:"+("CANCELLED" if cancel else "CONFIRMED"),
        "END:VEVENT","END:VCALENDAR"]
    return method,"\r\n".join(part for line in lines for part in fold(line))+"\r\n"


def deliver(j,team,b,dest):
    subject,body=content(j,team,b)
    if j.channel=="qq":
        from qq_notifications import _openclaw_send,enabled
        if not enabled(): return "failed","QQ 服务未启用"
        row=SimpleNamespace(account_id=dest.account_id,target_openid=dest.qq_openid,
            idempotency_key=j.key,expires_at=b.start_time if j.event=="reminder" else b.end_time)
        r=_openclaw_send(row,body)
        if r.accepted: return "sent",""
        if r.unknown: return "unknown","QQ 回执不确定，请先核实"
        return ("pending" if r.retryable else "failed"),"QQ 发送失败，请检查绑定和服务"
    from meeting_notifications import smtp_config
    cfg=smtp_config()
    sender=cfg["username"]
    if not sender or not cfg["password"]: return "failed","请联系系统管理员配置发件服务"
    msg=EmailMessage()
    msg["From"],msg["To"],msg["Subject"]=sender,dest,subject
    msg["Message-ID"]=f"<{j.key}@xiaoao.local>"
    msg.set_content(body)
    if b and j.event!="reminder":
        method,ics=calendar(j,b,body,sender,dest)
        msg.add_attachment(ics.encode(),maintype="text",subtype="calendar",filename="meeting.ics",
                           params={"method":method,"charset":"utf-8"})
    sending=False
    try:
        with smtplib.SMTP_SSL(cfg["host"],cfg["port"],timeout=10,context=ssl.create_default_context()) as smtp:
            smtp.login(sender,cfg["password"])
            sending=True
            smtp.send_message(msg)
        return "sent",""
    except smtplib.SMTPRecipientsRefused: return "failed","收件地址被拒绝，请核对邮箱"
    except smtplib.SMTPResponseException as e:
        return ("pending" if 400<=e.smtp_code<500 else "failed"),"邮件服务拒绝投递，请联系管理员"
    except OSError:
        return ("unknown","邮件回执不确定，请先核实") if sending else ("pending","连接发件服务失败")


def admit_channel(j,dest,now):
    """Bound team fan-out across workers and respect the existing QQ pacing gate."""
    import os
    from models import db, NoticeJob
    if db.engine.dialect.name!="postgresql": return True
    from sqlalchemy import text
    db.session.execute(text("SELECT pg_advisory_xact_lock(928476, :lane)"),{"lane":int(j.channel=="qq")})
    interval=0.5
    if j.channel=="qq":
        from qq_notifications import _admit_account_send
        if not _admit_account_send(SimpleNamespace(account_id=dest.account_id,id=-1),now): return False
        try: interval=max(1,min(60,float(os.environ.get("QQ_NOTIFICATION_MIN_INTERVAL_SECONDS","1"))))
        except ValueError: interval=1
    return not NoticeJob.query.filter(NoticeJob.channel==j.channel,NoticeJob.id!=j.id,
        NoticeJob.state.in_(["sending","sent","unknown","failed"]),
        NoticeJob.attempts>0,NoticeJob.due>now-timedelta(seconds=interval)).first()


def route_pair(job, now):
    """Serialize existing email and QQ rows without recreating historical jobs."""
    from models import NoticeJob as J
    if not job.booking_id:
        return True
    other=J.query.filter_by(team_id=job.team_id,booking_id=job.booking_id,user_id=job.user_id,
        sequence=job.sequence,event=job.event,channel="email" if job.channel=="qq" else "qq").first()
    if not other:
        return True
    if other.state=="sent":
        job.state,job.reason="skipped","同一通知已送达"
        return False
    if other.state=="sending" or (job.channel=="email" and other.state=="pending"):
        job.due=now+timedelta(seconds=3)
        return False
    return True


def run_one(now):
    from models import (db, NoticeJob as J, Team, MeetingBooking, QQUserBinding,
                        SecretaryPreference, NoticeAddress)
    from meeting_notice import members
    from secretary_preferences import delivery_after
    from runtime_controls import notifications_paused
    if notifications_paused(): return False
    j=J.query.filter(J.state=="pending",J.due<=now).order_by(J.due,J.channel.desc(),J.id).with_for_update(skip_locked=True).first()
    if not j: return False
    t=Team.query.filter_by(id=j.team_id,status="active").first()
    b=db.session.get(MeetingBooking,j.booking_id) if j.booking_id else None
    pref=db.session.get(SecretaryPreference,j.user_id)
    if b and b.status in ("updating","update_pending","cancel_pending","cancelling","reconciling"):
        j.due=now+timedelta(seconds=20)
    elif not t or not members(t).filter_by(id=j.user_id).first() or not current(j,now):
        j.state="obsolete"
    elif j.event=="reminder" and pref and not pref.meeting_reminders_enabled:
        j.state,j.reason="skipped","成员已关闭提醒"
    elif j.event=="reminder" and delivery_after(pref,now,"meeting_reminder")>now:
        j.due=delivery_after(pref,now,"meeting_reminder")
    elif not route_pair(j,now):
        pass
    elif j.channel=="email" and j.event=="reminder" and pref and not pref.email_enabled:
        j.state,j.reason="skipped","成员已关闭邮件提醒"
    else:
        if j.channel=="qq":
            dest=QQUserBinding.query.filter_by(user_id=j.user_id,status="active").order_by(QQUserBinding.id.desc()).first()
            if (pref and not pref.qq_enabled) or (dest and not dest.qq_openid): dest=None
        else:
            a=db.session.get(NoticeAddress,(j.team_id,j.user_id))
            from models import User
            from meeting_notice import effective_notice_email
            dest=effective_notice_email(db.session.get(User,j.user_id),a)
        if not dest:
            j.state,j.reason="failed","请先配置并启用联系方式"
        elif not admit_channel(j,dest,now):
            db.session.rollback()
            return False
        else:
            j.state,j.due,j.attempts="sending",now,j.attempts+1
            db.session.commit()
            try: j.state,j.reason=deliver(j,t,b,dest)
            except Exception:
                db.session.rollback()
                j.state,j.reason="unknown","未取得回执，请先核实"
            if j.channel=="qq" and j.state=="sent":
                J.query.filter_by(team_id=j.team_id,booking_id=j.booking_id,user_id=j.user_id,
                    sequence=j.sequence,event=j.event,channel="email",state="pending").update(
                    dict(state="skipped",reason="QQ 已送达"),synchronize_session=False)
            if j.state=="pending":
                if j.attempts>=4: j.state="failed"
                else: j.due=now+timedelta(seconds=30*2**(j.attempts-1))
    db.session.commit()
    return True


def dispatch_due():
    from models import db
    try:
        reconcile(datetime.utcnow())
        for _ in range(5):
            if not run_one(datetime.utcnow()): break
        from models import NoticeJob
        return bool(NoticeJob.query.filter(NoticeJob.state=="pending",NoticeJob.due<=datetime.utcnow()).first())
    finally:
        db.session.remove()
