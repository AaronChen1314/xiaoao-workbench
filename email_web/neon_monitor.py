"""Low-frequency DB availability and management-plane quota trend evaluation."""
from __future__ import annotations
import copy
import math
import os
import time
from datetime import datetime, timedelta, timezone
import requests
from sqlalchemy import create_engine, text
from models import normalize_database_url


def parse_time(value):
    return datetime.fromisoformat(value.replace('Z','+00:00')).astimezone(timezone.utc)


def fetch_project_usage():
    key = os.environ.get('NEON_MONITOR_API_KEY','').strip()
    project = os.environ.get('NEON_PROJECT_ID','').strip()
    if not key or not project:
        raise ValueError('NEON_MONITOR_CONFIG_MISSING')
    if not all(c.isalnum() or c=='-' for c in project):
        raise ValueError('NEON_PROJECT_ID_INVALID')
    response = requests.get('https://console.neon.tech/api/v2/projects/'+project,
                            headers={'Authorization':'Bearer '+key,'Accept':'application/json'},
                            timeout=(5,20), allow_redirects=False)
    if response.status_code != 200:
        raise RuntimeError('NEON_MONITOR_HTTP_'+str(response.status_code))
    project = response.json()['project']
    # GET project counters work independently of the paid-only consumption API.
    # Missing fields are an error, never a fabricated zero usage reading.
    required = ('compute_time_seconds','data_transfer_bytes','consumption_period_start','consumption_period_end')
    if any(project.get(k) is None for k in required):
        raise ValueError('NEON_MONITOR_METRICS_UNAVAILABLE')
    values = {k:float(project[k]) for k in required[:2]}
    if any(not math.isfinite(v) or v<0 for v in values.values()):
        raise ValueError('NEON_MONITOR_METRICS_INVALID')
    return {'period_start':project['consumption_period_start'],'period_end':project['consumption_period_end'],
            'compute':values['compute_time_seconds']/3600, 'transfer':values['data_transfer_bytes']/1_000_000_000}


def probe_database(raw_url, attempts=2):
    """Bounded check outside the web process; never imports app/startup workers."""
    engine = create_engine(normalize_database_url(raw_url), pool_pre_ping=False,
                           connect_args={'connect_timeout':10,'options':'-c statement_timeout=5000'})
    try:
        for attempt in range(attempts):
            try:
                with engine.connect() as conn, conn.begin():
                    conn.execute(text('SET TRANSACTION READ ONLY'))
                    # Checks both connectivity and the application's core schema.
                    conn.execute(text('SELECT id FROM users LIMIT 1')).first()
                return True
            except Exception:
                if attempt+1<attempts:
                    time.sleep(20)
        return False
    finally:
        engine.dispose()


def evaluate(previous, usage, available, now, *, compute_limit=100, transfer_limit=5):
    state = copy.deepcopy(previous or {})
    messages = []
    old_available = state.get('database_available')
    if not available and old_available is not False:
        messages.append(('database_down','数据库连接或应用核心表检查连续两次失败，请检查 Neon 额度与服务状态。'))
    elif available and old_available is False:
        messages.append(('database_recovered','数据库可用性检查已恢复。'))
    state['database_available'] = available
    state['checked_at'] = now.isoformat()
    if usage is None:
        state['metrics_failures'] = state.get('metrics_failures',0)+1
        if state['metrics_failures'] in (1,4):
            messages.append(('monitor_unavailable','Neon 额度数据读取失败，趋势监控暂不可用；数据库检查仍独立执行。请检查监控密钥和 API 支持。'))
        return state, messages
    if state.get('metrics_failures',0):
        messages.append(('monitor_recovered','Neon 额度数据读取已恢复，趋势监控继续采样。'))
    state['metrics_failures'] = 0
    start,end = parse_time(usage['period_start']),parse_time(usage['period_end'])
    if not start<=now<end or end<=start:
        raise ValueError('NEON_MONITOR_PERIOD_INVALID')
    if state.get('period_start') != usage['period_start']:
        state.update(period_start=usage['period_start'],samples=[],levels={},trend_sent={})
    samples = [s for s in state.get('samples',[]) if now-timedelta(days=7)<=parse_time(s['at'])<now]
    sample = {'at':now.isoformat(),'compute':usage['compute'],'transfer':usage['transfer']}
    # A reset inside the reported period invalidates old slopes rather than
    # producing negative consumption or a false all-clear.
    if samples and any(sample[k]<samples[-1][k] for k in ('compute','transfer')):
        samples=[]
    samples.append(sample)
    state['samples'] = samples[-32:]
    state['period_end'] = usage['period_end']
    for metric,limit,label,unit in [('compute',compute_limit,'计算额度','CU 小时'),('transfer',transfer_limit,'数据库出站流量','GB')]:
        if not math.isfinite(limit) or limit<=0:
            raise ValueError('NEON_MONITOR_LIMIT_INVALID')
        used=usage[metric];percent=used/limit*100
        if not math.isfinite(used) or used<0:
            raise ValueError('NEON_MONITOR_METRICS_INVALID')
        level=max((v for v in (70,85,95,100) if percent>=v),default=0)
        if level>state.setdefault('levels',{}).get(metric,0):
            messages.append(('quota_'+metric,f'{label}已用 {used:.2f}/{limit:g} {unit}（{percent:.1f}%），达到 {level}% 告警线。'))
            state['levels'][metric]=level
        # Use a measured 24h-7d delta, not month-to-date extrapolation on day 1.
        older=[s for s in samples[:-1] if parse_time(s['at'])<=now-timedelta(hours=24)]
        if older and used<limit:
            baseline=older[-1];elapsed=(now-parse_time(baseline['at'])).total_seconds()
            rate=(used-baseline[metric])/elapsed
            if rate>0:
                seconds_left=(limit-used)/rate
                previous_sent=state.setdefault('trend_sent',{}).get(metric)
                if seconds_left<min((end-now).total_seconds(),7*86400) and (not previous_sent or now-parse_time(previous_sent)>=timedelta(days=1)):
                    messages.append(('trend_'+metric,f'按最近至少24小时的用量趋势，{label}预计约 {seconds_left/86400:.1f} 天后耗尽，早于本周期结束。该预测有数据延迟，仅供提前处理。'))
                    state['trend_sent'][metric]=now.isoformat()
    return state,messages
