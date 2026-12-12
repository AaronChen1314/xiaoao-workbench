"""Single lightweight asyncio worker hosting meeting, secretary, notifications, and monitors."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import tempfile
import time
from typing import Any, Callable

from worker_health import ProgressWatchdog, _notify as systemd_notify, _save as save_health_file

logger = logging.getLogger(__name__)

LANES = ("meeting", "secretary", "notifications")
MONITOR_SERVICES = (
    "meeting-web-stage.service",
    "portal-web-stage.service",
    "meeting-unified-worker.service",
    "qq-gateway-stage.service",
    "meeting-provider-proxy.service",
)
MIB = 1024 * 1024
JOB_QUEUES = {
    "meetings": ("meeting_bookings", "updated_at", "status IN ('pending','update_pending','cancel_pending','reconciling')"),
    "formula": ("formula_recognitions", "updated_at", "status = 'pending'"),
    "qq": ("qq_notification_deliveries", "scheduled_at", "status IN ('pending','retry')"),
    "secretary": ("secretary_deliveries", "scheduled_at", "status IN ('pending','retry','email_pending','email_retry')"),
}


def _env_float(name: str, default: float, low: float, high: float) -> float:
    try:
        return max(low, min(high, float(os.environ.get(name, str(default)))))
    except (TypeError, ValueError, OverflowError):
        return default


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".unified-worker-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        os.chmod(temp_name, 0o640)
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            try:
                os.unlink(temp_name)
            except OSError:
                pass


def _parse_int(raw: str | None) -> int | None:
    try:
        return max(0, int((raw or "").strip()))
    except (TypeError, ValueError):
        return None


def _read_cgroup_service_stats(
    units: tuple[str, ...] = MONITOR_SERVICES,
    *,
    cgroup_root: Path = Path("/sys/fs/cgroup/system.slice"),
) -> dict[str, dict[str, Any]]:
    """Read cgroup v2 memory stats directly without forking systemctl."""
    stats: dict[str, dict[str, Any]] = {}
    if not cgroup_root.is_dir():
        return stats
    for unit in units:
        unit_dir = cgroup_root / unit
        if not unit_dir.is_dir():
            continue
        row: dict[str, Any] = {"state": "active"}
        for field, filename in (("memory_current", "memory.current"), ("memory_peak", "memory.peak")):
            try:
                row[field] = _parse_int((unit_dir / filename).read_text(encoding="utf-8"))
            except OSError:
                row[field] = None
        try:
            events = dict(
                line.split()[:2]
                for line in (unit_dir / "memory.events").read_text(encoding="utf-8").splitlines()
                if line.strip()
            )
            row["memory_events"] = {key: _parse_int(events.get(key)) for key in ("high", "oom_kill")}
        except OSError:
            pass
        if unit == "qq-gateway-stage.service":
            try:
                pids = [p.strip() for p in (unit_dir / "cgroup.procs").read_text(encoding="utf-8").splitlines() if p.strip()]
                if pids:
                    wchan = (Path("/proc") / pids[0] / "wchan").read_text(encoding="utf-8").strip()
                    row["memory_high_wait"] = wchan == "mem_cgroup_handle_over_high"
            except OSError:
                pass
        stats[unit] = row
    return stats


def _read_proc_host_stats() -> dict[str, Any]:
    """Read /proc/meminfo, /proc/stat, /proc/net/dev, and /proc/vmstat without forks."""
    meminfo: dict[str, int] = {}
    mem_path = Path("/proc/meminfo")
    if mem_path.is_file():
        for line in mem_path.read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            name, value = line.split(":", 1)
            if name in {"MemTotal", "MemAvailable", "SwapTotal", "SwapFree"}:
                parts = value.split()
                if parts:
                    meminfo[name] = int(parts[0]) * 1024

    cpu_total = cpu_idle = 0
    stat_path = Path("/proc/stat")
    if stat_path.is_file():
        first_line = stat_path.read_text(encoding="utf-8").splitlines()[0].split()[1:]
        cpu_vals = [int(x) for x in first_line]
        cpu_total = sum(cpu_vals)
        cpu_idle = cpu_vals[3] + (cpu_vals[4] if len(cpu_vals) > 4 else 0)

    net_rx = net_tx = 0
    net_path = Path("/proc/net/dev")
    if net_path.is_file():
        for line in net_path.read_text(encoding="utf-8").splitlines()[2:]:
            if ":" not in line:
                continue
            iface, rest = line.split(":", 1)
            if iface.strip() == "lo":
                continue
            fields = rest.split()
            if len(fields) >= 9:
                net_rx += int(fields[0])
                net_tx += int(fields[8])

    paging: dict[str, int] = {}
    vmstat_path = Path("/proc/vmstat")
    if vmstat_path.is_file():
        for line in vmstat_path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in {"pswpin", "pswpout"}:
                paging[parts[0]] = int(parts[1])

    disk = shutil.disk_usage("/")
    return {
        "memory_total": meminfo.get("MemTotal", 0),
        "memory_available": meminfo.get("MemAvailable", 0),
        "swap_used": meminfo.get("SwapTotal", 0) - meminfo.get("SwapFree", 0),
        "disk_total": disk.total,
        "disk_free": disk.free,
        "cpu_ticks_total": cpu_total,
        "cpu_ticks_idle": cpu_idle,
        "network_received": net_rx,
        "network_sent": net_tx,
        **paging,
    }


def _query_job_queues_with_conn(conn) -> dict[str, Any]:
    if conn is None:
        return {"state": "unavailable"}
    now_expr = "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')"
    parts = [
        f"SELECT '{name}', count(*), coalesce(floor(extract(epoch FROM ({now_expr}-min({ts_col}))))::bigint, 0) "
        f"FROM {table} WHERE {predicate} AND {ts_col} <= {now_expr}"
        for name, (table, ts_col, predicate) in JOB_QUEUES.items()
    ]
    sql = " UNION ALL ".join(parts)
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = '1500ms'")
            cur.execute(sql)
            rows = cur.fetchall()
        queues = {name: {"queued": int(queued), "oldest_seconds": int(age)} for name, queued, age in rows if name in JOB_QUEUES}
        return {"state": "current", **queues} if set(queues) == set(JOB_QUEUES) else {"state": "unavailable"}
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        return {"state": "unavailable"}


def collect_runtime_snapshot(previous: dict[str, Any] | None = None, *, pg_conn=None, now: float | None = None) -> dict[str, Any]:
    """Collect host, cgroup service, and queue metrics with zero systemctl/psql forks."""
    now = time.time() if now is None else now
    prev = previous if isinstance(previous, dict) else {}
    host = _read_proc_host_stats()
    services = _read_cgroup_service_stats()

    old_host = prev.get("host", {})
    delta = host["cpu_ticks_total"] - old_host.get("cpu_ticks_total", host["cpu_ticks_total"])
    idle = host["cpu_ticks_idle"] - old_host.get("cpu_ticks_idle", host["cpu_ticks_idle"])
    host["cpu_percent"] = round(max(0.0, min(100.0, 100.0 * (delta - idle) / delta)), 1) if delta > 0 else None

    elapsed = now - float(prev.get("updated_at") or now)
    for field in ("network_received", "network_sent", "pswpin", "pswpout"):
        start_val = old_host.get(field)
        end_val = host.get(field)
        if elapsed > 0 and isinstance(start_val, int) and isinstance(end_val, int) and end_val >= start_val:
            host[f"{field}_per_second"] = round((end_val - start_val) / elapsed, 2)
        else:
            host[f"{field}_per_second"] = None

    gateway_mem = services.get("qq-gateway-stage.service", {}).get("memory_current") or 0
    mem_total = host.get("memory_total") or 0
    mem_avail = host.get("memory_available") or 0
    pressured = (mem_total > 0 and mem_avail < max(192 * MIB, mem_total * 0.1)) or gateway_mem > 832 * MIB
    prev_streak = prev.get("pressure_streak") if isinstance(prev.get("pressure_streak"), int) else 0
    streak = min(1000, prev_streak) + 1 if pressured else 0

    warnings: list[str] = []
    if streak >= 2:
        warnings.append("MEMORY_PRESSURE_SUSTAINED")
    if host.get("disk_total") and host.get("disk_free", 0) < 1024 * MIB:
        warnings.append("DISK_LOW")

    job_queues = _query_job_queues_with_conn(pg_conn)
    for queue_name, budget in {"meetings": 120, "formula": 180, "qq": 300, "secretary": 300}.items():
        if job_queues.get(queue_name, {}).get("oldest_seconds", 0) > budget:
            warnings.append("TASK_QUEUE_STALE_" + queue_name.upper())

    return {
        "updated_at": now,
        "host": host,
        "services": services,
        "pressure_streak": streak,
        "throttled": streak >= 2,
        "warnings": warnings,
        "limits": {"model": 1 if streak >= 2 else 2, "stt": 1, "weather": 1, "notification": 1},
        "job_queues": job_queues,
    }


def sanitize_qq_health(data: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Sanitize gateway health RPC output without retaining credentials or raw errors."""
    now = time.time() if now is None else now
    channel = data.get("channels", {}).get("qqbot", {}) if isinstance(data, dict) else {}
    if not isinstance(channel, dict):
        channel = {}
    result: dict[str, Any] = {
        "updated_at": now,
        "state": "checked",
        "configured": channel.get("configured") is True,
        "running": channel.get("running") is True,
        "connected": channel.get("connected") is True,
        "error_code": "QQ_PLATFORM_DISCONNECTED" if channel.get("lastError") and not channel.get("connected") else None,
    }
    for field in ("lastConnectedAt", "lastInboundAt", "lastOutboundAt"):
        value = channel.get(field)
        result[field] = (
            value / 1000
            if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value / 1000 <= now + 60
            else None
        )
    return result


