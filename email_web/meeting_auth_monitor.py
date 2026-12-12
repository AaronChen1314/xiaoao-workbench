"""Notify the designated contacts once per Tencent Meeting authorization outage."""
from contextlib import contextmanager
from email.message import EmailMessage
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import tempfile
import time

from alerting import alert_config_from_env, send_email_message
from meeting_auth import _restore_cli_state, check_cli, maybe_keepalive, sync_auth_ok


def clear_alert_state():
    location = os.environ.get('MEETING_OAUTH_ALERT_STATE')
    if not location:
        return False
    path = Path(location)
    if not path.exists():
        return False
    try:
        with locked_state(path) as state:
            if not state:
                return False
            notified = state.pop('notified', None)
            failures = state.pop('consecutive_failures', None)
            changed = bool(notified or failures)
            if not state.get('armed'):
                state['armed'] = True
                changed = True
            if changed:
                save_state(path, state)
            return changed
    except Exception:
        return False


@contextmanager
def locked_state(path):
    import fcntl

    with path.with_suffix('.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield json.loads(path.read_text()) if path.exists() else {}


def save_state(path, state):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as handle:
        json.dump(state, handle)
        pending = Path(handle.name)
    pending.replace(path)


def redeem_recovery_code(code):
    location = os.environ.get('MEETING_OAUTH_ALERT_STATE')
    if not location or not isinstance(code, str) or not code.isascii() or len(code) != 22:
        return False
    path = Path(location)
    with locked_state(path) as state:
        if time.time() >= state.get('expires_at', 0) or not hmac.compare_digest(
            hashlib.sha256(code.encode()).hexdigest(), state.get('digest', '')
        ):
            return False
        state.pop('digest', None)
        save_state(path, state)
        return True


def check_and_notify(path, operator_email, admin_email, login_url, *, failure_threshold=1, keepalive=False):
    status = check_cli()['status']
    recovered_by_keepalive = False
    if status == 'idle':
        # Attempt state restore and lightweight keepalive before counting a failure
        # so an expired short-lived access token with a valid refresh token does not trigger false alerts.
        try:
            _restore_cli_state()
        except Exception:
            pass
        if maybe_keepalive():
            rechecked = check_cli()['status']
            if rechecked == 'authenticated':
                status = 'authenticated'
                recovered_by_keepalive = True
            elif rechecked == 'error':
                status = 'error'
    if status == 'error':
        print('Tencent Meeting authorization check inconclusive')
        return
    keepalive_due = False
    with locked_state(path) as state:
        if status == 'authenticated':
            now = time.time()
            last_keepalive = float(state.get('last_keepalive_at') or 0)
            if recovered_by_keepalive or (keepalive and now - last_keepalive >= 6 * 3600):
                keepalive_due = keepalive and not recovered_by_keepalive
                state['last_keepalive_at'] = now
                state['armed'] = True
                state.pop('notified', None)
                state.pop('consecutive_failures', None)
                save_state(path, state)
            elif not state.get('armed') or state.get('notified') or state.get('consecutive_failures'):
                new_state = {'armed': True}
                if last_keepalive:
                    new_state['last_keepalive_at'] = last_keepalive
                save_state(path, new_state)
            sync_auth_ok(True)
            print('Tencent Meeting authorization valid')
            if keepalive_due:
                maybe_keepalive()
            return
        if not state.get('armed'):
            print('Awaiting a healthy baseline before enabling authorization alerts')
            return
        consecutive = int(state.get('consecutive_failures') or 0) + 1
        threshold = max(1, int(failure_threshold))
        if consecutive < threshold:
            state['consecutive_failures'] = consecutive
            save_state(path, state)
            print(f'Tencent Meeting authorization transient check failed ({consecutive}/{threshold})')
            return
        state['consecutive_failures'] = consecutive
        sync_auth_ok(False)
        notified = state.get('notified', [])
        failures = []
        for recipient in dict.fromkeys((operator_email, admin_email)):
            if recipient in notified:
                continue
            config = alert_config_from_env(recipients=(recipient,))
            message = EmailMessage()
            message['From'] = config.smtp_username
            message['To'] = recipient
            message['Subject'] = '腾讯会议授权已失效，请重新授权'
            body = (
                '腾讯会议工作台的授权已失效。请登录工作台，打开「账号授权与管理」，'
                '点击「更换账号 / 重新授权」，在腾讯会议授权页扫码。\n\n'
                f'工作台：{login_url}\n'
            )
            if recipient == operator_email:
                code = secrets.token_urlsafe(16)
                state.update(digest=hashlib.sha256(code.encode()).hexdigest(),
                             expires_at=time.time() + 7 * 86400)
                save_state(path, state)
                body += f'请先在工作台输入一次性恢复码：{code}（7 天有效）。\n'
            message.set_content(body)
            try:
                send_email_message(message, config)
            except Exception:
                failures.append(recipient)
                continue
            notified.append(recipient)
            state['notified'] = notified
            save_state(path, state)
        if failures:
            raise RuntimeError('Tencent Meeting authorization alert delivery will retry')
        print('Tencent Meeting authorization alerts accepted by SMTP')


def check_scoped_credentials(*, keepalive=False):
    """Lightweight status/keepalive check for enabled scoped OAuth credentials."""
    from datetime import datetime
    from models import MeetingCredential, db
    from meeting_auth import check_credential_cli, credential_env, _archive_scope_cli_state
    import subprocess
    creds = MeetingCredential.query.filter(
        MeetingCredential.provider_mode == 'tmeet_oauth',
        MeetingCredential.is_enabled.is_(True),
        MeetingCredential.encrypted_cli_config.isnot(None),
    ).order_by(MeetingCredential.id).all()
    results = []
    now = datetime.utcnow()
    for cred in creds:
        checked = check_credential_cli(cred)
        if checked.get('status') == 'idle' and keepalive:
            env = credential_env(cred.id)
            try:
                start = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
                end = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + 3600))
                res = subprocess.run(
                    [os.environ.get('TMEET_BIN', 'tmeet'), 'meeting', 'list',
                     '--start', start, '--end', end, '--page-size', '1', '--format', 'json'],
                    capture_output=True, text=True, encoding='utf-8', timeout=15, env=env,
                )
                if res.returncode == 0:
                    checked = check_credential_cli(cred)
                    if checked.get('status') == 'authenticated':
                        _archive_scope_cli_state(cred.scope_type, cred.scope_id, checked.get('account'), credential_id=cred.id)
            except (OSError, subprocess.TimeoutExpired):
                pass
        if checked.get('status') == 'authenticated':
            cred.auth_status = 'authenticated'
            cred.account_label = checked.get('account') or cred.account_label
            cred.last_error_code = None
            cred.last_error_message = None
            cred.last_checked_at = now
        elif checked.get('status') == 'idle':
            cred.auth_status = 'expired'
            cred.last_error_code = 'AUTH_EXPIRED'
            cred.last_error_message = '腾讯会议授权已失效，请重新扫码。'
            cred.last_error_at = now
            cred.last_checked_at = now
        results.append({'credential_id': cred.id, 'scope_type': cred.scope_type, 'scope_id': cred.scope_id, 'status': cred.auth_status})
    if creds:
        db.session.commit()
    return results


if __name__ == '__main__':
    threshold = int(os.environ.get('MEETING_OAUTH_ALERT_FAILURE_THRESHOLD', '3'))
    state_path = Path(os.environ['MEETING_OAUTH_ALERT_STATE'])
    op_email = os.environ['MEETING_OAUTH_ALERT_OPERATOR_EMAIL']
    adm_email = os.environ['MEETING_OAUTH_ALERT_ADMIN_EMAIL']
    url = os.environ['MEETING_OAUTH_ALERT_LOGIN_URL']
    try:
        from app import app as flask_app
        with flask_app.app_context():
            check_and_notify(state_path, op_email, adm_email, url,
                             failure_threshold=threshold, keepalive=True)
    except ImportError:
        check_and_notify(state_path, op_email, adm_email, url,
                         failure_threshold=threshold, keepalive=True)
