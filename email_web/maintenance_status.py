"""Pure helpers for maintenance scheduling and administrator health status."""

from datetime import datetime, timedelta
from urllib.parse import quote


def next_scheduled_run(now_utc: datetime, hour: int = 3, minute: int = 15) -> datetime:
    candidate = now_utc.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now_utc:
        candidate += timedelta(days=1)
    return candidate


def next_weekly_run(now_utc: datetime, weekday: int = 6, hour: int = 3, minute: int = 45) -> datetime:
    days_ahead = (weekday - now_utc.weekday()) % 7
    candidate = (now_utc + timedelta(days=days_ahead)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    if candidate <= now_utc:
        candidate += timedelta(days=7)
    return candidate


def calculate_protection_health(latest_run, latest_success, now_utc: datetime) -> tuple[str, str]:
    if latest_run and latest_run.status == "running":
        if now_utc - latest_run.started_at <= timedelta(minutes=30):
            return "yellow", "自动维护任务正在运行"
        return "red", "自动维护任务运行超过30分钟"

    if latest_run and latest_run.status == "failed":
        return "red", "最近一次自动维护失败"

    if not latest_success or not latest_success.finished_at:
        return "red", "尚无成功的自动备份记录"

    age = now_utc - latest_success.finished_at
    if age > timedelta(hours=48):
        return "red", "每日自动备份已超过48小时"
    if latest_run and latest_run.status == "warning":
        return "yellow", "最近一次自动维护存在警告"
    if age > timedelta(hours=26):
        return "yellow", "每日自动备份已超过26小时"
    return "green", "每日自动备份运行正常"


def github_repository_url(repository: str | None) -> str | None:
    value = (repository or "").strip().rstrip("/")
    for prefix in ("https://github.com/", "http://github.com/", "git@github.com:"):
        if value.startswith(prefix):
            value = value[len(prefix):]
            break
    if value.endswith(".git"):
        value = value[:-4]
    parts = value.split("/")
    if len(parts) != 2 or not all(parts):
        return None
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.")
    if any(any(character not in allowed for character in part) for part in parts):
        return None
    return f"https://github.com/{parts[0]}/{parts[1]}"


def github_login_url(return_url: str) -> str:
    path = return_url.removeprefix("https://github.com")
    return "https://github.com/login?return_to=" + quote(path, safe="")
