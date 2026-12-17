"""Bounded daily forecasts; fixed upstream, durable cache/backoff, no identities."""
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
from pathlib import Path
import tempfile
import threading
from zoneinfo import ZoneInfo

import requests
from shared_io import Lease
from secretary_weather_fetch import fetch_weather
import secretary_amap

_memory = OrderedDict()
_lock = threading.Lock()
_slot = threading.BoundedSemaphore(1)
BACKOFF = (60, 300, 900)
FRESH_SECONDS = 900
MAX_CACHE_SECONDS = 21600
ERROR_CODES = {'WEATHER_RATE_LIMITED','WEATHER_UPSTREAM_HTTP','WEATHER_TIMEOUT','WEATHER_INVALID_DATA',
               'WEATHER_NETWORK','WEATHER_BUSY','WEATHER_BACKOFF','LOCATION_REQUIRED','WEATHER_INTERNAL_ERROR'}
WMO_CODES = frozenset({0,1,2,3,45,48,51,53,55,56,57,61,63,65,66,67,71,73,75,77,80,81,82,85,86,95,96,99})


class ForecastUnavailable(Exception):
    def __init__(self, code, *, final=False, retry_after=None):
        super().__init__(code)
        self.code, self.final, self.retry_after = code, final, retry_after


def _number(value, low, high):
    return type(value) in (int, float) and math.isfinite(value) and low <= value <= high


def validate(raw, today):
    if not isinstance(raw, dict):
        raise ValueError('FORECAST_SHAPE')
    keys = ('time', 'temperature_2m_max', 'temperature_2m_min', 'weather_code')
    if any(not isinstance(raw.get(k), list) or not 2 <= len(raw[k]) <= 14 for k in keys):
        raise ValueError('FORECAST_SHAPE')
    if len({len(raw[k]) for k in keys}) != 1 or len(set(raw['time'])) != len(raw['time']):
        raise ValueError('FORECAST_SHAPE')
    result = []
    for date in (today, today+timedelta(days=1)):
        index = raw['time'].index(date.isoformat())
        high, low, code = (raw[k][index] for k in keys[1:])
        if not _number(high, -100, 65) or not _number(low, -100, 65) or low > high or type(code) is not int or code not in WMO_CODES:
            raise ValueError('FORECAST_VALUES')
        result.append(dict(date=date.isoformat(), high=high, low=low, code=code))
    return {**result[0], 'tomorrow': result[1]}


def _path(key):
    directory = os.environ.get('SECRETARY_WEATHER_CACHE_DIR')
    return Path(directory)/('forecast-'+key+'.json') if directory else None


def _read(key):
    path = _path(key)
    if path:
        try:
            if path.stat().st_size <= 131072:
                value = json.loads(path.read_text())
                if isinstance(value, dict):
                    return value
        except (OSError, ValueError):
            pass
    with _lock:
        return dict(_memory.get(key, {}))


def _save(key, value):
    with _lock:
        _memory[key] = dict(value)
        _memory.move_to_end(key)
        while len(_memory) > 128:
            _memory.popitem(last=False)
    path = _path(key)
    temporary = None
    if path:
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temporary = tempfile.mkstemp(prefix='.forecast-', dir=path.parent)
            with os.fdopen(fd, 'w') as stream:
                json.dump(value, stream, allow_nan=False)
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            entries=[p for p in path.parent.glob('forecast-*.json')
                     if re.fullmatch(r'forecast-[a-f0-9]{64}\.json',p.name) and not p.is_symlink() and p.is_file()]
            for old in sorted(entries,key=lambda p:p.stat().st_mtime)[:-256]:
                if old!=path and old.resolve().parent==path.parent.resolve():old.unlink()
        except (OSError, ValueError):
            pass
        finally:
            if temporary and os.path.exists(temporary):
                os.unlink(temporary)


def _cached(state, today, timestamp):
    at = state.get('fetched_at')
    if not _number(at, 0, timestamp) or timestamp-at > MAX_CACHE_SECONDS:
        return None
    data = state.get('data', {})
    try:
        days = [data, data['tomorrow']]
        if data.get('source') == secretary_amap.SOURCE:
            if not _number(data.get('reported_at'), timestamp-43200, timestamp+900):
                return None
            cast = []
            days += data.get('future', [])[1:3]
            for index, day in enumerate(days):
                if day['date'] != (today+timedelta(days=index)).isoformat():
                    return None
                cast.append({'date':day['date'],
                    'day_temperature':secretary_amap.temperature(day['day_temperature']),
                    'night_temperature':secretary_amap.temperature(day['night_temperature']),
                    'day_description':secretary_amap.safe_label(day['day_description']),
                    'night_description':secretary_amap.safe_label(day['night_description'])})
            return {**cast[0], 'tomorrow':cast[1], 'future':cast[1:], 'source':secretary_amap.SOURCE,
                    'reported_at':data['reported_at'], 'fetched_at':at, 'cache_state':'cached'}
        validated = validate({'time':[d['date'] for d in days],
            'temperature_2m_max':[d['high'] for d in days], 'temperature_2m_min':[d['low'] for d in days],
            'weather_code':[d['code'] for d in days]}, today)
        if 'series' in data:
            validated = extended(data['series'], today)
        return {**validated, 'fetched_at':at, 'cache_state':'cached'}
    except (ValueError, TypeError, KeyError, AttributeError, IndexError):
        return None


