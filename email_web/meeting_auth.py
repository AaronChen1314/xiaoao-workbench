"""Short-lived bridge for Tencent Meeting device OAuth.

The CLI owns the OAuth protocol and encrypted credential storage.  This module
only exposes the authorization URL through permission-checked routes;
it never accepts or logs a callback code or credential material.
"""
from __future__ import annotations

import os
import re
import subprocess
import shutil
import json
import hashlib
import tempfile
from urllib.parse import urlsplit
import threading
import base64
import io
import tarfile
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timedelta, timezone

_lock = threading.Lock()
_process = None
_state = {"status": "idle", "url": None, "started_at": None, "error": None}
_URL = re.compile(r"https://[^\s\"']+", re.I)
_AUTH_TIMEOUT_SECONDS = 5 * 60


def _reader(proc, app, staged):
    global _state
    deadline = threading.Timer(_AUTH_TIMEOUT_SECONDS, proc.kill)
    deadline.daemon = True
    deadline.start()
    try:
        for line in iter(proc.stdout.readline, ""):
            match = _URL.search(line or "")
            url = match.group(0).rstrip(".,)") if match else ""
            host = urlsplit(url).hostname
            if host == "meeting.tencent.com" or (host and host.endswith(".meeting.tencent.com")):
                with _lock:
                    if proc is not _process:
                        return
                    _state["url"] = url
                    _state["status"] = "awaiting_authorization"
        code = proc.wait(timeout=5)
        executable = os.environ.get("TMEET_BIN", "tmeet")
        environment = _staged_environment(staged) if staged else None
        auth = check_cli(executable, environment=environment) if code == 0 else {}
        authenticated = auth.get('status') == 'authenticated'
        with _lock:
            if proc is not _process:
                return
            if authenticated:
                with app.app_context():
                    if staged:
                        _assert_platform_account_available(staged)
                        _activate_staged_account(staged)
                    _archive_cli_state()
                _state.update(status="authenticated", url=None, error=None, account=auth.get("account"))
            else:
                # A CLI timeout/cancel used to leave this state forever.
                _state.update(status="failed", url=None)
                _state["error"] = (
                    "授权链接已过期或授权已取消，请重新生成。"
                    if code != 0
                    else "授权进程结束，但未检测到有效的腾讯会议登录。"
                )
    except Exception as exc:
        with _lock:
            if proc is not _process:
                return
            _state["status"] = "failed"
            _state["url"] = None
            _state["error"] = str(exc) if isinstance(exc, ScopedAccountConflict) else "授权处理失败，请重新生成授权链接。"
    finally:
        deadline.cancel()
        if staged:
            shutil.rmtree(staged, ignore_errors=True)


def start(*, reauthorize=False):
    global _process, _state
    with _lock:
        if _state["status"] in {"starting", "awaiting_authorization"} and _process:
            return dict(_state)
        executable = os.environ.get("TMEET_BIN", "tmeet")
        _restore_cli_state()
        if not reauthorize and _check_auth(executable):
            _state = {"status": "authenticated", "url": None, "started_at": None, "error": None}
            _archive_cli_state()
            return dict(_state)
        staged = None
        environment = None
        if reauthorize:
            live = _config_dir()
            live.mkdir(parents=True, exist_ok=True, mode=0o700)
            staged = Path(tempfile.mkdtemp(prefix='.oauth-', dir=live.parent))
            (staged / 'config').mkdir(mode=0o700)
            (staged / 'data').mkdir(mode=0o700)
            for source, target in (
                (live / '.machine_id', staged / 'config/.machine_id'),
                (_state_dir() / 'master.key', staged / 'data/master.key'),
            ):
                if source.is_file():
                    shutil.copyfile(source, target)
                    target.chmod(0o600)
            environment = _staged_environment(staged)
        try:
            _process = subprocess.Popen(
                [executable, "auth", "login", "--no-browser"],
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                bufsize=1, shell=False, env=environment,
            )
        except OSError:
            if staged:
                shutil.rmtree(staged, ignore_errors=True)
            _state = {"status": "failed", "url": None, "started_at": None, "error": "tmeet is unavailable"}
            return dict(_state)
        from meeting_operations import audit
        from flask_login import current_user
        _state = {"status": "starting", "url": None,
                  "started_at": datetime.now(timezone.utc).isoformat(), "error": None}
        threading.Thread(target=_reader, args=(_process, __import__("flask").current_app._get_current_object(), staged), daemon=True).start()
        audit("oauth_start", "发起腾讯会议 OAuth 授权", current_user)
        return dict(_state)


