"""Optional host-wide physical I/O leases. PostgreSQL remains the task queue."""
from functools import wraps
import json
import os
from pathlib import Path
import time

KINDS={'weather','notification'}


class SharedBusy(Exception):pass


def _lock(stream):
    stream.seek(0)
    if os.name=='nt':
        import msvcrt
        msvcrt.locking(stream.fileno(),msvcrt.LK_NBLCK,1)
    else:
        import fcntl
        fcntl.flock(stream.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)


class Lease:
    def __init__(self,kind):
        if kind not in KINDS:raise ValueError('UNKNOWN_IO_LANE')
        self.kind,self.stream,self.enabled=kind,None,bool(os.environ.get('SHARED_IO_LIMIT_DIR'))
        self.acquired=False;self.path=None;self.count=0

    def __enter__(self):
        if not self.enabled:self.acquired=True;return self
        base=Path(os.environ['SHARED_IO_LIMIT_DIR']);self.path=base/(self.kind+'.lock')
        try:
            base.mkdir(parents=True,exist_ok=True,mode=0o750)
            self.stream=self.path.open('a+b')
            if os.fstat(self.stream.fileno()).st_size==0:self.stream.write(b'0');self.stream.flush()
            _lock(self.stream);self.acquired=True
            self._state(True)
        except OSError:
            if self.stream:self.stream.close();self.stream=None
        return self

    def _state(self,active):
        # Each kind has one physical slot. Metadata uses a separate atomic file,
        # never replaces the locked inode and never includes task/user contents.
        if not self.path:return
        state_path=self.path.with_suffix('.json')
        try:
            if active:
                try:self.count=int(json.loads(state_path.read_text()).get('completed',0))
                except (OSError,ValueError,TypeError):self.count=0
            temporary=state_path.with_suffix('.'+str(os.getpid())+'.tmp')
            temporary.write_text(json.dumps({'active':active,'updated_at':time.time(),
                'completed':self.count+(0 if active else 1),'limit':1}),encoding='utf-8')
            os.chmod(temporary,0o640);temporary.replace(state_path)
        except OSError:pass

    def __exit__(self,*args):
        if self.stream:
            try:
                if self.acquired:self._state(False)
            finally:self.stream.close();self.stream=None;self.acquired=False


class ConditionalLease:
    """Acquire a physical I/O Lease only when work actually exists."""

    def __init__(self, kind, has_work=True):
        if kind not in KINDS:
            raise ValueError('UNKNOWN_IO_LANE')
        self.kind = kind
        self._has_work = has_work
        self._lease = None
        self.acquired = False
        self.skipped = False

    def __enter__(self):
        ready = self._has_work() if callable(self._has_work) else bool(self._has_work)
        if not ready:
            self.skipped = True
            self.acquired = False
            return self
        self._lease = Lease(self.kind)
        self._lease.__enter__()
        self.acquired = self._lease.acquired
        return self

    def __exit__(self, *args):
        if self._lease is not None:
            try:
                self._lease.__exit__(*args)
            finally:
                self._lease = None
                self.acquired = False


def acquire_if_work(kind, has_work=True):
    """Return a context manager that avoids disk lock/metadata writes when idle."""
    return ConditionalLease(kind, has_work)


def serialized(kind,*,busy_result=None,raise_busy=False,has_work=None):
    def decorate(function):
        @wraps(function)
        def wrapped(*args,**kwargs):
            if has_work is not None and not has_work(*args,**kwargs):
                return busy_result
            with Lease(kind) as lease:
                if not lease.acquired:
                    if raise_busy:raise SharedBusy('SHARED_IO_BUSY')
                    return busy_result
                return function(*args,**kwargs)
        return wrapped
    return decorate


def weather_get(*args,**kwargs):
    from secretary_weather_fetch import fetch_weather_url
    with Lease('weather') as lease:
        if not lease.acquired:raise SharedBusy('WEATHER_BUSY')
        return fetch_weather_url(*args,**kwargs)


def snapshot(directory):
    result={}
    for kind in sorted(KINDS):
        path=Path(directory)/(kind+'.lock')
        if not path.exists():result[kind]={'state':'unconfigured'};continue
        active=False
        try:
            with path.open('r+b') as stream:
                try:_lock(stream)
                except BlockingIOError:active=True
                except OSError:
                    if os.name=='nt':active=True
                    else:raise
            try:
                data_path=path.with_suffix('.json')
                if data_path.stat().st_size>4096:raise ValueError()
                data=json.loads(data_path.read_text());completed=data.get('completed')
                if not isinstance(completed,int) or isinstance(completed,bool) or completed<0:completed=None
            except (OSError,ValueError,TypeError):completed=None
            result[kind]={'state':'current','active':int(active),'limit':1,'completed':completed}
        except OSError:result[kind]={'state':'unavailable'}
    return result
