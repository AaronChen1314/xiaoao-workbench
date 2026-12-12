"""PostgreSQL LISTEN/NOTIFY wakeups with in-process asyncio dispatch fallback."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
from typing import Callable

logger = logging.getLogger(__name__)

CHANNEL = "queue_wake"
VALID_LANES = frozenset({"meeting", "secretary", "notifications", "all"})
_LANE_ALIASES = {
    "meeting": ("meeting",),
    "secretary": ("secretary",),
    "notifications": ("notifications",),
    "mail": ("notifications",),
    "qq": ("notifications",),
    "all": ("meeting", "secretary", "notifications"),
    "": ("meeting", "secretary", "notifications"),
}
_SAFE_PAYLOAD_RE = re.compile(r"^[a-z0-9_-]{1,32}$")

_local_callbacks_lock = threading.Lock()
_local_callbacks: list[Callable[[str], None]] = []


def poll_fallback_enabled() -> bool:
    """Return True when periodic polling fallback is explicitly enabled."""
    return os.environ.get("UNIFIED_WORKER_POLL_FALLBACK", "false").strip().lower() in {"1", "true", "yes"}


def parse_lane_payload(payload: str | None) -> tuple[str, ...]:
    """Normalize a queue_wake payload into canonical unified worker lane names."""
    normalized = (payload or "").strip().lower()
    if normalized in _LANE_ALIASES:
        return _LANE_ALIASES[normalized]
    return ("meeting", "secretary", "notifications")


def register_local_wake(callback: Callable[[str], None]) -> Callable[[], None]:
    """Register an in-process wakeup callback invoked on notify_lane calls."""
    with _local_callbacks_lock:
        _local_callbacks.append(callback)

    def unregister() -> None:
        with _local_callbacks_lock:
            try:
                _local_callbacks.remove(callback)
            except ValueError:
                pass

    return unregister


def _dispatch_local(lane: str) -> None:
    with _local_callbacks_lock:
        callbacks = list(_local_callbacks)
    for callback in callbacks:
        try:
            callback(lane)
        except Exception:
            logger.debug("local_wake_callback_failed lane=%s", lane, exc_info=True)


def notify_lane(lane: str, session=None) -> bool:
    """Emit PostgreSQL NOTIFY queue_wake, '<lane>' (safe no-op on SQLite).

    When an active session transaction is open, executes pg_notify inside that
    transaction so listeners wake only after commit. Otherwise executes in
    AUTOCOMMIT on the engine so post-commit callers wake immediately.
    Also notifies any in-process listeners (e.g. unified_worker).
    """
    clean_lane = (lane or "all").strip().lower()
    if not _SAFE_PAYLOAD_RE.fullmatch(clean_lane):
        raise ValueError("INVALID_NOTIFY_LANE")

    _dispatch_local(clean_lane)

    try:
        active_session = session
        engine = None
        if active_session is None:
            import sys
            flask_mod = sys.modules.get("flask")
            if flask_mod is None or not flask_mod.has_app_context():
                return False
            from models import db

            active_session = db.session
            engine = db.engine
        else:
            engine = active_session.get_bind()

        if engine is None or engine.dialect.name != "postgresql":
            return False

        from sqlalchemy import text

        if session is not None or active_session.in_transaction():
            active_session.execute(
                text("SELECT pg_notify(:channel, :payload)"),
                {"channel": CHANNEL, "payload": clean_lane},
            )
        else:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(
                    text("SELECT pg_notify(:channel, :payload)"),
                    {"channel": CHANNEL, "payload": clean_lane},
                )
        return True
    except Exception:
        logger.debug("pg_notify_emit_skipped lane=%s", clean_lane, exc_info=True)
        return False


def _is_postgres_dsn(dsn: str | None) -> bool:
    if not dsn:
        return False
    lowered = dsn.strip().lower()
    return lowered.startswith("postgresql://") or lowered.startswith("postgresql+") or lowered.startswith("postgres://")


def _normalize_psycopg2_dsn(dsn: str) -> str:
    value = dsn.strip()
    if value.startswith("postgresql+psycopg2://"):
        return "postgresql://" + value[len("postgresql+psycopg2://"):]
    if value.startswith("postgresql+psycopg://"):
        return "postgresql://" + value[len("postgresql+psycopg://"):]
    if value.startswith("postgres://"):
        return "postgresql://" + value[len("postgres://"):]
    return value


class PgListener:
    """Persistent non-blocking PostgreSQL LISTEN loop using asyncio loop.add_reader."""

    def __init__(self, dsn: str | None, on_notify: Callable[[str], None], *, channel: str = CHANNEL):
        self.dsn = dsn or ""
        self.on_notify = on_notify
        self.channel = channel
        self._conn = None
        self._fd: int | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._closed = False

    @property
    def active(self) -> bool:
        return self._conn is not None and not self._closed

    def start(self, loop: asyncio.AbstractEventLoop | None = None) -> bool:
        if self._closed or not _is_postgres_dsn(self.dsn):
            return False
        try:
            import psycopg2
        except ImportError:
            return False

        self._loop = loop or asyncio.get_running_loop()
        pg_dsn = _normalize_psycopg2_dsn(self.dsn)
        conn = psycopg2.connect(pg_dsn)
        conn.set_session(autocommit=True)
        with conn.cursor() as cur:
            cur.execute(f"LISTEN {self.channel};")
        fd = conn.fileno()
        self._conn = conn
        self._fd = fd
        self._loop.add_reader(fd, self._on_readable)
        return True

    def _on_readable(self) -> None:
        conn = self._conn
        if conn is None or self._closed:
            return
        try:
            conn.poll()
            while conn.notifies:
                item = conn.notifies.pop(0)
                self.on_notify(item.payload)
        except Exception:
            logger.warning("pg_listener_read_error", exc_info=True)
            self.stop()

    def stop(self) -> None:
        self._closed = True
        if self._loop is not None and self._fd is not None:
            try:
                self._loop.remove_reader(self._fd)
            except Exception:
                pass
        self._fd = None
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


async def listen_and_wait(
    dsn: str | None,
    timeout: float,
    loop: asyncio.AbstractEventLoop | None = None,
    *,
    event: asyncio.Event | None = None,
    on_notify: Callable[[str], None] | None = None,
) -> list[str]:
    """Wait up to ``timeout`` seconds for PostgreSQL NOTIFY or local wakeups.

    Uses ``psycopg2`` + ``loop.add_reader`` on PostgreSQL DSNs for millisecond
    wakeups without polling. Falls back to ``event``/timer when non-PG or when
    ``UNIFIED_WORKER_POLL_FALLBACK=true``.
    """
    active_loop = loop or asyncio.get_running_loop()
    bounded_timeout = max(0.0, float(timeout))
    if poll_fallback_enabled():
        bounded_timeout = min(bounded_timeout, 5.0)

    received: list[str] = []
    wake_event = event or asyncio.Event()

    def _handle_payload(payload: str) -> None:
        received.append(payload)
        if on_notify is not None:
            on_notify(payload)
        wake_event.set()

    unregister = register_local_wake(
        lambda lane: active_loop.call_soon_threadsafe(_handle_payload, lane)
    )
    listener: PgListener | None = None
    try:
        if _is_postgres_dsn(dsn):
            listener = PgListener(dsn, _handle_payload)
            try:
                listener.start(active_loop)
            except Exception:
                logger.warning("pg_listen_connect_failed", exc_info=True)
                listener.stop()
                listener = None
        if not received and bounded_timeout > 0:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=bounded_timeout)
            except asyncio.TimeoutError:
                pass
        return received
    finally:
        unregister()
        if listener is not None:
            listener.stop()