def status():
    with _lock:
        if _state["status"] in {"idle", "authenticated", "error", "failed"}:
            if _state["status"] == "idle":
                _restore_cli_state()
            checked = check_cli()
            if _state["status"] == "failed" and checked.get("status") != "authenticated":
                return dict(_state)
            _state.update(checked, url=None, error=None if checked.get("status") == "authenticated" else _state.get("error"))
            if checked.get("status") == "authenticated":
                sync_auth_ok(True)
                try:
                    from meeting_auth_monitor import clear_alert_state
                    clear_alert_state()
                except Exception:
                    pass
        started_at = _state.get("started_at")
        if _state["status"] in {"starting", "awaiting_authorization"} and started_at:
            try:
                age = (datetime.now(timezone.utc) - datetime.fromisoformat(started_at)).total_seconds()
            except (TypeError, ValueError):
                age = 0
            if age > _AUTH_TIMEOUT_SECONDS:
                if _process and _process.poll() is None:
                    try:
                        _process.terminate()
                    except OSError:
                        pass
                _state.update(status="failed", url=None, error="授权链接已过期，请重新生成。")
        return dict(_state)


@contextmanager
def _cli_token_lock():
    try:
        import fcntl
        lock_path = _config_dir() / "token.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with lock_path.open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            yield
    except (ImportError, OSError):
        yield


def check_cli(executable=None, *, environment=None):
    with _cli_token_lock():
        try:
            result = subprocess.run([executable or os.environ.get("TMEET_BIN", "tmeet"), "auth", "status"],
                                    capture_output=True, text=True, encoding="utf-8", timeout=15, env=environment)
        except (OSError, subprocess.TimeoutExpired):
            return {"status": "error", "account": None}
    lines = [line.strip() for line in (result.stdout or "").splitlines()]
    account = next((line.partition(":")[2].strip()[:80] for line in lines
                    if line.startswith("UserName:")), None)
    if result.returncode == 0 and "Logged in" in lines and any(
            line.startswith("RefreshToken: valid") for line in lines):
        return {"status": "authenticated" if account else "error", "account": account}
    if result.returncode == 0 and any(line.startswith(("Not logged in", "Session has expired",
                                                        "RefreshToken: expired")) for line in lines):
        return {"status": "idle", "account": None}
    return {"status": "error", "account": None}


def _check_auth(executable):
    return check_cli(executable)["status"] == "authenticated"


def _config_dir():
    return Path(os.environ.get("TMEET_CLI_CONFIG_DIR", str(Path.home() / ".tmeet")))


def _staged_environment(staged):
    return dict(os.environ, TMEET_CLI_CONFIG_DIR=str(staged / 'config'),
                TMEET_CLI_DATA_DIR=str(staged / 'data'))


def _activate_staged_account(staged):
    import fcntl

    config, data = _config_dir(), _state_dir()
    new_config = staged / 'config/config.json'
    account = json.loads(new_config.read_text(encoding='utf-8')).get('active_open_id', '')
    if not re.fullmatch(r'cli_[a-zA-Z0-9_-]{1,100}', account):
        raise ValueError('Invalid Tencent Meeting account ID')
    new_token = staged / 'data' / (account + '.enc')
    if not new_token.is_file():
        raise ValueError('Tencent Meeting token was not saved')
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (config / 'token.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for source, target in (
            (staged / 'config/.machine_id', config / '.machine_id'),
            (staged / 'data/master.key', data / 'master.key'),
        ):
            if not target.exists() and source.is_file():
                source.replace(target)
            elif target.exists() and source.is_file() and source.read_bytes() != target.read_bytes():
                raise RuntimeError('Tencent Meeting credential storage changed')
        new_token.replace(data / new_token.name)
        new_config.replace(config / 'config.json')