def probe_qq_health(
    *,
    ws_url: str | None = None,
    token: str | None = None,
    output_path: Path | None = None,
) -> dict[str, Any]:
    """Probe loopback ws://127.0.0.1:18789 health RPC with zero Node CLI forks."""
    from qq_notifications import ws_rpc_call

    target_url = (ws_url or os.environ.get("OPENCLAW_GATEWAY_WS_URL") or "ws://127.0.0.1:18789").strip()
    auth_token = (token if token is not None else (os.environ.get("OPENCLAW_GATEWAY_TOKEN") or "")).strip() or None
    try:
        raw = ws_rpc_call(target_url, "health", {}, token=auth_token, timeout=8.0)
        payload = raw.get("payload") if isinstance(raw, dict) and raw.get("type") == "res" and raw.get("ok") is True else raw
        if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("channels", {}).get("qqbot"), dict):
            raise ValueError("INVALID_HEALTH_PAYLOAD")
        result = sanitize_qq_health(payload)
    except Exception:
        result = {"updated_at": time.time(), "state": "unavailable", "error_code": "QQ_HEALTH_CHECK_FAILED"}

    if output_path is not None:
        try:
            _atomic_json_write(output_path, result)
        except OSError:
            pass
    return result


class _MeetingLaneState:
    def __init__(self) -> None:
        self.restored = False
        self.next_maintenance = 0.0
        self.maintenance_interval = _env_float("MEETING_WORKER_MAINTENANCE_SECONDS", 60.0, 60.0, 900.0)


