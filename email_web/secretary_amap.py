"""Amap weather for the verified Wuhan Hongshan default location."""
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import re
import sys
from zoneinfo import ZoneInfo

import requests

from secretary_weather_fetch import _exchange, MAX_BODY_BYTES


KEY_FILE = Path('/etc/meeting-weather/amap.key')
ADCODE = '420111'
SOURCE = '高德地图'
DEFAULT_COORDINATES = (30.49989, 114.34375, 'Asia/Shanghai')
URL = 'https://restapi.amap.com/v3/weather/weatherInfo'


def available(pref):
    if os.environ.get('SECRETARY_AMAP_ENABLED', 'true').lower() != 'true':
        return False
    if (pref.latitude, pref.longitude, pref.timezone) != DEFAULT_COORDINATES:
        return False
    try:
        return KEY_FILE.is_file()
    except OSError:
        return False


def safe_label(value):
    if not isinstance(value, str) or not re.fullmatch(r'[\u3400-\u9fff]{1,20}', value):
        raise ValueError('AMAP_WEATHER_LABEL')
    return value


def temperature(value):
    if type(value) not in (int, float, str):
        raise ValueError('AMAP_TEMPERATURE')
    number = float(value)
    if not math.isfinite(number) or not -100 <= number <= 65:
        raise ValueError('AMAP_TEMPERATURE')
    return int(number) if number.is_integer() else number


def parse(data, kind, now):
    if data.get('status') != '1' or data.get('infocode') != '10000':
        raise ValueError('AMAP_API_REJECTED')
    local = now.astimezone(ZoneInfo('Asia/Shanghai'))
    reports = data.get('lives' if kind == 'current' else 'forecasts')
    if not isinstance(reports, list) or len(reports) != 1 or reports[0].get('adcode') != ADCODE:
        raise ValueError('AMAP_REGION_MISMATCH')
    report = reports[0]
    reported = datetime.strptime(report['reporttime'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=local.tzinfo)
    age = (local - reported).total_seconds()
    if not -900 <= age <= (7200 if kind == 'current' else 43200):
        raise ValueError('AMAP_REPORT_EXPIRED')
    if kind == 'current':
        return {'temperature_2m': temperature(report['temperature']), 'description': safe_label(report['weather']),
                'time': reported.isoformat(timespec='minutes'), 'source': SOURCE}
    days = []
    for date in (local.date(), local.date() + timedelta(days=1)):
        matches = [row for row in report['casts'] if row.get('date') == date.isoformat()]
        if len(matches) != 1:
            raise ValueError('AMAP_FORECAST_DATE')
        row = matches[0]
        # Amap supplies day and night temperatures, without promising daily extremes.
        days.append({'date': row['date'], 'day_temperature': temperature(row['daytemp']),
                     'night_temperature': temperature(row['nighttemp']),
                     'day_description': safe_label(row['dayweather']), 'night_description': safe_label(row['nightweather'])})
    return {**days[0], 'tomorrow': days[1], 'source': SOURCE, 'reported_at': reported.timestamp()}


def fetch(kind, *, timeout=3, now=None):
    response = _exchange([sys.executable, str(Path(__file__).resolve())], {'kind': kind}, timeout=timeout)
    response.raise_for_status()
    return parse(response.json(), kind, now or datetime.now(timezone.utc))


def request(kind, key):
    if kind not in {'current', 'daily'} or not re.fullmatch(r'[A-Za-z0-9_-]{16,256}', key):
        raise ValueError('AMAP_INPUT')
    with requests.Session() as session:
        session.trust_env = False
        with session.get(URL, params={'key': key, 'city': ADCODE, 'extensions': 'base' if kind == 'current' else 'all', 'output': 'JSON'},
                         timeout=(1.5, 2.5), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                return {'status_code': response.status_code, 'data': {}}
            body = bytearray()
            for chunk in response.iter_content(4096):
                if len(body) + len(chunk) > MAX_BODY_BYTES:
                    raise ValueError('AMAP_BODY_LIMIT')
                body.extend(chunk)
            data = json.loads(body)
            if not isinstance(data, dict):
                raise ValueError('AMAP_RESPONSE_SHAPE')
            return {'status_code': 200, 'data': data}


def main():
    try:
        payload = json.loads(sys.stdin.buffer.read(1024))
        with KEY_FILE.open() as stream:
            key = stream.read(257).strip()
        result = request(payload['kind'], key)
        if result['data'].get('infocode') != '10000':
            result['data'] = {}
        else:
            # Return only documented weather fields across the child boundary.
            kind = payload['kind']
            def only(row, fields):
                return {name: row[name] for name in fields if name in row}
            data = result['data']
            if kind == 'current':
                data = {'lives': [only(row, ('adcode','temperature','weather','reporttime')) for row in data['lives']]}
            else:
                data = {'forecasts': [{**only(row, ('adcode','reporttime')), 'casts': [only(cast,
                    ('date','daytemp','nighttemp','dayweather','nightweather')) for cast in row['casts']]} for row in data['forecasts']]}
            result['data'] = {**data, 'status': result['data'].get('status'), 'infocode': '10000'}
    except requests.Timeout:
        result = {'error': 'timeout'}
    except (requests.RequestException, OSError):
        result = {'error': 'network'}
    except (ValueError, KeyError, TypeError):
        result = {'error': 'invalid'}
    print(json.dumps(result, allow_nan=False))


if __name__ == '__main__':
    main()