def _state_dir():
    return Path(os.environ.get("TMEET_CLI_DATA_DIR", str(Path.home() / ".local" / "share" / "tmeet")))


_last_cli_archive_fingerprint: dict[tuple[str, str], str] = {}


def _cli_state_fingerprint(root: Path, config: Path) -> str:
    entries = []
    for prefix, base, skip_symlinks in (("data", root, False), ("config", config, True)):
        if not base.exists():
            continue
        files = []
        for item in base.rglob("*"):
            if not item.is_file():
                continue
            if skip_symlinks and item.is_symlink():
                continue
            st = item.stat()
            if st.st_size > 2 * 1024 * 1024:
                continue
            files.append((item, st))
        files.sort(key=lambda pair: pair[0].relative_to(base).as_posix())
        for item, st in files:
            digest = hashlib.sha256(item.read_bytes()).hexdigest()
            entries.append((f"{prefix}/{item.relative_to(base).as_posix()}", st.st_mtime_ns, st.st_size, digest))
    return hashlib.sha256(json.dumps(entries, separators=(",", ":")).encode("utf-8")).hexdigest()


def _archive_cli_state():
    from models import MeetingSettings, db, encrypt_secret
    root = _state_dir()
    if not root.exists():
        return
    config = Path(os.environ.get("TMEET_CLI_CONFIG_DIR", str(Path.home() / ".tmeet")))
    cache_key = (str(root), str(config))
    fingerprint = _cli_state_fingerprint(root, config)
    settings = db.session.get(MeetingSettings, 1)
    if (
        settings is not None
        and settings.encrypted_cli_config
        and settings.auth_ok is True
        and _last_cli_archive_fingerprint.get(cache_key) == fingerprint
    ):
        return
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for item in root.rglob("*"):
            if item.is_file() and item.stat().st_size <= 2 * 1024 * 1024:
                archive.add(item, arcname="data/" + str(item.relative_to(root)))
        for item in config.rglob("*"):
            if item.is_file() and not item.is_symlink() and item.stat().st_size <= 2 * 1024 * 1024:
                archive.add(item, arcname="config/" + str(item.relative_to(config)))
    settings = settings or MeetingSettings(id=1)
    settings.encrypted_cli_config = encrypt_secret(base64.b64encode(buf.getvalue()).decode())
    settings.auth_ok = True
    settings.worker_seen_at = datetime.utcnow()
    db.session.add(settings)
    db.session.commit()
    _last_cli_archive_fingerprint[cache_key] = fingerprint
    try:
        from meeting_auth_monitor import clear_alert_state
        clear_alert_state()
    except Exception:
        pass


def _restore_cli_state():
    from models import MeetingSettings, db, decrypt_secret
    # Existing local state may contain a newer refreshed token. Restore only on cold start.
    config_root = Path(os.environ.get("TMEET_CLI_CONFIG_DIR", str(Path.home() / ".tmeet")))
    if any(item.is_file() and not item.is_symlink() and item.name.endswith(".json") for item in config_root.rglob("*")):
        return
    settings = db.session.get(MeetingSettings, 1)
    payload = decrypt_secret(settings.encrypted_cli_config) if settings else ""
    if not payload:
        return
    roots = {"data": _state_dir(), "config": config_root}
    _last_cli_archive_fingerprint.pop((str(roots["data"]), str(config_root)), None)
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(payload)), mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if not parts or parts[0] not in roots or not member.isfile() or member.size > 2 * 1024 * 1024:
                raise ValueError("invalid CLI archive entry")
            root = roots[parts[0]].resolve()
            target = root.joinpath(*parts[1:]).resolve()
            if root not in target.parents:
                raise ValueError("invalid CLI archive path")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with archive.extractfile(member) as source:
                target.write_bytes(source.read())
            target.chmod(0o600)


