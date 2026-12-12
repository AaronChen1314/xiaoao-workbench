from __future__ import annotations

from datetime import date, datetime, timedelta


def generate_occurrences(start: datetime, *, frequency: str, count: int | None = None,
                         until: date | None = None, max_occurrences: int = 50):
    """Generate UTC-naive occurrence starts for the supported repeat rules."""
    frequency = (frequency or "").lower().strip()
    if frequency not in {"daily", "weekly", "biweekly", "weekdays"}:
        raise ValueError("frequency must be daily, weekly, biweekly, or weekdays")
    if count is None and until is None:
        raise ValueError("count or until is required")
    if count is not None and (count < 1 or count > max_occurrences):
        raise ValueError("count is out of range")
    if until is not None and until < (start + timedelta(hours=8)).date():
        raise ValueError("until must not precede start")
    result = []
    cursor = start
    while len(result) < max_occurrences and (count is None or len(result) < count):
        local_cursor = cursor + timedelta(hours=8)
        if until is not None and local_cursor.date() > until:
            break
        if frequency != "weekdays" or local_cursor.weekday() < 5:
            result.append(cursor)
        cursor += timedelta(days=1 if frequency in {"daily", "weekdays"} else (7 if frequency == "weekly" else 14))
    if not result:
        raise ValueError("no occurrences generated")
    if count is None and until is not None and len(result) == max_occurrences and (cursor + timedelta(hours=8)).date() <= until:
        raise ValueError("周期次数超出上限，请缩短结束日期")
    if count is not None and len(result) != count:
        raise ValueError("until does not contain the requested number of occurrences")
    return result
