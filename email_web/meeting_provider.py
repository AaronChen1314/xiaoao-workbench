"""Adapter for the observed official tmeet v1.0.18 response format.

Stock CLI retries create internally. Production create remains gated until a
verified single-attempt CLI or upstream idempotency contract is available.
"""
from __future__ import annotations
import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from urllib.parse import urlparse

class MeetingProviderError(Exception):
    def __init__(self, code, message, *, remote_unknown=False):
        super().__init__(message)
        self.code, self.remote_unknown = code, remote_unknown

def utc_iso(value):
    # Existing project stores naive UTC; CLI requires an explicit UTC offset.
    return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value).astimezone(timezone.utc).isoformat()

def _parse(payload):
    try:
        data = json.loads(payload)
    except (TypeError, ValueError) as exc:
        raise MeetingProviderError('CLI_ERROR', 'tmeet returned invalid JSON') from exc
    if not isinstance(data, dict):
        raise MeetingProviderError('CLI_ERROR', 'tmeet returned an unexpected payload')
    if data.get('message') != 'success' or not isinstance(data.get('data', {}), dict):
        raise MeetingProviderError('PROVIDER_REJECTED', 'tmeet did not report success')
    return data

class TencentMeetingProvider:
    def __init__(self, executable=None, timeout=None, env=None):
        self.executable = executable or os.environ.get('TMEET_BIN', 'tmeet')
        try:
            timeout = float(timeout if timeout is not None else os.environ.get('TMEET_CLI_TIMEOUT_SECONDS', '15'))
        except (TypeError, ValueError):
            timeout = 15
        self.timeout = max(5, min(timeout, 20))
        self.env = env

    def _execute(self, *args):
        # Drain both pipes concurrently with a strict memory limit. Never log CLI output.
        try:
            proc = subprocess.Popen([self.executable, *args, '--format', 'json'],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, shell=False, env=self.env)
        except OSError as exc:
            raise MeetingProviderError('CLI_UNAVAILABLE', '腾讯会议 CLI 暂不可用') from exc
        output, overflow = [bytearray(), bytearray()], threading.Event()
        def drain(pipe, slot):
            while True:
                chunk = pipe.read(4096)
                if not chunk: break
                if len(output[slot])+len(chunk)>256*1024:
                    overflow.set(); proc.kill(); break
                output[slot].extend(chunk)
            pipe.close()
        threads=[threading.Thread(target=drain,args=(pipe,i),daemon=True) for i,pipe in enumerate((proc.stdout,proc.stderr))]
        for thread in threads: thread.start()
        try: proc.wait(timeout=self.timeout)
        except subprocess.TimeoutExpired as exc:
            proc.kill();proc.wait()
            for thread in threads: thread.join(timeout=1)
            raise MeetingProviderError('TIMEOUT', '腾讯会议响应超时，结果需核实') from exc
        for thread in threads: thread.join(timeout=1)
        if overflow.is_set(): raise MeetingProviderError('OUTPUT_LIMIT', '腾讯会议响应超出安全大小')
        return subprocess.CompletedProcess(proc.args,proc.returncode,output[0].decode('utf-8',errors='replace'),output[1].decode('utf-8',errors='replace'))

    def _run(self, *args):
        result = self._execute(*args)
        if result.returncode:
            # Text errors are not an authoritative proof of remote rejection.
            # Retain only an allowlisted numeric provider code, never raw token-bearing output.
            code = 'CLI_ERROR'
            message = '腾讯会议未返回成功结果'
            try:
                root = json.loads(result.stdout)
                raw = root.get('code', root.get('error_code'))
                if isinstance(raw, (str, int)) and str(raw).isdigit() and len(str(raw)) <= 10:
                    code = 'TENCENT_' + str(raw)
                err_hint = ' '.join(str(root.get(k) or '') for k in ('error', 'message', 'msg', 'error_msg')).lower()
                if str(raw) == '429' or any(tok in err_hint for tok in ('429', 'rate_limit', 'rate limit', 'too many requests', '频率')):
                    code = 'RATE_LIMITED'
                    message = '腾讯会议请求过于频繁，系统已自动限流退避'
                elif any(tok in err_hint for tok in ('not logged in', 'session has expired', 'refreshtoken: expired', 'unauthorized', 'invalid token')):
                    code = 'AUTH_EXPIRED'
                    message = '腾讯会议账号授权已失效，请重新扫码授权'
            except (ValueError, AttributeError):
                pass
            if code == 'CLI_ERROR':
                combined = ((result.stdout or '') + ' ' + (result.stderr or '')).lower()
                if '429' in combined or 'too many requests' in combined or 'rate limit' in combined:
                    code = 'RATE_LIMITED'
                    message = '腾讯会议请求过于频繁，系统已自动限流退避'
                elif any(tok in combined for tok in ('not logged in', 'session has expired', 'refreshtoken: expired')):
                    code = 'AUTH_EXPIRED'
                    message = '腾讯会议账号授权已失效，请重新扫码授权'
            raise MeetingProviderError(code, message)
        return _parse(result.stdout)

    @staticmethod
    def _info(data):
        values = data.get('data', {}).get('meeting_info_list', [])
        if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], dict):
            raise MeetingProviderError('CLI_ERROR', 'meeting response is not a single meeting')
        info = {k: values[0].get(k) for k in ('meeting_id', 'meeting_code', 'join_url', 'start_time', 'end_time')}
        if not all(info.values()):
            raise MeetingProviderError('CLI_ERROR', 'meeting response is incomplete')
        link = urlparse(str(info['join_url']))
        if (link.scheme != 'https' or link.username or link.password or not link.hostname
                or not (link.hostname == 'meeting.tencent.com' or link.hostname.endswith('.meeting.tencent.com'))):
            raise MeetingProviderError('CLI_ERROR', 'Untrusted meeting link')
        for k in ('start_time', 'end_time'):
            try:
                if datetime.fromisoformat(str(info[k]).replace('Z', '+00:00')).tzinfo is None:
                    raise ValueError('missing timezone')
            except (ValueError, TypeError) as exc:
                raise MeetingProviderError('CLI_ERROR', 'Invalid meeting timestamps') from exc
        info['subject'] = values[0].get('subject')
        info['status'] = values[0].get('status')
        return info

    def auth_status(self):
        result = self._execute('auth', 'status')
        if result.returncode:
            raise MeetingProviderError('AUTH_ERROR', 'Cannot determine Tencent authorization')
        # Official auth/status.go prints text regardless of --format json.
        lines = result.stdout.splitlines()
        valid = ('Logged in' in lines and
                 any(line.strip().startswith('RefreshToken: valid') for line in lines))
        return {'authenticated': valid}

    @staticmethod
    def _invitee_args(invitees=None):
        if not invitees or os.environ.get("TMEET_INVITEES_ENABLED", "false").lower() != "true":
            return []
        values = [str(value).strip() for value in invitees if str(value).strip()]
        if len(values) > 100 or any("," in value or len(value) > 255 for value in values):
            raise MeetingProviderError("INVALID_INVITEES", "腾讯会议邀请人 OpenID 无效")
        return ["--invitees", ",".join(values)]

    def create_meeting(self, title, start_time, end_time, invitees=None):
        if os.environ.get('TMEET_CREATE_RETRY_SAFE', 'false').lower() != 'true':
            raise MeetingProviderError('CREATE_SAFETY_BLOCKED', 'CLI create retry safety has not been verified')
        try:
            args = ['meeting', 'create', '--subject', title,
                    '--start', utc_iso(start_time), '--end', utc_iso(end_time)]
            args.extend(self._invitee_args(invitees))
            return self._info(self._run(*args))
        except MeetingProviderError as exc:
            if exc.code == 'CLI_UNAVAILABLE':
                raise
            raise MeetingProviderError(exc.code, '腾讯会议创建结果待核实，请勿重复预约；管理员需检查远端状态', remote_unknown=True) from exc

    def get_meeting(self, meeting_id):
        return self._info(self._run('meeting', 'get', '--meeting-id', str(meeting_id)))

    def list_meetings(self, start_time, end_time):
        meetings, token, seen = [], '', set()
        for _ in range(100):
            args = ['meeting', 'list', '--start', utc_iso(start_time), '--end', utc_iso(end_time), '--page-size', '20']
            if token:
                args += ['--page-token', token]
            root = self._run(*args).get('data', {})
            items = root.get('meeting_info_list', [])
            if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                raise MeetingProviderError('CLI_ERROR', 'Invalid meeting list')
            meetings.extend(items)
            # Pagination shape must be verified against the official live list.
            token = root.get('next_page_token')
            if not token and len(items) < 20:
                return meetings
            if not token or token in seen:
                break
            seen.add(token)
        raise MeetingProviderError('CLI_ERROR', 'Meeting list pagination was incomplete')

    def update_meeting(self, meeting_id, title, start_time, end_time, invitees=None):
        try:
            args = ['meeting', 'update', '--meeting-id', str(meeting_id), '--subject', title,
                    '--start', utc_iso(start_time), '--end', utc_iso(end_time)]
            invitee_args = self._invitee_args(invitees)
            if invitee_args:
                args.extend(invitee_args + ['--invitees-type', 'replace'])
            return self._run(*args)
        except MeetingProviderError as exc:
            raise MeetingProviderError(exc.code, '修改结果待核实，请勿重复修改', remote_unknown=True) from exc

    def cancel_meeting(self, meeting_id):
        try:
            return self._run('meeting', 'cancel', '--meeting-id', str(meeting_id))
        except MeetingProviderError as exc:
            raise MeetingProviderError(exc.code, 'Tencent cancellation result needs reconciliation', remote_unknown=True) from exc