def sync_auth_ok(authenticated: bool) -> bool:
    """Keep MeetingSettings.auth_ok aligned with live OAuth status when DB context is active."""
    try:
        from flask import has_app_context
        if not has_app_context():
            return False
        from models import MeetingSettings, db
        settings = db.session.get(MeetingSettings, 1)
        if settings is None:
            settings = MeetingSettings(id=1, auth_ok=bool(authenticated))
            if authenticated:
                settings.worker_seen_at = datetime.utcnow()
            db.session.add(settings)
            db.session.commit()
            return True
        changed = bool(settings.auth_ok) != bool(authenticated) or settings.auth_ok is None
        if changed:
            settings.auth_ok = bool(authenticated)
            if authenticated:
                settings.worker_seen_at = datetime.utcnow()
            db.session.commit()
        return changed
    except Exception:
        try:
            from models import db
            db.session.rollback()
        except Exception:
            pass
        return False


def maybe_keepalive(executable=None) -> bool:
    """Issue a lightweight read-only CLI call so OAuth refresh tokens stay active during quiet periods."""
    with _cli_token_lock():
        now = datetime.now(timezone.utc)
        start = now.isoformat()
        end = (now + timedelta(hours=1)).isoformat()
        try:
            res = subprocess.run(
                [executable or os.environ.get("TMEET_BIN", "tmeet"), "meeting", "list",
                 "--start", start, "--end", end, "--page-size", "1", "--format", "json"],
                capture_output=True, text=True, encoding="utf-8", timeout=15,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        if res.returncode == 0:
            try:
                _archive_cli_state()
            except Exception:
                pass
            return True
        return False


_scoped_states: dict[tuple[str, int], dict] = {}
_scoped_procs: dict[tuple[str, int], subprocess.Popen] = {}


def _scope_root() -> Path:
    configured = os.environ.get("MEETING_SCOPES_DIR", "").strip()
    if configured:
        return Path(configured)
    cloud_root = Path("/var/lib/meeting-site")
    if cloud_root.is_dir() and os.access(cloud_root, os.W_OK):
        return cloud_root / "tmeet-scopes"
    return Path(__file__).resolve().parent / "instance" / "tmeet-scopes"


def scope_dirs(scope_type: str, scope_id: int) -> tuple[Path, Path]:
    if scope_type not in {"team", "user"} or int(scope_id) <= 0:
        raise ValueError("Invalid meeting credential scope")
    base = _scope_root() / f"{scope_type}-{int(scope_id)}"
    cfg = base / "config"
    data = base / "data"
    cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    return cfg, data


def credential_dirs(credential_id: int) -> tuple[Path, Path]:
    if int(credential_id) <= 0:
        raise ValueError("Invalid meeting credential ID")
    base = _scope_root() / f"cred-{int(credential_id)}"
    cfg = base / "config"
    data = base / "data"
    cfg.mkdir(parents=True, exist_ok=True, mode=0o700)
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    return cfg, data


def scope_env(scope_type: str, scope_id: int) -> dict[str, str]:
    cfg, data = scope_dirs(scope_type, scope_id)
    return dict(os.environ, TMEET_CLI_CONFIG_DIR=str(cfg), TMEET_CLI_DATA_DIR=str(data))


def credential_env(credential_id: int) -> dict[str, str]:
    cfg, data = credential_dirs(credential_id)
    return dict(os.environ, TMEET_CLI_CONFIG_DIR=str(cfg), TMEET_CLI_DATA_DIR=str(data))


def _active_open_id(config):
    try:
        value = json.loads(config).get("active_open_id", "")
    except (TypeError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and re.fullmatch(r"cli_[a-zA-Z0-9_-]{1,100}", value) else None


def _archived_open_id(credential):
    payload = credential.cli_config
    if not payload:
        return None
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(payload)), mode="r:gz") as archive:
        try:
            entry = archive.getmember("config/config.json")
        except KeyError:
            return None
        if not entry.isfile() or entry.size > 2 * 1024 * 1024:
            return None
        with archive.extractfile(entry) as source:
            return _active_open_id(source.read())