def _run_meeting_cycle(app, state: _MeetingLaneState) -> dict[str, Any]:
    from models import db
    from meeting_auth import _restore_cli_state
    from meeting_worker import _lock_meeting_schedule, _parse_meeting_time, run_once

    with app.app_context():
        try:
            if not state.restored:
                _restore_cli_state()
                state.restored = True
            worked = bool(run_once(app))
            mono = time.monotonic()
            if mono >= state.next_maintenance:
                state.next_maintenance = mono + state.maintenance_interval
                from meeting_operations import archive_finished_meetings, reconcile_one, repair_outbox

                archive_finished_meetings()
                if not worked:
                    repair_outbox()
                    reconcile_one({"_lock_meeting_schedule": _lock_meeting_schedule, "parse_meeting_time": _parse_meeting_time})
            return {"worked": worked, "next_wait": 2.0 if worked else None}
        finally:
            db.session.remove()


def _run_secretary_cycle(app) -> dict[str, Any]:
    from models import SecretaryDelivery, SecretaryMemo, db
    from secretary import schedule_daily, send_due
    from secretary_tasks import complete_due_memos
    from sqlalchemy import func

    with app.app_context():
        try:
            try:
                complete_due_memos()
            except Exception:
                db.session.rollback()
                app.logger.warning("secretary_auto_completion_failed")
            try:
                schedule_daily(progress_lane="secretary")
            except Exception:
                db.session.rollback()
                app.logger.warning("secretary_schedule_failed")
            sent = send_due()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            next_delivery = (
                db.session.query(func.min(SecretaryDelivery.scheduled_at))
                .filter(SecretaryDelivery.status.in_(["pending", "retry", "email_pending", "email_retry"]))
                .scalar()
            )
            next_memo = (
                db.session.query(func.min(SecretaryMemo.due_at))
                .filter(
                    SecretaryMemo.status == "open",
                    SecretaryMemo.reminder_suppressed.is_(False),
                    SecretaryMemo.due_at.isnot(None),
                )
                .scalar()
            )
            candidates = [ts for ts in (next_delivery, next_memo) if ts is not None]
            next_wait = None
            if candidates:
                earliest = min(candidates)
                next_wait = max(0.5, (earliest - now).total_seconds())
            return {"worked": sent > 0, "next_wait": next_wait}
        finally:
            db.session.remove()


