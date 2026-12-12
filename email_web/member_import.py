"""Scoped roster preview, confirmation and retry."""
import csv
import hashlib
import io
import json

from flask import abort, render_template, request
from flask_login import current_user, login_required
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy.exc import IntegrityError
from werkzeug.datastructures import FileStorage


def register(app, api):
    db, User = api["db"], api["User"]

    @app.route("/admin/members/import", methods=["GET", "POST"])
    @login_required
    @api["limiter"].limit("20 per minute")
    def member_import():
        if not current_user.is_admin:
            abort(403)
        if not app.config.get("MODULE_MANAGEMENT_ENABLED", True):
            abort(404)
        from user_import import FIELDS, add_planned_user, plan_user_rows, read_user_rows

        from meeting_scope import canonical_team_owners
        owners = User.query.filter(User.role.in_(["admin", "system_admin"]), User.is_active_flag.is_(True))
        if not current_user.is_system_admin:
            managed = api.get("managed_admin_ids")
            owners = owners.filter(User.id.in_(managed(current_user) if managed else {current_user.id}))
        owner_list = owners.order_by(User.username).all()
        if current_user.is_system_admin:
            owner_list = canonical_team_owners(owner_list)
        owners = {user.id: user for user in owner_list}
        if request.method == "POST":
            owner_id = request.form.get("parent_admin_id", type=int)
        elif "team" in request.args:
            requested_owner = request.args.get("team", type=int)
            owner_id = requested_owner if requested_owner in owners else None
        else:
            owner_id = next(iter(owners), None)
        actor = hashlib.sha256(current_user.get_id().encode()).hexdigest()
        signer = URLSafeTimedSerializer(app.secret_key, salt="member-import-preview-v1")
        pasted = request.form.get("roster", "")
        token = payload = error = retry = None
        plan = []
        applied = False
        if request.method == "POST":
            if owner_id not in owners:
                abort(403, description="该团队超出管理范围。")
            parent = owners[owner_id]
            step = request.form.get("step")
            try:
                if step == "apply":
                    payload = request.form.get("rows", "")
                    if len(payload.encode()) > 240_000:
                        raise ValueError("名单过长，请分批导入。")
                    try:
                        signed = signer.loads(request.form.get("token", ""), max_age=300)
                        if signed[:2] != [actor, owner_id] or signed[2] != hashlib.sha256(payload.encode()).hexdigest():
                            raise BadSignature("roster or actor changed")
                    except BadSignature:
                        abort(409, description="名单预检已失效，请重新预检。")
                    rows = json.loads(payload)
                elif step == "preview":
                    upload = request.files.get("user_file")
                    if pasted.strip() and upload and upload.filename:
                        raise ValueError("请选择粘贴名单或上传文件其中一种方式。")
                    if pasted.strip():
                        if len(pasted.encode()) > 240_000:
                            raise ValueError("名单过长，请分批导入。")
                        upload = FileStorage(stream=io.BytesIO(pasted.encode()), filename="roster.csv")
                    rows = read_user_rows(upload)
                else:
                    abort(400)
                if len(rows) > 200:
                    raise ValueError("每次最多预检 200 行。")
                emails = {email.email_address.lower(): email for email in current_user.get_accessible_emails()}
                plan = plan_user_rows(rows, emails)
                payload = json.dumps([(row["row"], row["values"]) for row in plan], ensure_ascii=False, separators=(",", ":"))
                if len(payload.encode()) > 240_000:
                    raise ValueError("名单过长，请分批导入。")
                version = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                identity = [actor, owner_id, hashlib.sha256(payload.encode()).hexdigest(), version]
                if step == "apply":
                    if signed != identity:
                        abort(409, description="名单或权限已变化，请重新预检。")
                    by_id = {email.id: email for email in emails.values()}
                    team_model = api.get("Team")
                    team = team_model.query.filter_by(primary_admin_id=parent.id, status="active").first() if team_model else None
                    for row in plan:
                        if row["status"] != "ready":
                            continue
                        try:
                            with db.session.begin_nested():
                                add_planned_user(row, parent, by_id, team)
                                db.session.flush()
                        except IntegrityError:
                            row.update(status="failed", reason="账号或授权已变化，请重新预检")
                        else:
                            row.update(status="created", reason="已新增")
                    audit = {"owner": owner_id, "rows": [
                        [row["row"], row["values"]["username"], row["email_ids"]]
                        for row in plan if row["status"] == "created"]}
                    api["LogManager"].add_log(current_user._get_current_object(), action="member_roster_import",
                        status="partial" if any(row["status"] == "failed" for row in plan) else "success",
                        message=json.dumps(audit, ensure_ascii=False), visible_to_admin=False, commit=False)
                    db.session.commit()
                    applied = True
                elif any(row["status"] == "ready" for row in plan):
                    token = signer.dumps(identity)
                if applied or not token:
                    failed = [row["values"] for row in plan if row["status"] == "failed"]
                    if failed:
                        output = io.StringIO()
                        writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
                        writer.writeheader()
                        writer.writerows(failed)
                        retry = output.getvalue()
            except (ValueError, csv.Error) as exc:
                db.session.rollback()
                error = str(exc)
        return render_template("member_import.html", owners=owners.values(), owner_id=owner_id, pasted=pasted,
            plan=plan, token=token, payload=payload, applied=applied, retry=retry, error=error), (400 if error else 200)