class ScopedAccountConflict(ValueError):
    pass


def _lock_account_binding():
    from models import db
    if db.engine.dialect.name == "postgresql":
        from sqlalchemy import text
        db.session.execute(text("SELECT pg_advisory_xact_lock(9127342)"))


def _assert_platform_account_available(staged):
    from models import MeetingCredential
    from sqlalchemy import or_

    open_id = _active_open_id((staged / "config/config.json").read_bytes())
    if not open_id:
        raise ScopedAccountConflict("无法核对腾讯会议账号身份，请重新授权。")
    _lock_account_binding()
    credentials = MeetingCredential.query.filter(
        or_(MeetingCredential.encrypted_cli_config.isnot(None), MeetingCredential.open_id.isnot(None))
    )
    if any((c.open_id == open_id or (c.encrypted_cli_config and _archived_open_id(c) == open_id)) for c in credentials):
        raise ScopedAccountConflict("此账号已绑定团队或个人，请选择平台专用账号。")


def _resolve_target_credential(scope_type: str, scope_id: int, credential_id: int | None = None, *, create_new: bool = False):
    from models import MeetingCredential
    if credential_id is not None:
        return MeetingCredential.query.filter_by(
            id=int(credential_id), scope_type=scope_type, scope_id=int(scope_id)
        ).first()
    if create_new:
        return None
    return (
        MeetingCredential.query.filter_by(scope_type=scope_type, scope_id=int(scope_id))
        .order_by(MeetingCredential.is_default.desc(), MeetingCredential.id.asc())
        .first()
    )


def _archive_scope_cli_state(
    scope_type: str,
    scope_id: int,
    account: str | None = None,
    *,
    source_dirs=None,
    credential_id: int | None = None,
    create_new: bool = False,
    actor_id: int | None = None,
):
    from models import MeetingBooking, MeetingCredential, Team, db
    from sqlalchemy import or_

    _lock_account_binding()
    if actor_id is not None:
        from models import User
        from meeting_scope import can_manage_team
        actor = User.query.populate_existing().filter_by(id=actor_id).with_for_update().first()
        if not actor or not actor.is_active or (
            scope_type == "user" and (actor.id != scope_id or not actor.is_independent_user)
        ) or (scope_type == "team" and not can_manage_team(actor, db.session.get(Team, scope_id))):
            raise ScopedAccountConflict("账号归属已变化，请在个人中心或当前团队重新确认授权。")
    if scope_type == "team" and not Team.query.filter_by(id=scope_id, status="active").with_for_update().first():
        raise ScopedAccountConflict("目标团队已停用。")
    cred = _resolve_target_credential(scope_type, scope_id, credential_id=credential_id, create_new=create_new)
    if credential_id is not None and cred is None:
        raise ScopedAccountConflict("未找到目标腾讯会议账号配置。")
    if source_dirs is not None:
        cfg, data = source_dirs
    elif cred is not None and cred.id and (credential_dirs(cred.id)[0] / "config.json").is_file():
        cfg, data = credential_dirs(cred.id)
    else:
        cfg, data = scope_dirs(scope_type, scope_id)
    config_file = cfg / "config.json"
    open_id = _active_open_id(config_file.read_bytes()) if config_file.is_file() else None
    if not open_id or not (data / (open_id + ".enc")).is_file():
        raise ScopedAccountConflict("无法核对腾讯会议账号身份，请重新扫码授权。")
    existing_open_id = None
    if cred is not None:
        existing_open_id = cred.open_id or (_archived_open_id(cred) if cred.encrypted_cli_config else None)
    if cred and existing_open_id and existing_open_id != open_id:
        if MeetingBooking.query.filter_by(credential_id=cred.id).first():
            raise ScopedAccountConflict("当前账号已有会议记录，请使用原腾讯会议账号重新授权，或点击新增账号。")
    global_config = _config_dir() / "config.json"
    if global_config.is_file() and _active_open_id(global_config.read_bytes()) == open_id:
        raise ScopedAccountConflict("此腾讯会议账号已用于平台，请使用团队或个人独立账号。")
    others = MeetingCredential.query.filter(
        or_(MeetingCredential.encrypted_cli_config.isnot(None), MeetingCredential.open_id.isnot(None))
    )
    if cred:
        others = others.filter(MeetingCredential.id != cred.id)
    if any((other.open_id == open_id or (not other.open_id and other.encrypted_cli_config and _archived_open_id(other) == open_id)) for other in others):
        raise ScopedAccountConflict("该账号已有绑定。请原持有人打开「个人中心 → 处理个人绑定或转入团队」，或由系统管理员在「会议总览 → 腾讯会议账号绑定与解绑」核对。")
    payload = _pack_scoped_cli(cfg, data, open_id)
    if cred is None:
        has_default = MeetingCredential.query.filter_by(
            scope_type=scope_type, scope_id=int(scope_id), is_default=True, is_enabled=True
        ).first() is not None
        cred = MeetingCredential(
            scope_type=scope_type,
            scope_id=int(scope_id),
            is_default=not has_default,
            is_enabled=True,
        )
        db.session.add(cred)
    now = datetime.utcnow()
    cred.provider_mode = "tmeet_oauth"
    cred.set_cli_config(payload)
    cred.open_id = open_id
    cred.auth_status = "authenticated"
    cred.is_enabled = True
    if account:
        cred.account_label = account[:120]
    cred.last_error_code = None
    cred.last_error_message = None
    cred.consecutive_failures = 0
    cred.rate_limited_until = None
    cred.last_checked_at = now
    cred.last_success_at = now
    db.session.commit()
    return cred


