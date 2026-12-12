"""Passive database observations: reading health NEVER opens a DB connection."""
import threading
import time

_lock = threading.Lock()
_observed = None
_available = None


def record(available):
    global _observed, _available
    with _lock:
        _observed, _available = time.monotonic(), bool(available)


def snapshot(max_age=900):
    with _lock:
        age = None if _observed is None else max(0, int(time.monotonic()-_observed))
        status = 'unknown' if age is None or age > max_age else ('ready' if _available else 'unavailable')
        return {'status':status,'database':True if status=='ready' else False if status=='unavailable' else None,
                'observation_age_seconds':age,'check_mode':'passive','active_probe_interval_hours':6}
