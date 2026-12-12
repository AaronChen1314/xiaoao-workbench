"""SQL-based scoped report enrichment; never reconstruct missing identities."""
from datetime import date, datetime, timedelta
from sqlalchemy import func, or_
from models import AuditLog, AuditHistoryStat, AuditHistoryCoverage, EmailConfig, db
from fetch_guidance import GUIDES


def scoped_query(actor, owner_id, user_id, email_id, archived=False):
    model = AuditHistoryStat if archived else AuditLog
    query = model.query
    uid = model.user_id if archived else func.coalesce(model.history_user_id, model.user_id)
    mid = model.email_id if archived else func.coalesce(model.history_email_id, model.email_config_id)
    if owner_id:
        query = query.filter((model.scoped if archived else model.history_scoped).is_(True),
            (model.owner_id if archived else model.history_owner_id) == owner_id,
            or_(mid == 0 if archived else mid.is_(None),
                (model.email_owner_id if archived else model.history_email_owner_id) == owner_id))
    if not actor.is_system_admin:
        query = query.filter((model.visible if archived else model.visible_to_admin).is_(True),
            ~model.action.in_(["permission_grant", "permission_revoke"]))
    if user_id:
        query = query.filter(uid == user_id)
    if email_id:
        query = query.filter(mid == email_id)
    return query


def ratio(success, attempts):
    return round((success or 0) * 100 / attempts, 2) if attempts else None


def enrich_report(payload, actor, owner_id, user_id, email_id):
    payload["scope"] = {"owner_id": owner_id, "user_id": user_id, "email_id": email_id}
    first, last = date.fromisoformat(payload["from"]), date.fromisoformat(payload["to"])
    start = datetime.combine(first, datetime.min.time()) - timedelta(hours=8)
    end = min(datetime.combine(last + timedelta(days=1), datetime.min.time()) - timedelta(hours=8), datetime.utcnow())
    raw = scoped_query(actor, owner_id, user_id, email_id).filter(AuditLog.requested_at >= start, AuditLog.requested_at < end)
    monthly = payload.get("granularity") == "month"
    reasons = {}
    for status, reason, count in raw.filter(AuditLog.action == "fetch_code", AuditLog.status != "success").with_entities(
            AuditLog.status, AuditLog.reason_code, func.count(AuditLog.id)).group_by(AuditLog.status, AuditLog.reason_code).all():
        outcome = "not_found" if status == "not_found" else "failure"
        reason = reason if reason in GUIDES else "unknown"
        key = (outcome, reason)
        reasons[key] = reasons.get(key, 0) + count
    # Archives retain outcome counts, not diagnostic text. Do not invent reasons.
    for outcome in ("not_found", "failure"):
        known = sum(count for (kind, _), count in reasons.items() if kind == outcome)
        archived_count = max(0, (payload["totals"].get(outcome) or 0) - known)
        if archived_count:
            reasons[(outcome, "history_unavailable")] = archived_count
    payload["failure_reasons"] = [{"outcome": outcome, "reason_code": reason,
        "label": "历史原因未记录" if reason == "history_unavailable" else GUIDES[reason][0], "count": count}
        for (outcome, reason), count in sorted(reasons.items(), key=lambda pair: -pair[1])]
    mailbox_id = func.coalesce(AuditLog.history_email_id, AuditLog.email_config_id)
    mailbox_rows = list(raw.filter(AuditLog.action == "fetch_code").with_entities(
        mailbox_id, AuditLog.status, func.count(AuditLog.id)).group_by(mailbox_id, AuditLog.status).all())
    if monthly:
        archive = scoped_query(actor, owner_id, user_id, email_id, archived=True).filter(
            AuditHistoryStat.stat_date >= first, AuditHistoryStat.stat_date <= last, AuditHistoryStat.action == "fetch_code")
        mailbox_rows.extend(archive.with_entities(AuditHistoryStat.email_id, AuditHistoryStat.status, func.sum(AuditHistoryStat.count))
            .group_by(AuditHistoryStat.email_id, AuditHistoryStat.status).all())
    counts = {}
    for mid, status, count in mailbox_rows:
        if not mid:
            continue
        item = counts.setdefault(mid, {"attempts": 0, "success": 0, "not_found": 0, "failure": 0})
        item["attempts"] += count
        item["success" if status == "success" else "not_found" if status == "not_found" else "failure"] += count
    label_query = EmailConfig.query.filter(EmailConfig.id.in_(counts))
    if owner_id:
        label_query = label_query.filter(EmailConfig.owner_admin_id == owner_id)
    labels = {row.id: row for row in label_query.all()} if counts else {}
    users = {item["id"]: item["users"] for item in payload.get("mailboxes", [])}
    mailboxes = []
    for mid, item in counts.items():
        label = labels.get(mid)
        mailboxes.append({"id": mid, "name": label.display_name if label else f"历史邮箱 #{mid}",
            "address": label.email_address if label else "", **item, "success_rate": ratio(item["success"], item["attempts"]),
            "users": None if monthly else users.get(mid, 0)})
    payload["mailbox_unattributed_attempts"] = max(0, (payload["totals"].get("attempts") or 0) - sum(item["attempts"] for item in mailboxes))
    payload["mailbox_report_count"] = len(mailboxes)
    payload["mailboxes"] = sorted(mailboxes, key=lambda item: (-item["attempts"], item["id"]))[:100]
    payload["success_rate"] = ratio(payload["totals"].get("success"), payload["totals"].get("attempts"))
    payload["report_note"] = "成功率仅按已记录提取尝试计算；拦截不计入分母。环比仅比较完整的相邻月份；当前月份、历史缺失及上月为 0 时不计算。旧归档未保存失败原因，单独列为历史原因未记录。邮箱表按尝试次数展示前 100 个，CSV 包含完整时间趋势。"
    previous = None
    for item in payload["series"]:
        item["success_rate"] = ratio(item.get("success"), item.get("attempts"))
        item["attempts_mom"] = None
        item["mom_note"] = "仅月度支持环比"
        if monthly:
            item["mom_note"] = "无完整上月数据或当前月份尚未结束"
            if previous and item["complete"] and previous["complete"] and not item["current"] and not previous["current"]:
                item["mom_note"] = "上月基数为 0" if not previous["attempts"] else ""
                if previous["attempts"]:
                    item["attempts_mom"] = round((item["attempts"] - previous["attempts"]) * 100 / previous["attempts"], 2)
            previous = item
    return payload