def _pack_scoped_cli(cfg, data, open_id):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for root, name in ((cfg, "config"), (data, "data")):
            for item in root.rglob("*"):
                if item.suffix == ".enc" and item.name != open_id + ".enc":
                    continue
                if item.is_file() and not item.is_symlink() and item.stat().st_size <= 2 * 1024 * 1024:
                    archive.add(item, arcname=name + "/" + item.relative_to(root).as_posix())
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _restore_scope_cli_state(scope_type: str, scope_id: int, *, force=False, credential_id: int | None = None) -> None:
    cred = _resolve_target_credential(scope_type, scope_id, credential_id=credential_id)
    if cred is not None and cred.id:
        cfg, data = credential_dirs(cred.id)
    else:
        cfg, data = scope_dirs(scope_type, scope_id)
    payload = cred.cli_config if cred else ""
    if not payload:
        return
    current = cfg / "config.json"
    if not force and current.is_file():
        current_open_id = _active_open_id(current.read_bytes())
        expected_open_id = cred.open_id or _archived_open_id(cred)
        if current_open_id and current_open_id == expected_open_id and (data / (current_open_id + ".enc")).is_file():
            return
    roots = {"data": data, "config": cfg}
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(payload)), mode="r:gz") as archive:
        for member in archive.getmembers():
            parts = Path(member.name).parts
            if not parts or parts[0] not in roots or not member.isfile() or member.size > 2 * 1024 * 1024:
                raise ValueError("invalid scoped CLI archive entry")
            root = roots[parts[0]].resolve()
            target = root.joinpath(*parts[1:]).resolve()
            if root not in target.parents:
                raise ValueError("invalid scoped CLI archive path")
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with archive.extractfile(member) as source:
                target.write_bytes(source.read())
            target.chmod(0o600)


def check_credential_cli(credential, executable=None) -> dict:
    if not credential or credential.provider_mode != "tmeet_oauth":
        return {"status": "idle", "account": None}
    _restore_scope_cli_state(credential.scope_type, credential.scope_id, credential_id=credential.id)
    return check_cli(executable, environment=credential_env(credential.id))


def _scope_state_key(scope_type: str, scope_id: int, credential_id: int | None = None, create_new: bool = False) -> tuple[str, int, int]:
    return (scope_type, int(scope_id), int(credential_id) if credential_id else (-1 if create_new else 0))


