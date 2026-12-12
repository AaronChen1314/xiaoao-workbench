"""Bounded raw-log aggregates merged with count-only persistent history."""
from datetime import date, datetime, timedelta
import re
from flask import abort, request
from sqlalchemy import func, or_, text
from models import AuditLog, AuditHistoryStat, AuditHistoryCoverage, AuditDailyStat, db

KEYS = ("attempts", "success", "not_found", "failure", "busy", "cooldown", "anomaly", "test_success", "test_failure")


def category(action, status):
    if action == "fetch_code":
        return ("attempts", "success" if status == "success" else "not_found" if status == "not_found" else "failure")
    if action == "fetch_blocked" and status in ("busy", "cooldown"):
        return (status,)
    if action == "login_anomaly":
        return ("anomaly",)
    if action == "test_email":
        return ("test_success" if status == "success" else "test_failure",)
    return ()


def month(value):
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", value or ""):
        abort(400, description="月份格式应为 YYYY-MM。")
    try:
        return date.fromisoformat(value + "-01")
    except ValueError:
        abort(400)


def next_month(value):
    return date(value.year + (value.month == 12), value.month % 12 + 1, 1)


def monthly_analytics(actor, owner_id, user_id, email_id):
    now = datetime.utcnow()
    today = (now + timedelta(hours=8)).date()
    current_month = today.replace(day=1)
    raw = AuditLog.query
    archived = AuditHistoryStat.query
    # Unknown event ownership is deliberately unavailable to ordinary admins.
    if owner_id:
        raw = raw.filter(AuditLog.history_scoped.is_(True), AuditLog.history_owner_id == owner_id,
            or_(AuditLog.history_email_id.is_(None), AuditLog.history_email_owner_id == owner_id))
        archived = archived.filter(AuditHistoryStat.scoped.is_(True), AuditHistoryStat.owner_id == owner_id,
            or_(AuditHistoryStat.email_id == 0, AuditHistoryStat.email_owner_id == owner_id))
    if not actor.is_system_admin:
        raw = raw.filter(AuditLog.visible_to_admin.is_(True), ~AuditLog.action.in_(["permission_grant", "permission_revoke"]))
        archived = archived.filter(AuditHistoryStat.visible.is_(True), ~AuditHistoryStat.action.in_(["permission_grant", "permission_revoke"]))
    if user_id:
        raw = raw.filter(func.coalesce(AuditLog.history_user_id, AuditLog.user_id) == user_id)
        archived = archived.filter(AuditHistoryStat.user_id == user_id)
    if email_id:
        raw = raw.filter(func.coalesce(AuditLog.history_email_id, AuditLog.email_config_id) == email_id)
        archived = archived.filter(AuditHistoryStat.email_id == email_id)
    legacy_allowed = actor.is_system_admin and not any((owner_id, user_id, email_id))
    legacy = AuditDailyStat.query.filter(AuditDailyStat.count > AuditDailyStat.history_count)
    earliest = [raw.with_entities(func.min(AuditLog.requested_at)).scalar(),
                archived.with_entities(func.min(AuditHistoryStat.stat_date)).scalar()]
    if legacy_allowed:
        earliest.append(legacy.with_entities(func.min(AuditDailyStat.stat_date)).scalar())
    earliest = [(v + timedelta(hours=8)).date() if isinstance(v, datetime) else v for v in earliest if v]
    recoverable = min(earliest) if earliest else None
    observed = {key: None for key in KEYS}
    first_events = list(raw.with_entities(AuditLog.action, AuditLog.status, func.min(AuditLog.requested_at))
        .group_by(AuditLog.action, AuditLog.status).all())
    first_events.extend(archived.with_entities(AuditHistoryStat.action, AuditHistoryStat.status, func.min(AuditHistoryStat.stat_date))
        .group_by(AuditHistoryStat.action, AuditHistoryStat.status).all())
    if legacy_allowed:
        first_events.extend(legacy.with_entities(AuditDailyStat.action, AuditDailyStat.status, func.min(AuditDailyStat.stat_date))
            .group_by(AuditDailyStat.action, AuditDailyStat.status).all())
    for action, status, timestamp in first_events:
        if isinstance(timestamp, datetime):
            timestamp = (timestamp + timedelta(hours=8)).date()
        period = timestamp.strftime("%Y-%m")
        for key in category(action, status):
            if observed[key] is None or period < observed[key]:
                observed[key] = period
    mode = request.args.get("mode")
    if mode == "all":
        # Show earlier months this year even if details were already lost;
        # NULL values make the gap explicit instead of silently starting later.
        start = min((recoverable or today).replace(day=1), date(today.year, 1, 1))
        last = current_month
    elif mode == "year":
        year = request.args.get("year", type=int)
        if year is None or not 1 <= year <= today.year:
            abort(400, description="请选择有效年份。")
        start, last = date(year, 1, 1), min(date(year, 12, 1), current_month)
    else:
        start, last = month(request.args.get("start_month")), month(request.args.get("end_month"))
        if start > last or last > current_month:
            abort(400, description="月份范围无效或包含未来月份。")
    if start.year < 1970:
        abort(400, description="统计月份不能早于 1970 年。")
    stop = next_month(last)
    start_utc = datetime.combine(start, datetime.min.time()) - timedelta(hours=8)
    stop_utc = min(datetime.combine(stop, datetime.min.time()) - timedelta(hours=8), now)
    raw = raw.filter(AuditLog.requested_at >= start_utc, AuditLog.requested_at < stop_utc)
    archived = archived.filter(AuditHistoryStat.stat_date >= start, AuditHistoryStat.stat_date < stop)
    raw_day = (func.date(AuditLog.requested_at + text("INTERVAL '8 hours'"))
               if db.engine.dialect.name == "postgresql" else func.date(AuditLog.requested_at, "+8 hours"))
    raw_month = (func.to_char(AuditLog.requested_at + text("INTERVAL '8 hours'"), "YYYY-MM")
                 if db.engine.dialect.name == "postgresql" else func.strftime("%Y-%m", raw_day))
    stat_month = (func.to_char(AuditHistoryStat.stat_date, "YYYY-MM")
                  if db.engine.dialect.name == "postgresql" else func.strftime("%Y-%m", AuditHistoryStat.stat_date))
    rows = list(raw.with_entities(raw_month, AuditLog.action, AuditLog.status, func.count(AuditLog.id))
                .group_by(raw_month, AuditLog.action, AuditLog.status).all())
    archive_rows = archived.with_entities(stat_month, AuditHistoryStat.action, AuditHistoryStat.status, func.sum(AuditHistoryStat.count))\
        .group_by(stat_month, AuditHistoryStat.action, AuditHistoryStat.status).all()
    rows.extend(archive_rows)
    legacy_rows = []
    legacy_unassigned = {key: 0 for key in KEYS}
    if legacy_allowed:
        legacy_month = (func.to_char(AuditDailyStat.stat_date, "YYYY-MM") if db.engine.dialect.name == "postgresql"
                        else func.strftime("%Y-%m", AuditDailyStat.stat_date))
        following_month = (func.to_char(AuditDailyStat.stat_date + text("INTERVAL '1 day'"), "YYYY-MM")
                            if db.engine.dialect.name == "postgresql"
                            else func.strftime("%Y-%m", func.date(AuditDailyStat.stat_date, "+1 day")))
        # UTC days except the last day of a month map unambiguously to the same
        # Beijing month. A last-day total cannot be split at 16:00 without raw logs.
        legacy_rows = legacy.filter(AuditDailyStat.stat_date >= start, AuditDailyStat.stat_date < stop,
            legacy_month == following_month).with_entities(
            legacy_month, AuditDailyStat.action, AuditDailyStat.status, func.sum(AuditDailyStat.count - AuditDailyStat.history_count))\
            .group_by(legacy_month, AuditDailyStat.action, AuditDailyStat.status).all()
        rows.extend(legacy_rows)
        ambiguous = legacy.filter(AuditDailyStat.stat_date >= start - timedelta(days=1), AuditDailyStat.stat_date < stop,
            legacy_month != following_month).with_entities(AuditDailyStat.action, AuditDailyStat.status,
                func.sum(AuditDailyStat.count - AuditDailyStat.history_count)).group_by(AuditDailyStat.action, AuditDailyStat.status).all()
        for action, status, count in ambiguous:
            for key in category(action, status):
                legacy_unassigned[key] += int(count)
    coverage = db.session.get(AuditHistoryCoverage, 1)
    coverage_date = (coverage.started_at + timedelta(hours=8)).date() if coverage else today
    buckets = {}
    cursor = start
    while cursor <= last:
        complete = cursor > coverage_date  # The deployment month is only partial.
        buckets[cursor.strftime("%Y-%m")] = {**{key: 0 for key in KEYS},
            "active_users": None, "complete": complete, "has_records": False,
            "current": cursor == current_month}
        cursor = next_month(cursor)
    for period, action, status, count in rows:
        if period not in buckets:
            continue
        item = buckets[period]
        item["has_records"] = True
        for key in category(action, status):
            item[key] += int(count)
    totals = {key: sum(item[key] for item in buckets.values()) for key in KEYS}
    if any(not item["complete"] for item in buckets.values()):
        totals = {key: value if value else None for key, value in totals.items()}
    # Exact identities are intentionally not inferred from legacy username rollups.
    totals["active_users"] = None
    for item in buckets.values():
        for key in KEYS:
            if not item["complete"] and item[key] == 0:
                item[key] = None
    return {"granularity": "month", "from": str(start), "to": str(min(today, stop - timedelta(days=1))),
        "updated_at": (now + timedelta(hours=8)).isoformat() + "+08:00",
        "series": [{"date": period, **item} for period, item in buckets.items()], "totals": totals,
        "mailboxes": [], "has_data": any(item["has_records"] for item in buckets.values()),
        "earliest_recoverable": str(recoverable) if recoverable else None,
        "coverage_started_at": coverage_date.isoformat(), "metric_first_observed": observed,
        "legacy_unassigned_totals": legacy_unassigned,
        "incomplete": any(not item["complete"] for item in buckets.values()),
        "notice": ("历史数据不完整；数量为可恢复记录的合计。" if any(not item["complete"] for item in buckets.values()) else "数量按已保存记录统计。") + "归属按事件发生时的管理员保存，转移或删除不改变历史。"
            "无法证明归属的旧记录只供系统管理员全站查看。旧归档 UTC 月末日无法拆分到北京时间月份，未计入趋势，单列待归属次数（包含范围边界附近记录）。"
            "长期去重人数暂无可靠数据；指标最早观察时间不等于开始记录时间。"
            "全部运营时间展示本年 1 月起及更早可恢复月份；更早已删除的数据及实际上线日期无法据此确认。"}
