"""Team-scoped meeting notices. Old bookings keep their original delivery path."""
from datetime import datetime, timedelta
from flask import abort, jsonify, request
from flask_login import current_user, login_required
from meeting_scope import (active_team, can_manage_team, team_users, team_credentials,
                           can_book_with, credential_for, team_permission)


def members(team):
    return team_users(team).filter_by(is_active_flag=True)


def default_notice_email(user):
    """Return the safe platform default only for numeric QQ-style accounts."""
    username = (getattr(user, "username", "") or "").strip()
    return username + "@qq.com" if username.isascii() and username.isdigit() else ""


def effective_notice_email(user, address):
    if address is not None:
        return (address.email or "").strip() if address.email_enabled else ""
    from personal_email_service import resolve_notification_email
    state = resolve_notification_email(user)
    return state["email"] if state["email_enabled"] else ""


def preferences(team, ids):
    from models import NoticeAddress, QQUserBinding, SecretaryPreference
    addresses = {p.user_id: p for p in NoticeAddress.query.filter_by(team_id=team.id)
                 .filter(NoticeAddress.user_id.in_(ids))}
    from qq_notifications import enabled
    # Match the dispatcher's latest active binding without exposing contact IDs.
    bindings = {}
    for b in QQUserBinding.query.filter(QQUserBinding.user_id.in_(ids),
            QQUserBinding.status.in_(["active","pending"])).order_by(QQUserBinding.id.desc()):
        if b.status == "active":
            if bindings.get(b.user_id) in (None, "pending"):
                bindings[b.user_id] = "bound" if b.qq_openid else "incomplete"
        else:
            bindings.setdefault(b.user_id, "pending")
    disabled = {p.user_id for p in SecretaryPreference.query.filter(
        SecretaryPreference.user_id.in_(ids), SecretaryPreference.qq_enabled.is_(False))}
    service = enabled()
    def state(uid):
        binding = bindings.get(uid, "unbound")
        if binding != "bound":
            return binding
        if uid in disabled:
            return "muted"
        return "bound" if service else "offline"
    return addresses, {uid: state(uid) for uid in ids}


QQ_LABELS = {"bound":"QQ 私聊已绑定", "unbound":"QQ 私聊未绑定", "pending":"QQ 绑定待审核",
             "muted":"QQ 通知已关闭", "offline":"QQ 服务未开启", "incomplete":"QQ 绑定需更新"}


def settings(data, team):
    ids = data.get("recipient_user_ids", [])
    opt = data.get("notice")
    if not team or not isinstance(opt, dict) or opt.get("team") != team.id:
        raise ValueError("当前团队已切换，请刷新页面")
    channels, minutes = opt.get("channels"), opt.get("minutes")
    if (not isinstance(ids, list) or len(ids)>50 or any(type(i)!=int for i in ids)
            or not isinstance(channels, list) or len(channels)>2
            or any(c not in ("email","qq") for c in channels)
            or type(minutes)!=int or not 0<=minutes<=10080):
        raise ValueError("最多选择 50 人，提醒范围为 0–10080 分钟")
    if ids and not channels:
        raise ValueError("请选择邮件或 QQ 通知")
    from models import User
    if ids and members(team).filter(User.id.in_(ids)).count()!=len(set(ids)):
        raise ValueError("成员已变更，请刷新名单")
    result = dict(ids=sorted(set(ids)), channels=sorted(set(channels)), minutes=minutes, team=team.id)
    description = opt.get("description", "")
    if not isinstance(description, str) or len(description)>500 or "\x00" in description:
        raise ValueError("会议说明请控制在 500 字以内")
    if description.strip():
        result["description"] = description.strip()
    return result


def plan_for(data):
    team = active_team(current_user)
    cred = credential_for(current_user)
    if not team or not cred or cred.scope_type!="team" or cred.scope_id!=team.id or not can_book_with(current_user,cred):
        raise ValueError("请重新选择有预约权限的团队账号")
    if not isinstance(data["notice"],dict) or data["notice"].get("credential") != cred.id:
        raise ValueError("会议账号已切换，请刷新页面")
    return settings(data,team)