def _scoped_reader(
    proc,
    app,
    scope_info: tuple[str, int],
    state_key: tuple[str, int, int],
    env: dict[str, str],
    stage,
    credential_id: int | None = None,
    create_new: bool = False,
    actor_id: int | None = None,
):
    deadline = threading.Timer(_AUTH_TIMEOUT_SECONDS, proc.kill)
    deadline.daemon = True
    deadline.start()
    try:
        for line in iter(proc.stdout.readline, ""):
            match = _URL.search(line or "")
            url = match.group(0).rstrip(".,)") if match else ""
            host = urlsplit(url).hostname
            if host == "meeting.tencent.com" or (host and host.endswith(".meeting.tencent.com")):
                with _lock:
                    if _scoped_procs.get(state_key) is not proc:
                        return
                    state = _scoped_states.setdefault(state_key, {})
                    state["url"] = url
                    state["status"] = "awaiting_authorization"
        code = proc.wait(timeout=5)
        executable = os.environ.get("TMEET_BIN", "tmeet")
        auth = check_cli(executable, environment=env) if code == 0 else {}
        authenticated = auth.get("status") == "authenticated"
        with _lock:
            if _scoped_procs.get(state_key) is not proc:
                return
            if authenticated:
                with app.app_context():
                    staged = Path(stage.name)
                    cred = _archive_scope_cli_state(
                        *scope_info,
                        auth.get("account"),
                        source_dirs=(staged / "config", staged / "data"),
                        credential_id=credential_id,
                        create_new=create_new,
                        actor_id=actor_id,
                    )
                    _restore_scope_cli_state(*scope_info, force=True, credential_id=cred.id)
                    saved_cred_id = cred.id
                _scoped_states[state_key] = {
                    "status": "authenticated",
                    "url": None,
                    "error": None,
                    "account": auth.get("account"),
                    "credential_id": saved_cred_id,
                }
            else:
                _scoped_states[state_key] = {
                    "status": "failed",
                    "url": None,
                    "error": "授权链接已过期或授权已取消，请重新生成。" if code != 0 else "未检测到有效的腾讯会议登录。",
                }
    except Exception as exc:
        with _lock:
            if _scoped_procs.get(state_key) is not proc:
                return
            _scoped_states[state_key] = {
                "status": "failed",
                "failed_at": datetime.utcnow().isoformat(),
                "url": None,
                "error": str(exc) if isinstance(exc, ScopedAccountConflict) else "授权处理失败，请重新生成授权链接。",
            }
    finally:
        deadline.cancel()
        stage.cleanup()


