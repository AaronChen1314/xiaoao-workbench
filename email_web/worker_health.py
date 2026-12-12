"""Progress watchdog for the independent worker's meeting, QQ, and mail lanes.

Only real progress/waits extend a lane's lease. A separate timer cannot mark a
stuck lane healthy. systemd owns process recovery; PostgreSQL owns task state.
"""
import json
import os
from pathlib import Path
import socket
import tempfile
import threading
import time
import math


class ProgressWatchdog:
    def __init__(self, lanes, *, clock=time.monotonic, budget=90):
        self.clock, self.budget = clock, budget
        self.lock = threading.Lock()
        self.deadlines = {lane: clock() + budget for lane in lanes}
        self.ready = False

    def progress(self, lane, wait=0):
        with self.lock:
            if lane in self.deadlines:
                self.deadlines[lane] = self.clock() + max(0, min(float(wait), 900)) + self.budget

    def snapshot(self):
        with self.lock:
            stalled = sorted(name for name, deadline in self.deadlines.items() if self.clock() > deadline)
        return {'healthy': self.ready and not stalled, 'stalled_lanes': stalled,
                'ready': self.ready, 'pid': os.getpid(), 'updated_at': time.time()}


def _notify(message):
    address = os.environ.get('NOTIFY_SOCKET')
    if not address: return
    if address.startswith('@'): address = '\0' + address[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as channel:
        channel.settimeout(0.5)
        channel.connect(address)
        channel.sendall(message.encode())


def _save(path, value):
    target = Path(path)
    fd, temp = tempfile.mkstemp(prefix='.worker-health-', dir=target.parent)
    try:
        with os.fdopen(fd, 'w') as stream: json.dump(value, stream)
        os.chmod(temp, 0o640)
        os.replace(temp, target)
    finally:
        if os.path.exists(temp): os.unlink(temp)


_monitor = None


def start(lanes):
    global _monitor
    if _monitor is not None: return
    if not os.environ.get('NOTIFY_SOCKET') and not os.environ.get('MEETING_WORKER_HEALTH_FILE'): return
    _monitor = ProgressWatchdog(lanes)

    def observe():
        while True:
            state = _monitor.snapshot()
            if state['healthy']:
                try: _notify('WATCHDOG=1')
                except OSError: pass  # A lost notify channel must not fake health.
            path = os.environ.get('MEETING_WORKER_HEALTH_FILE')
            if path:
                try: _save(path, state)
                except OSError: pass
            time.sleep(5)
    threading.Thread(target=observe, name='worker-progress-watchdog', daemon=True).start()


def progress(lane, wait=0):
    if _monitor: _monitor.progress(lane, wait)


def ready():
    if _monitor:
        _monitor.ready = True
        _notify('READY=1\nWATCHDOG=1')


def _public_status(path):
    try:
        with Path(path).open() as stream: value = json.loads(stream.read(4096))
        updated=float(value['updated_at'])
        if not math.isfinite(updated) or updated>time.time()+5:raise ValueError('invalid health timestamp')
        age = max(0, time.time() - updated)
        lanes = [name for name in value.get('stalled_lanes', []) if name in {'meeting', 'mail', 'qq', 'secretary', 'secretary_schedule'}]
        return {'state': 'healthy' if age <= 20 and value.get('healthy') is True else 'recovering',
                'age_seconds': round(age), 'stalled_lanes': lanes}
    except (OSError, ValueError, TypeError, KeyError):
        return {'state': 'unknown'}


def public_status():
    paths=os.environ.get('MEETING_WORKER_HEALTH_FILES','').split(',')
    paths=[p.strip() for p in paths if p.strip()]
    if paths:
        views=[{'name':name,**_public_status(path)} for name,path in zip(['meeting','secretary','notifications'],paths[:3])]
        return {'state':'healthy' if len(views)==3 and all(v['state']=='healthy' for v in views) else 'recovering',
            'workers':views,'stalled_lanes':[v['name']+':'+lane for v in views for lane in v.get('stalled_lanes',[])]}
    path=os.environ.get('MEETING_WORKER_HEALTH_FILE')
    return _public_status(path) if path else {'state':'unconfigured'}