class _NotificationLaneState:
    def __init__(self) -> None:
        self.next_repair = 0.0


def _run_notifications_cycle(app, state: _NotificationLaneState) -> dict[str, Any]:
    from models import MeetingNotification, QQNotificationDelivery, db
    from meeting_notifications import enqueue_reminders, send_due as send_mail
    from qq_notifications import reconcile_outbox, send_due as send_qq
    from sqlalchemy import func, or_

    with app.app_context():
        try:
            mono = time.monotonic()
            if mono >= state.next_repair:
                reconcile_outbox()
                enqueue_reminders()
                from meeting_operations import monitor_mail

                monitor_mail()
                state.next_repair = mono + 60.0
            qq_sent = send_qq()
            mail_sent = send_mail()
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            next_qq = (
                db.session.query(func.min(QQNotificationDelivery.scheduled_at))
                .filter(QQNotificationDelivery.status.in_(["pending", "retry"]))
                .scalar()
            )
            mail_query = db.session.query(func.min(MeetingNotification.scheduled_at)).filter(
                MeetingNotification.channel == "email",
                MeetingNotification.status.in_(["pending", "retry"]),
            )
            if os.environ.get("MEETING_EMAIL_NOTIFICATION_ENABLED", "false").lower() != "true":
                mail_query = mail_query.filter(
                    or_(MeetingNotification.event == "booking_failed", MeetingNotification.event.like("qq_fallback_%"))
                )
            next_mail = mail_query.scalar()
            candidates = [ts for ts in (next_qq, next_mail) if ts is not None]
            next_wait = None
            if candidates:
                next_wait = max(0.5, (min(candidates) - now).total_seconds())
            return {"worked": (qq_sent + mail_sent) > 0, "next_wait": next_wait}
        finally:
            db.session.remove()