def start_for_scope(scope_type: str, scope_id: int, *, reauthorize: bool = False, credential_id: int | None = None, create_new: bool = False) -> dict:
    from flask import current_app, has_request_context
    from flask_login import current_user
    actor_id = current_user.id if has_request_context() and current_user.is_authenticated else None

    scope_info = (scope_type, int(scope_id))
    state_key = _scope_state_key(scope_type, scope_id, credential_id=credential_id, create_new=create_new)
    cred = _resolve_target_credential(scope_type, scope_id, credential_id=credential_id, create_new=create_new)
    if credential_id is not None and cred is None:
        return {"status": "failed", "url": None, "started_at": None, "error": "未找到目标腾讯会议账号。"}
    if not cred and not create_new:
        from meeting_binding import previously_detached
        if previously_detached(*scope_info):
            reauthorize = True
    env = credential_env(cred.id) if cred and cred.id else scope_env(*scope_info)
    with _lock:
        current = _scoped_states.get(state_key)
        proc = _scoped_procs.get(state_key)
        if current and current.get("status") in {"starting", "awaiting_authorization"} and proc and proc.poll() is None:
            return dict(current)
        if not create_new:
            _restore_scope_cli_state(*scope_info, credential_id=cred.id if cred else None)
        executable = os.environ.get("TMEET_BIN", "tmeet")
        if not reauthorize and not create_new:
            checked = check_cli(executable, environment=env)
            if checked.get("status") == "authenticated":
                archived = _archive_scope_cli_state(*scope_info, checked.get("account"), credential_id=cred.id if cred else None, actor_id=actor_id)
                state = {"status": "authenticated", "url": None, "started_at": None, "error": None, "account": checked.get("account"), "credential_id": archived.id}
                _scoped_states[state_key] = state
                return dict(state)
        stage_parent = credential_dirs(cred.id)[0].parent if cred and cred.id else scope_dirs(*scope_info)[0].parent
        stage = tempfile.TemporaryDirectory(prefix="oauth-", dir=stage_parent)
        staged = Path(stage.name)
        (staged / "config").mkdir(mode=0o700)
        (staged / "data").mkdir(mode=0o700)
        env = _staged_environment(staged)
        try:
            proc = subprocess.Popen(
                [executable, "auth", "login", "--no-browser"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                bufsize=1,
                shell=False,
                env=env,
            )
        except OSError:
            stage.cleanup()
            state = {"status": "failed", "url": None, "started_at": None, "error": "tmeet 暂不可用，请核对服务器环境或改用 API 密钥模式。"}
            _scoped_states[state_key] = state
            return dict(state)
        _scoped_procs[state_key] = proc
        state = {
            "status": "starting",
            "url": None,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "error": None,
        }
        _scoped_states[state_key] = state
        threading.Thread(
            target=_scoped_reader,
            args=(proc, current_app._get_current_object(), scope_info, state_key, env, stage, cred.id if cred else None, create_new, actor_id),
            daemon=True,
        ).start()
        return dict(state)


def status_for_scope(scope_type: str, scope_id: int, *, credential_id: int | None = None, create_new: bool = False) -> dict:
    from models import db

    scope_info = (scope_type, int(scope_id))
    state_key = _scope_state_key(scope_type, scope_id, credential_id=credential_id, create_new=create_new)
    cred = _resolve_target_credential(scope_type, scope_id, credential_id=credential_id, create_new=create_new)
    if not cred and not create_new:
        from meeting_binding import previously_detached
        if previously_detached(*scope_info):
            with _lock:
                prior = _scoped_states.get(state_key, {})
                if prior.get("status") in {"starting", "awaiting_authorization", "failed"}:
                    return dict(prior)
            return {"status": "idle", "account": None, "url": None}
    env = credential_env(cred.id) if cred and cred.id else scope_env(*scope_info)
    with _lock:
        state = _scoped_states.setdefault(state_key, {"status": "idle", "url": None, "started_at": None, "error": None})
        if state["status"] in {"idle", "authenticated", "error", "failed", "expired"}:
            if create_new:
                return dict(state)
            if cred and ((state.get("credential_id") and state["credential_id"] != cred.id)
                         or (state.get("failed_at") and cred.created_at.isoformat() > state["failed_at"])):
                state.clear()
                state.update(status="idle", url=None, error=None)
            if state["status"] == "idle":
                _restore_scope_cli_state(*scope_info, credential_id=cred.id if cred else None)
            checked = check_cli(environment=env)
            if state["status"] == "failed":
                return dict(state)
            state.update(checked, url=None, error=None if checked.get("status") == "authenticated" else state.get("error"))
            if cred and cred.provider_mode == "tmeet_oauth":
                state["credential_id"] = cred.id
                if checked.get("status") == "authenticated":
                    cred.auth_status = "authenticated"
                    cred.account_label = checked.get("account") or cred.account_label
                    cred.last_error_code = None
                    cred.last_error_message = None
                    cred.last_checked_at = datetime.utcnow()
                    db.session.commit()
                elif checked.get("status") == "idle" and cred.encrypted_cli_config:
                    state["status"] = "expired"
                    state["error"] = "腾讯会议授权已失效，请重新扫码。"
                    cred.auth_status = "expired"
                    cred.last_error_code = "AUTH_EXPIRED"
                    cred.last_error_message = "腾讯会议授权已失效，请重新扫码。"
                    cred.last_error_at = datetime.utcnow()
                    cred.last_checked_at = datetime.utcnow()
                    db.session.commit()
        return dict(state)