def register(app, limiter):
    from models import (db, NoticePlan, NoticeAddress, NoticeDefaults, NoticeJob, MeetingBooking as B,
                        MeetingRecipient, User, Team, MeetingCredential as C, MeetingCredentialGrant)
    from fetch_failure_alerts import validate_alert_email

    def context():
        team=active_team(current_user)
        if not team: abort(403)
        if request.method=="POST":
            if not isinstance(request.get_json(),dict) or request.json.get("team")!=team.id: abort(409)
            Team.query.filter_by(id=team.id,status="active").with_for_update().one_or_none() or abort(409)
        return team,can_manage_team(current_user,team)

    def workspace():
        if hasattr(request, "_notice_workspace"):
            return request._notice_workspace
        t=active_team(current_user)
        if not t: return {}
        manager=can_manage_team(current_user,t)
        cred=credential_for(current_user)
        result=dict(team=t,manager=manager,cred=cred)
        if request.endpoint=="module_management" and manager:
            creds=team_credentials(t,include_disabled=True)
            cred=next((c for c in creds if c.id==request.args.get("account",type=int)),cred or next(iter(creds),None))
            users=members(t).filter_by(role="user").order_by(User.username).all()
            from models import AuditLog, TeamMembership
            from permissions_catalog import batch_user_permission_maps, parse_invite_permissions_json
            addresses, qq = preferences(t, [u.id for u in users])
            primary = [u for u in users if u.effective_team == t]
            maps = batch_user_permission_maps(primary, primary_only=True)
            bookable = {uid for uid, perms in maps.items() if perms.get("meeting.book.use")}
            for row in TeamMembership.query.filter_by(team_id=t.id):
                if row.user_id not in maps and "meeting.book.use" in parse_invite_permissions_json(row.permissions_json)["permissions"]:
                    bookable.add(row.user_id)
            actions = {"enable_and_grant":"开通预约并授权账号", "grant":"授权账号", "revoke":"撤销账号",
                       "enable_booking":"开通预约", "disable_booking":"撤销预约"}
            logs = AuditLog.query.filter(AuditLog.module=="meeting",
                AuditLog.target_object.like(f"meeting-team/{t.id}/account/%"),
                AuditLog.action.in_(["meeting_account_"+key for key in actions]))
            if not current_user.is_system_admin:
                logs = logs.filter(AuditLog.visible_to_admin.is_(True))
            result["history"] = [(log.requested_at, actions[log.action.removeprefix("meeting_account_")], log.message)
                for log in logs.order_by(AuditLog.id.desc()).limit(20)]
            result.update(cred=cred, email_ready={u.id for u in users if effective_notice_email(u,addresses.get(u.id))},
                qq_labels={uid:QQ_LABELS[state] for uid,state in qq.items()}, accounts=creds,team=t,members=users,selected_cred_id=cred.id if cred else None,
                personal_meeting=cred.masked_summary() if cred else None,can_grant=bool(cred),
                granted={g.user_id for g in MeetingCredentialGrant.query.filter_by(credential_id=cred.id)} if cred else set(),
                bookable=bookable)
        request._notice_workspace = result
        return result

    app.jinja_env.globals["notice_workspace"]=workspace

    def booking(t,manager,bid,write=False):
        q=B.query.join(C,B.credential_id==C.id).filter(B.id==bid,C.scope_type=="team",C.scope_id==t.id)
        b=(q.with_for_update() if write else q).first_or_404()
        if not manager and (b.user_id!=current_user.id or not can_book_with(current_user,db.session.get(C,b.credential_id))):
            abort(403)
        return b

    @app.get("/api/meeting/notice")
    @login_required
    def directory():
        t,manager=context()
        me=current_user.id
        mode=request.args.get("mode","book")
        if mode not in ("book","admin","self"): abort(400)
        if mode=="self":
            if not members(t).filter_by(id=me).first(): abort(403)
            users=[current_user]
        elif mode=="admin":
            if not manager: abort(403)
            users=members(t).order_by(User.username).all()
        else:
            if not manager and not can_book_with(current_user,credential_for(current_user)): abort(403)
            users=members(t).order_by(User.username).all()
        valid={u.id for u in users}
        addresses,qq=preferences(t,valid)
        rows=[]
        for u in users:
            a=addresses.get(u.id)
            effective = effective_notice_email(u, a)
            row=dict(id=u.id,name=u.display_name or u.username,email=bool(effective),qq=qq[u.id]=="bound")
            if mode in ("self","admin"):
                row.update(qq_state=qq[u.id],qq_label=QQ_LABELS[qq[u.id]])
                row.update(address=a.email if a else effective,enabled=not a or a.email_enabled)
                if u.id==me: row["reuse"]=u.bound_email or u.alert_email or default_notice_email(u)
            rows.append(row)
        history=[]
        if mode=="book":
            q=B.query.join(C,B.credential_id==C.id).filter(C.scope_type=="team",C.scope_id==t.id,
                B.status.in_(["confirmed","cancelled"]))
            if not manager:
                q=q.filter(B.user_id==me, B.hidden_at.is_(None), B.credential_id==credential_for(current_user).id)
            bs=q.filter(B.hidden_at.is_(None)).order_by(B.id.desc()).limit(100).all()
            reuse=request.args.get("reuse",type=int)
            if reuse and all(b.id!=reuse for b in bs):
                extra=q.filter(B.id==reuse).first()
                if extra: bs.append(extra)
            keys=[b.id for b in bs]
            plans={p.booking_id:p.settings for p in NoticePlan.query.filter_by(team_id=t.id).filter(NoticePlan.booking_id.in_(keys))}
            legacy={}
            for r in MeetingRecipient.query.filter(MeetingRecipient.booking_id.in_(keys)):
                legacy.setdefault(r.booking_id,[]).append(r.user_id)
            for b in bs:
                s=plans.get(b.id,dict(ids=legacy.get(b.id,[]),channels=["email"],minutes=30))
                ids=sorted(valid.intersection(s["ids"]))
                if ids: history.append(dict(channels=s["channels"],minutes=s["minutes"],id=b.id,ids=ids,title=b.title,date=(b.start_time+timedelta(hours=8)).strftime("%m/%d %H:%M")))
        rule=db.session.get(NoticeDefaults,t.id)
        defaults=dict(minutes=rule.minutes,channels=rule.channels) if rule else dict(minutes=30,channels=["qq","email"])
        return jsonify(team=t.id,name=t.name,people=rows,history=history,defaults=defaults)

    @app.post("/api/meeting/notice/overlap")
    @login_required
    @limiter.limit("30 per minute")
    def overlap():
        # Advisory only. Never expose other accounts, names, titles or times.
        from datetime import timezone
        t = active_team(current_user)
        if not t or not isinstance(request.json, dict) or "notice" not in request.json:
            abort(400)
        try:
            opts = plan_for(request.json)
            def instant(key):
                stamp = datetime.fromisoformat(request.json[key].replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    raise ValueError
                return stamp.astimezone(timezone.utc).replace(tzinfo=None)
            start, end = instant("start_time"), instant("end_time")
            if not timedelta(0) < end - start <= timedelta(days=1):
                raise ValueError
        except (ValueError, AttributeError, KeyError, TypeError, OverflowError):
            abort(400)
        cred = credential_for(current_user)
        manager = can_manage_team(current_user,t)
        visible = manager or team_permission(current_user,t,"team.overview.view")
        q = db.session.query(B.user_id,B.credential_id,B.title,B.start_time,NoticePlan.settings).join(
            C,B.credential_id==C.id).outerjoin(NoticePlan,db.and_(NoticePlan.booking_id==B.id,
            NoticePlan.team_id==t.id)).filter(C.scope_type=="team",C.scope_id==t.id,
            B.start_time<end,B.end_time>start,B.status.notin_(["failed","cancelled"]))
        if not visible:
            q=q.filter(B.credential_id==cred.id)
        rows=q.all()
        selected=set(opts["ids"])
        return jsonify(overlap=bool(rows),account=any(r.credential_id==cred.id for r in rows),
            duplicate=any(r.user_id==current_user.id and r.title==request.json.get("title") and r.start_time==start for r in rows),
            people=any(selected.intersection([r.user_id]+(r.settings or {}).get("ids",[]))
                       for r in rows if manager or r.user_id==current_user.id))

    @app.post("/api/meeting/notice/defaults")
    @login_required
    @limiter.limit("10 per minute")
    def defaults():
        t,manager=context()
        if not manager: abort(403)
        try: rule=settings(request.json,t)
        except ValueError as e: return jsonify(error=str(e)),400
        if not rule["channels"]: abort(400)
        db.session.merge(NoticeDefaults(team_id=t.id,minutes=rule["minutes"],channels=rule["channels"]))
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/meeting/notice/address")
    @login_required
    @limiter.limit("30 per minute")
    def address():
        t,manager=context()
        data=request.get_json()
        uid=data.get("user")
        if type(uid)!=int or (uid!=current_user.id and not manager) or not members(t).filter_by(id=uid).first(): abort(403)
        a=db.session.get(NoticeAddress,(t.id,uid))
        if data.get("test"):
            if not effective_notice_email(db.session.get(User,uid),a): return jsonify(error="请先保存并启用通知邮箱"),400
            now=datetime.utcnow()
            if NoticeJob.query.filter_by(team_id=t.id,event="test").filter(NoticeJob.created>now-timedelta(minutes=10)).count()>=10 or NoticeJob.query.filter_by(team_id=t.id,event="test",user_id=uid).filter(NoticeJob.created>now-timedelta(minutes=1)).first():
                return jsonify(error="测试过于频繁，请稍后再试"),429
            db.session.add(NoticeJob(team_id=t.id,user_id=uid,channel="email",event="test",sequence=0,
                due=now,key=f"test-{t.id}-{uid}-{int(now.timestamp())}"))
        else:
            if uid == current_user.id:
                from personal_email_service import save_personal_notification_email
                target_user = db.session.get(User, uid)
                try:
                    save_personal_notification_email(
                        target_user,
                        str(data.get("address", "")),
                        email_enabled=(data.get("enabled") is True),
                        commit=False,
                    )
                except ValueError:
                    return jsonify(error="邮箱格式不正确，请核对后再保存"), 400
            else:
                try:
                    email=validate_alert_email(str(data.get("address","")))
                    if ".." in email or email.startswith(".") or ".@" in email: raise ValueError()
                except ValueError: return jsonify(error="邮箱格式不正确，请核对后再保存"),400
                if not a:
                    a=NoticeAddress(team_id=t.id,user_id=uid)
                    db.session.add(a)
                a.email=email
                a.email_enabled=bool(email and data.get("enabled") is True)
        db.session.commit()
        return jsonify(ok=True)

    @app.route("/api/meeting/notice/plan/<int:bid>",methods=["GET","POST"])
    @login_required
    @limiter.limit("60 per minute")
    def plan(bid):
        t,manager=context()
        write=request.method=="POST"
        b=booking(t,manager,bid,write)
        p=db.session.get(NoticePlan,bid)
        if p and p.team_id!=t.id: abort(403)
        editable=b.status in ("pending","confirmed") and b.end_time>datetime.utcnow()
        if write:
            if not editable: abort(409)
            data=request.get_json()
            if data.get("previous")!=(p.settings if p else None): abort(409)
            if p and NoticeJob.query.filter_by(booking_id=bid,state="sending").first():
                return jsonify(error="通知正在投递，请稍后再保存"),409
            try: value=settings(data,t)
            except ValueError as e: return jsonify(error=str(e)),400
            if p and p.settings.get("description"):
                value["description"] = p.settings["description"]
            else:
                value.pop("description", None)
            if p and value!=p.settings and NoticeJob.query.filter_by(booking_id=bid).filter(
                    NoticeJob.created>datetime.utcnow()-timedelta(minutes=10)).count()>=500:
                return jsonify(error="本场会议通知调整过于频繁，请稍后再试"),429
            if p: p.settings=value
            else:
                if b.contact_links or b.recipients: return jsonify(error="旧版会议已有通知对象，请复用到新预约以避免重复投递"),409
                db.session.add(NoticePlan(booking_id=bid,team_id=t.id,settings=value))
            db.session.commit()
        return jsonify(settings=value if write else (p.settings if p else None),editable=editable)

    @app.get("/api/meeting/notice/jobs")
    @login_required
    def jobs():
        t,manager=context()
        bid=request.args.get("booking",type=int)
        q=NoticeJob.query.filter_by(team_id=t.id)
        if bid:
            booking(t,manager,bid)
            q=q.filter_by(booking_id=bid)
        elif not manager: q=q.filter_by(user_id=current_user.id,event="test")
        if request.args.get("issues")=="1":
            q=q.filter(NoticeJob.state.in_(["failed","unknown"]))
        cursor=request.args.get("before",type=int)
        if cursor:
            q=q.filter(NoticeJob.id<cursor)
        rows=q.order_by(NoticeJob.id.desc()).limit(251).all()
        before=rows[249].id if len(rows)>250 else None
        rows=rows[:250]
        names={u.id:u.display_name or u.username for u in members(t).filter(User.id.in_([r.user_id for r in rows]))}
        return jsonify(team=t.id,before=before,rows=[dict(id=j.id,booking=j.booking_id,user=names.get(j.user_id,"已离队"),event=j.event,
            channel=j.channel,state=j.state,reason=j.reason,when=(j.due+timedelta(hours=8)).strftime("%m/%d %H:%M")) for j in rows])

    @app.post("/api/meeting/notice/retry/<int:jid>")
    @login_required
    @limiter.limit("10 per minute")
    def retry(jid):
        t,manager=context()
        j=NoticeJob.query.filter_by(id=jid,team_id=t.id).with_for_update().first_or_404()
        if not j.booking_id: abort(409)
        booking(t,manager,j.booking_id)
        now=datetime.utcnow()
        if j.state != "failed" or request.json.get("state")!=j.state: abort(409)
        if j.due>now-timedelta(seconds=30): return jsonify(error="请间隔 30 秒再试"),429
        from notice_dispatch import current
        if not current(j,now): return jsonify(error="会议或收件人已变化，请刷新后查看最新通知"),409
        # Keep the original idempotency key for confirmed failures.
        j.state,j.attempts,j.reason,j.due="pending",0,"",now
        db.session.commit()
        return jsonify(ok=True)