class UnifiedWorker:
    """Supervises meeting, secretary, notifications, and integrated monitors in one asyncio process."""

    def __init__(
        self,
        app,
        *,
        lane_runners: dict[str, Callable[[], Any]] | None = None,
        watchdog: ProgressWatchdog | None = None,
        dsn: str | None = None,
        max_idle_seconds: float | None = None,
        crash_base_delay: float = 0.002,
        crash_max_delay: float = 5.0,
        enable_monitors: bool = True,
        enable_root_monitors: bool | None = None,
    ) -> None:
        self.app = app
        self.watchdog = watchdog or ProgressWatchdog(LANES, budget=90)
        self.dsn = dsn if dsn is not None else app.config.get("SQLALCHEMY_DATABASE_URI", "")
        self.crash_base_delay = max(0.001, float(crash_base_delay))
        self.crash_max_delay = max(self.crash_base_delay, float(crash_max_delay))
        self.enable_monitors = enable_monitors
        if enable_root_monitors is None:
            self.enable_root_monitors = os.environ.get("UNIFIED_WORKER_ROOT_MONITORS", "true").strip().lower() in {
                "1",
                "true",
                "yes",
            }
        else:
            self.enable_root_monitors = bool(enable_root_monitors)

        if max_idle_seconds is not None:
            self.max_idle_seconds = max(0.5, float(max_idle_seconds))
        else:
            from pg_notify import poll_fallback_enabled

            default_idle = 5.0 if poll_fallback_enabled() else 60.0
            self.max_idle_seconds = _env_float("UNIFIED_WORKER_IDLE_SECONDS", default_idle, 1.0, 300.0)

        self._meeting_state = _MeetingLaneState()
        self._notif_state = _NotificationLaneState()
        default_runners: dict[str, Callable[[], Any]] = {
            "meeting": lambda: _run_meeting_cycle(self.app, self._meeting_state),
            "secretary": lambda: _run_secretary_cycle(self.app),
            "notifications": lambda: _run_notifications_cycle(self.app, self._notif_state),
        }
        if lane_runners:
            default_runners.update(lane_runners)
        self.lane_runners = default_runners

        self.semaphores = {lane: asyncio.Semaphore(1) for lane in LANES}
        self.lane_stats: dict[str, dict[str, Any]] = {
            lane: {"runs": 0, "errors": 0, "last_error": None} for lane in LANES
        }
        self._events: dict[str, asyncio.Event] = {}
        self._stop_event: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._listener = None
        self._unregister_local = None

    def _ensure_sync_primitives(self) -> None:
        if self._stop_event is None:
            self._stop_event = asyncio.Event()
        for lane in LANES:
            if lane not in self._events:
                self._events[lane] = asyncio.Event()

    def wake_lane(self, payload: str = "all") -> None:
        """Wake one or all lane tasks in <1ms from LISTEN/NOTIFY or local emitters."""
        from pg_notify import parse_lane_payload

        targets = parse_lane_payload(payload)
        loop = self._loop
        for lane in targets:
            event = self._events.get(lane)
            if event is None:
                continue
            if loop is not None and loop.is_running():
                try:
                    running = asyncio.get_running_loop()
                except RuntimeError:
                    running = None
                if running is loop:
                    event.set()
                else:
                    loop.call_soon_threadsafe(event.set)
            else:
                event.set()

    def stop(self) -> None:
        stop_event = self._stop_event
        loop = self._loop
        if stop_event is None:
            return
        if loop is not None and loop.is_running():
            try:
                running = asyncio.get_running_loop()
            except RuntimeError:
                running = None
            if running is loop:
                stop_event.set()
            else:
                loop.call_soon_threadsafe(stop_event.set)
        else:
            stop_event.set()

    async def _execute_lane(self, lane: str) -> Any:
        runner = self.lane_runners[lane]
        if asyncio.iscoroutinefunction(runner):
            return await runner()
        return await asyncio.to_thread(runner)

    def _compute_wait(self, lane: str, result: Any) -> float:
        wait = self.max_idle_seconds
        if isinstance(result, dict) and isinstance(result.get("next_wait"), (int, float)):
            wait = min(wait, max(0.05, float(result["next_wait"])))
        return wait

    async def _wait_or_stop(self, event: asyncio.Event, timeout: float) -> bool:
        assert self._stop_event is not None
        if self._stop_event.is_set():
            return False
        wake_task = asyncio.create_task(event.wait())
        stop_task = asyncio.create_task(self._stop_event.wait())
        try:
            done, pending = await asyncio.wait(
                {wake_task, stop_task},
                timeout=max(0.0, timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            return wake_task in done and not self._stop_event.is_set()
        finally:
            for task in (wake_task, stop_task):
                if not task.done():
                    task.cancel()

    async def _supervise_lane(self, lane: str) -> None:
        assert self._stop_event is not None
        event = self._events[lane]
        crash_streak = 0
        while not self._stop_event.is_set():
            self.watchdog.progress(lane)
            event.clear()
            try:
                async with self.semaphores[lane]:
                    result = await self._execute_lane(lane)
                crash_streak = 0
                self.lane_stats[lane]["runs"] += 1
                wait = self._compute_wait(lane, result)
                self.watchdog.progress(lane, wait)
                await self._wait_or_stop(event, wait)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.lane_stats[lane]["errors"] += 1
                self.lane_stats[lane]["last_error"] = f"{type(exc).__name__}: {exc}"
                logger.warning("unified_worker_lane_error lane=%s err=%s", lane, type(exc).__name__)
                backoff = min(self.crash_max_delay, self.crash_base_delay * (2 ** min(crash_streak, 10)))
                crash_streak += 1
                self.watchdog.progress(lane, backoff)
                await self._wait_or_stop(event, backoff)

    async def _watchdog_loop(self) -> None:
        assert self._stop_event is not None
        interval = _env_float("UNIFIED_WORKER_WATCHDOG_INTERVAL", 15.0, 1.0, 45.0)
        raw_files = os.environ.get("MEETING_WORKER_HEALTH_FILES", "").strip()
        if raw_files:
            health_files = [p.strip() for p in raw_files.split(",") if p.strip()]
        else:
            single = os.environ.get("MEETING_WORKER_HEALTH_FILE", "").strip()
            health_files = [single] if single else []
        while not self._stop_event.is_set():
            if self._listener is not None and not self._listener.active and self._loop is not None:
                try:
                    from pg_notify import PgListener

                    replacement = PgListener(self.dsn, self.wake_lane)
                    if replacement.start(self._loop):
                        self._listener = replacement
                except Exception:
                    logger.debug("unified_worker_pg_reconnect_failed", exc_info=True)
            state = self.watchdog.snapshot()
            if state["healthy"]:
                try:
                    systemd_notify("WATCHDOG=1")
                except OSError:
                    pass
            for health_file in health_files:
                try:
                    save_health_file(health_file, state)
                except OSError:
                    pass
            await self._wait_or_stop(asyncio.Event(), interval)

    async def _oauth_alert_loop(self) -> None:
        assert self._stop_event is not None
        interval = _env_float("MEETING_OAUTH_ALERT_INTERVAL_SECONDS", 300.0, 30.0, 3600.0)
        while not self._stop_event.is_set():
            state_loc = os.environ.get("MEETING_OAUTH_ALERT_STATE", "").strip()
            op_email = os.environ.get("MEETING_OAUTH_ALERT_OPERATOR_EMAIL", "").strip()
            adm_email = os.environ.get("MEETING_OAUTH_ALERT_ADMIN_EMAIL", "").strip()
            login_url = os.environ.get("MEETING_OAUTH_ALERT_LOGIN_URL", "").strip()
            if state_loc and op_email and adm_email and login_url:
                try:
                    threshold = int(os.environ.get("MEETING_OAUTH_ALERT_FAILURE_THRESHOLD", "3"))
                except ValueError:
                    threshold = 3

                def _run_check() -> None:
                    from meeting_auth_monitor import check_and_notify
                    from models import db

                    with self.app.app_context():
                        try:
                            check_and_notify(
                                Path(state_loc),
                                op_email,
                                adm_email,
                                login_url,
                                failure_threshold=threshold,
                                keepalive=True,
                            )
                        finally:
                            db.session.remove()

                try:
                    await asyncio.to_thread(_run_check)
                except Exception:
                    logger.warning("oauth_alert_check_failed", exc_info=True)
            await self._wait_or_stop(asyncio.Event(), interval)

    async def _runtime_monitor_loop(self) -> None:
        assert self._stop_event is not None
        interval = _env_float("RUNTIME_MONITOR_INTERVAL_SECONDS", 30.0, 5.0, 300.0)
        output_path = Path(os.environ.get("RUNTIME_HEALTH_FILE", "/var/lib/meeting-site/runtime-health.json"))
        pg_conn = None
        previous: dict[str, Any] = {}
        try:
            while not self._stop_event.is_set():
                def _sample() -> dict[str, Any]:
                    nonlocal pg_conn
                    from pg_notify import _is_postgres_dsn, _normalize_psycopg2_dsn

                    if pg_conn is None and _is_postgres_dsn(self.dsn):
                        try:
                            import psycopg2

                            pg_conn = psycopg2.connect(_normalize_psycopg2_dsn(self.dsn))
                            pg_conn.set_session(readonly=True)
                        except Exception:
                            pg_conn = None
                    snap = collect_runtime_snapshot(previous, pg_conn=pg_conn)
                    if snap["job_queues"].get("state") == "unavailable" and pg_conn is not None:
                        try:
                            pg_conn.close()
                        except Exception:
                            pass
                        pg_conn = None
                    if output_path.parent.is_dir() and os.access(output_path.parent, os.W_OK):
                        try:
                            _atomic_json_write(output_path, snap)
                        except OSError:
                            pass
                    return snap

                try:
                    previous = await asyncio.to_thread(_sample)
                except Exception:
                    logger.warning("runtime_monitor_sample_failed", exc_info=True)
                await self._wait_or_stop(asyncio.Event(), interval)
        finally:
            if pg_conn is not None:
                try:
                    pg_conn.close()
                except Exception:
                    pass

    async def _qq_health_loop(self) -> None:
        assert self._stop_event is not None
        interval = _env_float("QQ_HEALTH_INTERVAL_SECONDS", 90.0, 60.0, 120.0)
        output_path = Path(os.environ.get("QQ_HEALTH_FILE", "/var/lib/meeting-site/qq-health.json"))
        while not self._stop_event.is_set():
            if self.app.config.get("QQ_ASSISTANT_ENABLED"):
                try:
                    target = output_path if output_path.parent.is_dir() and os.access(output_path.parent, os.W_OK) else None
                    await asyncio.to_thread(probe_qq_health, output_path=target)
                except Exception:
                    logger.warning("qq_health_probe_failed", exc_info=True)
            await self._wait_or_stop(asyncio.Event(), interval)

    async def run(self, *, duration: float | None = None) -> None:
        self._loop = asyncio.get_running_loop()
        self._ensure_sync_primitives()

        from pg_notify import PgListener, register_local_wake

        self._unregister_local = register_local_wake(self.wake_lane)
        listener = PgListener(self.dsn, self.wake_lane)
        try:
            if listener.start(self._loop):
                self._listener = listener
        except Exception:
            logger.warning("unified_worker_pg_listen_failed", exc_info=True)
            listener.stop()

        self.watchdog.ready = True
        try:
            systemd_notify("READY=1\nWATCHDOG=1")
        except OSError:
            pass

        tasks = [asyncio.create_task(self._supervise_lane(lane), name=f"lane-{lane}") for lane in LANES]
        tasks.append(asyncio.create_task(self._watchdog_loop(), name="watchdog-heartbeat"))
        if self.enable_monitors:
            tasks.append(asyncio.create_task(self._oauth_alert_loop(), name="monitor-oauth-alert"))
            if self.enable_root_monitors:
                tasks.append(asyncio.create_task(self._runtime_monitor_loop(), name="monitor-runtime"))
                tasks.append(asyncio.create_task(self._qq_health_loop(), name="monitor-qq-health"))

        try:
            if duration is not None:
                await asyncio.sleep(max(0.0, duration))
                self.stop()
            assert self._stop_event is not None
            await self._stop_event.wait()
        finally:
            self.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self._listener is not None:
                self._listener.stop()
                self._listener = None
            if self._unregister_local is not None:
                self._unregister_local()
                self._unregister_local = None


def run_once(app) -> dict[str, Any]:
    """Execute one synchronous cycle for all three lanes (smoke tests and manual runs)."""
    meeting_state = _MeetingLaneState()
    notif_state = _NotificationLaneState()
    return {
        "meeting": _run_meeting_cycle(app, meeting_state),
        "secretary": _run_secretary_cycle(app),
        "notifications": _run_notifications_cycle(app, notif_state),
    }


def main() -> None:
    os.environ["MEETING_INLINE_WORKER"] = "false"
    os.environ.setdefault("QQ_DIRECT_WS_SEND", "true")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Run one cycle across all lanes and exit")
    args = parser.parse_args()

    from db_lite import create_worker_app

    worker_app = create_worker_app()
    if args.once:
        run_once(worker_app)
        return

    with worker_app.app_context():
        from models import db

        if db.engine.dialect.name != "postgresql":
            raise SystemExit("Unified production worker requires PostgreSQL; no SQLite fallback.")

    worker = UnifiedWorker(worker_app)

    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    loop.add_signal_handler(sig, worker.stop)
                except NotImplementedError:
                    pass
        await worker.run()

    asyncio.run(_runner())


if __name__ == "__main__":
    main()
