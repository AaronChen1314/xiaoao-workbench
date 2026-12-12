import csv
import io
import re

FIELDS = ("username", "display_name", "note", "emails")


def read_user_rows(upload):
    if not upload or not upload.filename:
        raise ValueError("请选择 CSV 或 XLSX 文件。")
    raw = upload.stream.read(5 * 1024 * 1024 + 1)
    if len(raw) > 5 * 1024 * 1024:
        raise ValueError("文件不能超过 5 MB。")
    workbook = None
    if upload.filename.lower().endswith(".csv"):
        try:
            rows = iter(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
        except UnicodeDecodeError:
            raise ValueError("CSV 请使用 UTF-8 编码。") from None
    elif upload.filename.lower().endswith(".xlsx"):
        from openpyxl import load_workbook
        try:
            workbook = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
            rows = iter(workbook.active.iter_rows(values_only=True))
        except Exception:
            raise ValueError("无法读取 XLSX 文件，请检查文件格式。") from None
    else:
        raise ValueError("仅支持 CSV 和 XLSX 文件。旧版 XLS 请另存为 XLSX。")
    try:
        headers = [str(value or "").strip() for value in next(rows, ())]
        aliases = {"账号": "username", "用户名": "username", "姓名": "display_name", "名称": "display_name", "备注": "note", "支持访问邮箱": "emails", "邮箱": "emails"}
        headers = [aliases.get(header, header) for header in headers]
        if "username" not in headers or len(headers) != len(set(headers)):
            raise ValueError("需要 username 列，且列名不能重复。")
        output = []
        for number, values in enumerate(rows, 2):
            if any(value is not None and str(value).strip() for value in values):
                output.append((number, dict(zip(headers, values))))
            if len(output) > 1000:
                raise ValueError("每次最多导入 1000 行。")
        if not output:
            raise ValueError("文件没有用户数据。")
        return output
    finally:
        if workbook:
            workbook.close()


def plan_user_rows(rows, accessible):
    from models import User, db

    usernames = {str(row.get("username") or "").strip() for _, row in rows}
    existing = {value for (value,) in db.session.query(User.username).filter(User.username.in_(usernames))}
    plan = []
    seen = set()
    for number, row in rows:
        values = {key: str(row.get(key) or "").strip() for key in FIELDS}
        username = values["username"]
        addresses = {value.lower() for value in re.split(r"[,，;；、\s]+", values["emails"]) if value}
        reason = None
        status = "failed"
        if not username or len(username) > 80 or not username.isprintable():
            reason = "账号必填且不超过 80 个字符"
        elif len(values["display_name"]) > 120 or len(values["note"]) > 255:
            reason = "名称或备注超过长度限制"
        elif any(not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) for value in addresses):
            reason = "邮箱格式错误"
        elif not addresses.issubset(accessible):
            reason = "邮箱不存在或超出授权范围"
        if not reason:
            if username in seen or username in existing:
                status, reason = "skipped", "重复账号，已跳过"
            else:
                status, reason = "ready", "可新增"
                seen.add(username)
        plan.append({"row": number, "values": values, "status": status, "reason": reason,
            "email_ids": [accessible[value].id for value in sorted(addresses)] if status == "ready" else []})
    return plan


def add_planned_user(row, parent, accessible, team=None):
    from models import User, db

    values = row["values"]
    user = User(username=values["username"], role="user", parent_admin=parent,
                display_name=values["display_name"] or None, note=values["note"] or None)
    if team is not None:
        user.team = team
    user.allowed_emails = [accessible[email_id] for email_id in row["email_ids"]]
    db.session.add(user)


def import_user_rows(rows, actor, parent):
    from flask import current_app

    team = None
    if current_app.config.get("TEAM_HANDOFF_ENABLED"):
        from models import Team
        team = Team.for_owner(parent)
    emails = {email.email_address.lower(): email for email in actor.get_accessible_emails()}
    by_id = {email.id: email for email in emails.values()}
    result = {"created": 0, "skipped": 0, "failed": 0, "errors": []}
    for row in plan_user_rows(rows, emails):
        status = row["status"]
        if status == "ready":
            add_planned_user(row, parent, by_id, team)
            result["created"] += 1
        else:
            result[status] += 1
            result["errors"].append({"row": row["row"], "username": row["values"]["username"], "reason": row["reason"]})
    return result
