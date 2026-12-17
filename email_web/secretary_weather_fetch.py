"""Fixed weather endpoint in a short-lived process with a hard wall deadline."""
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from zoneinfo import ZoneInfo

import requests

DEADLINE_SECONDS=6
MAX_BODY_BYTES=65536


@dataclass
class Reply:
    status_code: int
    headers: dict
    data: dict

    def json(self):return self.data
    def close(self):pass  # The child has already closed all network handles.
    def raise_for_status(self):
        if self.status_code>=300:raise requests.HTTPError('WEATHER_UPSTREAM_HTTP')


def _exchange(command, payload, *, timeout=DEADLINE_SECONDS):
    # Do not forward account credentials, proxy secrets or the app environment.
    env={'PYTHONIOENCODING':'utf-8','PYTHONDONTWRITEBYTECODE':'1'}
    if os.name=='nt':
        for name in ('SystemRoot','SYSTEMROOT','WINDIR'):
            if name in os.environ:env[name]=os.environ[name]
    try:
        process=subprocess.Popen(command,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
            env=env,creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
    except OSError:
        raise requests.ConnectionError('WEATHER_CHILD_START_FAILED') from None
    try:
        output,_=process.communicate(json.dumps(payload).encode(),timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        try:process.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            raise requests.ConnectionError('WEATHER_CHILD_REAP_FAILED') from None
        raise requests.ReadTimeout('WEATHER_WALL_DEADLINE') from None
    except BaseException:
        process.kill()
        try:process.communicate(timeout=2)
        except (subprocess.SubprocessError,OSError):pass
        raise
    if process.returncode or len(output)>MAX_BODY_BYTES*2:
        raise requests.ConnectionError('WEATHER_CHILD_FAILED')
    try:result=json.loads(output)
    except (ValueError,UnicodeError):raise ValueError('WEATHER_CHILD_BAD_RESULT') from None
    if not isinstance(result,dict):raise ValueError('WEATHER_CHILD_BAD_RESULT')
    if result.get('error')=='timeout':raise requests.ReadTimeout('WEATHER_TIMEOUT')
    if result.get('error')=='network':raise requests.ConnectionError('WEATHER_NETWORK')
    if result.get('error'):raise ValueError('WEATHER_INVALID_DATA')
    status=result.get('status_code');data=result.get('data');retry=result.get('retry_after')
    if type(status) is not int or not 100<=status<=599 or not isinstance(data,dict):raise ValueError('WEATHER_CHILD_BAD_RESULT')
    return Reply(status,{'Retry-After':retry} if isinstance(retry,str) and len(retry)<=64 else {},data)


def fetch_weather(params):
    payload={key:params[key] for key in ('latitude','longitude','timezone')}
    return _exchange([sys.executable,str(Path(__file__).resolve())],{'kind':'daily','params':payload})


def fetch_weather_url(url, *, params=None, timeout=None):
    params=params or {}
    if url=='https://api.open-meteo.com/v1/forecast':
        kind='daily' if 'daily' in params else 'current'
        payload={key:params[key] for key in ('latitude','longitude','timezone')}
    elif url=='https://geocoding-api.open-meteo.com/v1/search':
        kind='geocode';payload={'name':params.get('name')}
    else:raise ValueError('WEATHER_ENDPOINT_NOT_ALLOWED')
    budget=DEADLINE_SECONDS
    if isinstance(timeout,(tuple,list)) and len(timeout)==2 and all(type(v) in (int,float) and math.isfinite(v) and v>0 for v in timeout):
        budget=max(1,min(DEADLINE_SECONDS,sum(timeout)))
    return _exchange([sys.executable,str(Path(__file__).resolve())],{'kind':kind,'params':payload},timeout=budget)


def _read(payload, *, session_factory=requests.Session):
    """The helper accepts coordinates, never URLs, keys or executable arguments."""
    if not isinstance(payload,dict) or set(payload)!={'kind','params'}:raise ValueError('WEATHER_INPUT')
    kind=payload['kind'];params=payload['params']
    if not isinstance(params,dict):raise ValueError('WEATHER_INPUT')
    if kind=='geocode':
        if set(params)!={'name'} or not isinstance(params['name'],str) or not 2<=len(params['name'])<=160 or any(ord(c)<32 for c in params['name']):raise ValueError('WEATHER_INPUT')
        url='https://geocoding-api.open-meteo.com/v1/search'
        query={**params,'count':1,'language':'zh','format':'json'}
    elif kind in {'daily','current','air'}:
        if set(params)!={'latitude','longitude','timezone'}:raise ValueError('WEATHER_INPUT')
        for key,bound in (('latitude',90),('longitude',180)):
            value=params[key]
            if type(value) not in (int,float) or not math.isfinite(value) or not -bound<=value<=bound:raise ValueError('WEATHER_INPUT')
        if not isinstance(params['timezone'],str) or len(params['timezone'])>80:raise ValueError('WEATHER_INPUT')
        ZoneInfo(params['timezone'])
        url='https://api.open-meteo.com/v1/forecast'
        query={**params,'daily' if kind=='daily' else 'current':
            'temperature_2m_max,temperature_2m_min,weather_code,apparent_temperature_min,apparent_temperature_max,precipitation_probability_max,wind_speed_10m_max,precipitation_sum' if kind=='daily' else 'temperature_2m,apparent_temperature,weather_code',
            'forecast_days':8 if kind=='daily' else 1}
        if kind=='daily':
            query['hourly']='temperature_2m,weather_code,precipitation_probability,precipitation,wind_speed_10m'
        if kind=='air':
            url='https://air-quality-api.open-meteo.com/v1/air-quality'
            query={**params,'hourly':'us_aqi','forecast_days':3}
    else:raise ValueError('WEATHER_INPUT')
    response=None
    with session_factory() as session:
        session.trust_env=False
        try:
            response=session.get(url,params=query,
                stream=True,allow_redirects=False,timeout=(1,1) if kind=='air' else (2,4))
            retry=response.headers.get('Retry-After')
            if response.status_code>=300:
                return {'status_code':response.status_code,'retry_after':retry if isinstance(retry,str) and len(retry)<=64 else None,'data':{}}
            body=bytearray()
            for chunk in response.iter_content(chunk_size=4096):
                if len(body)+len(chunk)>MAX_BODY_BYTES:raise ValueError('WEATHER_BODY_LIMIT')
                body.extend(chunk)
            def reject_constant(_):raise ValueError('WEATHER_NONFINITE')
            data=json.loads(body,parse_constant=reject_constant)
            if not isinstance(data,dict):raise ValueError('WEATHER_SHAPE')
            return {'status_code':response.status_code,'data':data}
        finally:
            if response is not None:response.close()


def main():
    try:
        raw=sys.stdin.buffer.read(4097)
        if len(raw)>4096:raise ValueError('WEATHER_INPUT_LIMIT')
        payload=json.loads(raw)
        # Optional air quality must not consume the weather request's deadline.
        air = {}
        def read_air():
            try:
                hourly = _read({**payload,'kind':'air'})['data']['hourly']
                if isinstance(hourly,dict):
                    air.update(hourly)
            except (KeyError, ValueError, TypeError, requests.RequestException, OSError):
                pass
        if payload['kind']=='daily':
            until = time.monotonic()+2
            thread = threading.Thread(target=read_air,daemon=True)
            thread.start()
        result=_read(payload)
        if payload['kind']=='daily' and result['status_code']==200:
            thread.join(max(0,until-time.monotonic()))
            if not thread.is_alive() and air:
                result['data']['air']=air
    except requests.Timeout:result={'error':'timeout'}
    except requests.RequestException:result={'error':'network'}
    except Exception:result={'error':'invalid'}
    print(json.dumps(result,allow_nan=False))


if __name__=='__main__':main()