def _failure(state, timestamp):
    retry = state.get('retry_after')
    final = state.get('attempts') == 4
    return final or _number(retry, timestamp+0.001, timestamp+86400)


def status(pref, *, now=None):
    """Read-only evidence for this location/day; never performs network I/O."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:now=now.replace(tzinfo=timezone.utc)
    timestamp=now.timestamp();today=now.astimezone(ZoneInfo(pref.timezone)).date()
    key=hashlib.sha256(json.dumps([pref.latitude,pref.longitude,pref.timezone,today.isoformat()]).encode()).hexdigest()
    state=_read(key);saved=_cached(state,today,timestamp)
    attempts=state.get('attempts',0)
    return {'state':('fresh' if timestamp-saved['fetched_at']<FRESH_SECONDS else 'cached') if saved else
            'failed' if attempts==4 else 'retry' if _failure(state,timestamp) else 'unverified',
        'attempts':attempts if type(attempts) is int and 0<=attempts<=4 else 0,
        'error_code':state.get('error_code') if isinstance(state.get('error_code'),str) and state['error_code'] in ERROR_CODES else None,
        'retry_after':state.get('retry_after') if attempts!=4 and _number(state.get('retry_after'),timestamp,timestamp+86400) else None,
        'last_success_at':state.get('fetched_at') if _number(state.get('fetched_at'),0,timestamp) else None}


def delivery_evidence(payload):
    try:
        raw=json.loads(payload).get('weather',{})
        if not isinstance(raw,dict) or raw.get('state') not in {'fresh','cached','unavailable'}:return None
        result={'state':raw['state'],'error_code':raw.get('error_code') if raw.get('error_code') in ERROR_CODES else None}
        if _number(raw.get('fetched_at'),0,datetime.now(timezone.utc).timestamp()+60):result['fetched_at']=raw['fetched_at']
        return result
    except (ValueError,TypeError,AttributeError):return None


def get_forecast(pref, *, now=None, refresh=False):
    freshness = 60 if refresh else FRESH_SECONDS
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    timestamp = now.timestamp()
    today = now.astimezone(ZoneInfo(pref.timezone)).date()
    if not _number(pref.latitude, -90, 90) or not _number(pref.longitude, -180, 180):
        raise ForecastUnavailable('LOCATION_REQUIRED', final=True)
    key = hashlib.sha256(json.dumps([pref.latitude, pref.longitude, pref.timezone, today.isoformat()]).encode()).hexdigest()
    state = _read(key)
    saved = _cached(state, today, timestamp)
    if saved and timestamp-saved['fetched_at'] < freshness:
        return saved
    if _failure(state, timestamp):
        if saved:
            return saved
        raise ForecastUnavailable(state.get('error_code', 'WEATHER_BACKOFF'), final=state.get('attempts') == 4,
                                  retry_after=state.get('retry_after'))
    if not _slot.acquire(blocking=False):
        if saved:
            return saved
        raise ForecastUnavailable('WEATHER_BUSY')
    try:
        with Lease('weather') as lease:
            if not lease.acquired:
                if saved:
                    return saved
                raise ForecastUnavailable('WEATHER_BUSY')
            # Re-read after taking the cross-process slot: another worker may
            # already have persisted a successful fetch or a failure cooldown.
            state = _read(key)
            saved = _cached(state, today, timestamp)
            if saved and timestamp-saved['fetched_at'] < freshness:
                return saved
            if _failure(state, timestamp):
                if saved:
                    return saved
                raise ForecastUnavailable(state.get('error_code', 'WEATHER_BACKOFF'), final=state.get('attempts') == 4,
                                          retry_after=state.get('retry_after'))
            response = None
            try:
                response = fetch_weather({'latitude':pref.latitude, 'longitude':pref.longitude, 'timezone':pref.timezone})
                response.raise_for_status()
                data = extended(response.json(), today)
                _save(key, {'fetched_at':timestamp, 'data':data, 'attempts':0})
                return {**data, 'fetched_at':timestamp, 'cache_state':'fresh'}
            except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, TimeoutError) as exc:
                if secretary_amap.available(pref):
                    try:
                        data = secretary_amap.fetch('daily', now=now)
                    except (requests.RequestException, ValueError, TypeError, KeyError, AttributeError, TimeoutError):
                        pass
                    else:
                        _save(key, {'fetched_at':timestamp, 'data':data, 'attempts':0})
                        return {**data, 'fetched_at':timestamp, 'cache_state':'fresh'}
                status = getattr(response, 'status_code', None)
                code = 'WEATHER_RATE_LIMITED' if status == 429 else ('WEATHER_UPSTREAM_HTTP' if type(status) is int and status >= 300
                    else 'WEATHER_TIMEOUT' if isinstance(exc, (requests.Timeout, TimeoutError)) else 'WEATHER_INVALID_DATA' if isinstance(exc, (ValueError, TypeError, KeyError, AttributeError)) else 'WEATHER_NETWORK')
                attempts = state.get('attempts', 0)
                attempts = min(4, attempts+1) if type(attempts) is int and 0 <= attempts <= 4 else 1
                wait = BACKOFF[min(attempts-1, 2)]
                if status == 429:
                    header = getattr(response, 'headers', {}).get('Retry-After', '')
                    if isinstance(header, str) and header.isdecimal():
                        wait = max(wait, min(14400, int(header[:8])))
                state.update(attempts=attempts, retry_after=timestamp+wait, error_code=code, failed_at=timestamp)
                _save(key, state)
                if saved:
                    return saved
                raise ForecastUnavailable(code, final=attempts == 4, retry_after=timestamp+wait) from None
            finally:
                if response is not None:
                    response.close()
    finally:
        _slot.release()


def extended(payload, today):
    """Keep only numeric forecast columns. Revalidate the same columns on cache reads."""
    raw = payload.get('daily')
    data = validate(raw, today)
    fields = {
        'daily': ('temperature_2m_max','temperature_2m_min','weather_code','apparent_temperature_min',
                  'apparent_temperature_max','precipitation_probability_max','wind_speed_10m_max','precipitation_sum'),
        'hourly': ('temperature_2m','weather_code','precipitation_probability','precipitation','wind_speed_10m'),
        'air': ('us_aqi',),
    }
    series = {}
    for name, columns in fields.items():
        source = payload.get(name)
        if not isinstance(source, dict) or not isinstance(source.get('time'), list):
            continue
        times = source['time']
        if len(times) > 216 or any(not isinstance(t,str) or len(t)>20 for t in times):
            continue
        series[name] = {'time':times}
        for column in columns:
            values = source.get(column)
            if isinstance(values,list) and len(values)==len(times):
                series[name][column] = [v if _number(v,-200,10000) else None for v in values]

    def value(group, field, index, lo=0, hi=100):
        values = series.get(group,{}).get(field)
        if values and _number(values[index],lo,hi):
            return values[index]

    future = []
    for offset in range(1,8):
        day = (today+timedelta(days=offset)).isoformat()
        if day not in raw['time']:
            continue
        i = raw['time'].index(day)
        low = value('daily','temperature_2m_min',i,-100,65)
        high = value('daily','temperature_2m_max',i,-100,65)
        code = value('daily','weather_code',i)
        if low is None or high is None or low>high or type(code)!=int or code not in WMO_CODES:
            continue
        item = dict(date=day,low=low,high=high,code=code,hours=[])
        for key, field, lo, hi in [('feel_min','apparent_temperature_min',-130,90),
                ('feel_max','apparent_temperature_max',-130,90),('pop','precipitation_probability_max',0,100),
                ('wind','wind_speed_10m_max',0,450),('rain','precipitation_sum',0,3000)]:
            number = value('daily',field,i,lo,hi)
            if number is not None:
                item[key] = number
        if item.get('feel_min',-130)>item.get('feel_max',90):
            item.pop('feel_min',None)
            item.pop('feel_max',None)
        times = series.get('hourly',{}).get('time',[])
        for j, stamp in enumerate(times):
            if not re.fullmatch(day+r'T(?:[01]\d|2[0-3]):00',stamp) or times.count(stamp)!=1:
                continue
            temp = value('hourly','temperature_2m',j,-100,65)
            symbol = value('hourly','weather_code',j)
            if temp is None or type(symbol)!=int or symbol not in WMO_CODES:
                continue
            item['hours'].append(dict(hour=int(stamp[11:13]),temp=temp,code=symbol,
                pop=value('hourly','precipitation_probability',j),mm=value('hourly','precipitation',j,0,1000),
                wind=value('hourly','wind_speed_10m',j,0,450)))
        item['hours'].sort(key=lambda h:h['hour'])
        air = [value('air','us_aqi',j,0,500) for j,stamp in enumerate(series.get('air',{}).get('time',[]))
               if re.fullmatch(day+r'T(?:[01]\d|2[0-3]):00',stamp)]
        item['aqi'] = max((n for n in air if n is not None),default=None)
        future.append(item)
    return {**data,'future':future,'series':series}
