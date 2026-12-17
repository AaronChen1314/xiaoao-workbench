"""Preview and apply member permission templates with existing grants."""
import hashlib
import json

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload


TEMPLATES = {
    "meeting": "仅会议",
    "mail_meeting": "邮件与会议",
    "research": "关闭邮件与会议",
}


def register(app, api):
    db, User, MeetingAccess = (api[key] for key in ("db", "User", "MeetingAccess"))

    @app.post("/admin/members/batch/meeting-access")
    @login_required
    @api["limiter"].limit("30 per minute")
    def member_batch_meeting_access():
        if not app.config.get("MODULE_MANAGEMENT_ENABLED", True):
            abort(404)
        from module_management import change_meeting_access
        return change_meeting_access(api, bulk=True, require_preview=True)

    @app.route("/admin/members/permission-templates", methods=["GET", "POST"])
    @app.route("/admin/members/batch", methods=["GET", "POST"], endpoint="member_batch_hub")
    @login_required
    @api["limiter"].limit("30 per minute")
    def member_permission_templates():
        if not current_user.is_admin:
            abort(403)
        if not app.config.get("MODULE_MANAGEMENT_ENABLED", True):
            abort(404)
        from permissions_catalog import user_has_permission, update_booking_permission
        serializer = URLSafeTimedSerializer(app.secret_key, salt="member-permission-template-v1")
        actor = hashlib.sha256(current_user.get_id().encode()).hexdigest()
        users = {member.id: member for member in api["manageable_users_for"](current_user) if member.role == "user"}
        emails = {mail.id: mail for mail in current_user.get_accessible_emails()}
        kind = "mail_meeting"
        selected_users, selected_emails = [], []
        plan, token = [], None
        active_tab = request.args.get("tab") or "templates"
        if active_tab not in {"templates", "mail", "meetings", "accounts"}:
            active_tab = "templates"
        if request.method == "GET":
            raw_ids = request.args.getlist("user_ids")
            user_id = request.args.get("user_id", type=int)
            if raw_ids:
                if user_id is not None or len(raw_ids) > 200 or any(
                    not item.isascii() or not item.isdecimal() or len(item) > 19 for item in raw_ids
                ):
                    abort(400, description="请选择最多 200 名有效成员。")
                selected_users = sorted({int(item) for item in raw_ids})
                if any(member_id not in users for member_id in selected_users):
                    abort(403, description="名单含不可管理的成员，请返回重新选择。")
            if user_id is not None:
                if user_id not in users:
                    abort(403, description="该成员超出管理范围。")
                selected_users = [user_id]
        else:
            step = request.form.get("step")
            active_tab = "templates"
            if step not in {"preview", "apply"}:
                abort(400)
            if step == "apply":
                try:
                    stored_actor, kind, selected_users, selected_emails, expected = serializer.loads(
                        request.form.get("token", ""), max_age=300)
                    if stored_actor != actor:
                        raise BadSignature("session changed")
                except (BadSignature, ValueError, TypeError):
                    abort(409, description="预览已失效，请重新选择模板。")
            else:
                kind = request.form.get("template")
                selected_users, invalid_users = api["parse_id_list"](request.form.getlist("user_ids"))
                selected_emails, invalid_emails = api["parse_id_list"](request.form.getlist("email_ids"))
                if invalid_users or invalid_emails:
                    abort(400, description="成员或邮箱编号无效。")
            if kind not in TEMPLATES or not 1 <= len(selected_users) <= 200 or len(selected_emails) > 100:
                abort(400, description="请选择模板和最多 200 名成员、100 个邮箱。")
            if kind == "mail_meeting" and not selected_emails:
                abort(400, description="请至少选择一个要保留或授予的邮箱。")
            if kind != "mail_meeting":
                selected_emails = []
            query = (User.query.filter(User.id.in_(set(selected_users) & users.keys())).order_by(User.id)
                     .options(selectinload(User.allowed_emails)).populate_existing())
            if step == "apply":
                query = query.with_for_update()
            targets = {member.id: member for member in query.all() if api["can_manage_user"](member)}
            required_mail = set(selected_emails)
            grantable_mail = required_mail & emails.keys()
            unavailable_mail = required_mail - emails.keys()
            booking_enabled = kind != "research"
            for user_id in sorted(selected_users):
                member = targets.get(user_id)
                if not member:
                    plan.append({"id": user_id, "name": f"成员 #{user_id}", "add": [], "remove": [],
                        "blocked": ["成员不存在或超出管理范围"], "booking": None})
                    continue
                current_mail = {mail.id for mail in member.allowed_emails}
                add = sorted(grantable_mail - current_mail)
                remove = sorted((current_mail - required_mail) & emails.keys())
                blocked = [f"邮箱 #{value} 超出授权范围" for value in sorted(unavailable_mail)]
                blocked.extend(f"邮箱 #{value} 的现有授权须由系统管理员调整"
                    for value in sorted(current_mail - required_mail - emails.keys()))
                already_bookable = user_has_permission(member, "meeting.book.use")
                booking = None
                if already_bookable != booking_enabled:
                    booking = booking_enabled
                plan.append({"id": user_id, "name": member.display_name or member.username,
                    "add": add, "remove": remove, "blocked": blocked, "booking": booking})
            changes = [row for row in plan if row["add"] or row["remove"] or row["booking"] is not None]
            version = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            if step == "apply":
                if version != expected or not changes:
                    abort(409, description="成员范围或权限已变化，请重新预览。")
                for row in changes:
                    member = targets[row["id"]]
                    for email_id in row["add"]:
                        member.allowed_emails.append(emails[email_id])
                        api["add_permission_audit"](member, emails[email_id], "permission_grant", "success", "权限模板授予邮箱")
                    for email_id in row["remove"]:
                        member.allowed_emails.remove(emails[email_id])
                        api["add_permission_audit"](member, emails[email_id], "permission_revoke", "success", "权限模板移除邮箱")
                    if row["booking"] is not None:
                        update_booking_permission(member, row["booking"], current_user.id, source="template")
                api["LogManager"].add_log(current_user._get_current_object(), action="permission_template",
                    status="success", visible_to_admin=False, commit=False,
                    message=json.dumps({"template": kind, "changes": changes}, ensure_ascii=False))
                try:
                    db.session.commit()
                except IntegrityError:
                    db.session.rollback()
                    abort(409, description="权限正在更新，请重新预览。")
                flash(f"已为 {len(changes)} 名成员保存模板权限。", "success")
                member_context = {key: request.args[key] for key in (
                    "members_back", "members_q", "members_team", "members_status",
                    "members_role", "members_page", "members_anchor"
                ) if key in request.args}
                return redirect(url_for("member_permission_templates", batch_saved=1, **member_context))
            if changes:
                token = serializer.dumps([actor, kind, selected_users, selected_emails, version])
        booking_access = {
            row.user_id: row.enabled
            for row in MeetingAccess.query.filter(MeetingAccess.user_id.in_(users)).all()
        } if users else {}
        return render_template("member_permission_templates.html", templates=TEMPLATES, users=users.values(),
            emails=emails, kind=kind, selected_users=selected_users, selected_emails=selected_emails,
            plan=plan, token=token, booking_access=booking_access, active_tab=active_tab)
