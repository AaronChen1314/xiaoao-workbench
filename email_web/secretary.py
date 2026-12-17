"""Durable personal-secretary features for authenticated QQ users.

This module owns memos, per-user schedules, weather lookups and the durable QQ
delivery outbox. It never stores a QQ transcript or depends on an in-memory
timer. Open-Meteo is used without an API key; a weather failure simply omits
the weather section and does not block meeting reminders.
"""
from __future__ import annotations

import json
import hashlib
import re
import time
import uuid
import threading
import math
import os
from pathlib import Path
import tempfile
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
from sqlalchemy import and_, or_, func, case
from sqlalchemy.exc import IntegrityError
from shared_io import serialized,weather_get

from models import (
    MeetingBooking,
    SecretaryDelivery,
    SecretaryMemo,
    SecretaryPreference,
    User,
    QQUserBinding,
    db,
)

DEFAULT_TIMEZONE = "Asia/Shanghai"
DEFAULT_MORNING = "08:00"
DEFAULT_EVENING = "20:30"
DEFAULT_DROP = 5.0
MAX_MEMO_LENGTH = 1000
_TIME_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
_weather_slots = threading.BoundedSemaphore(1)
_current_weather_cache = OrderedDict()
_weather_cache_lock = threading.Lock()


def current_weather(user):
    """Fixed upstream; bounded weather I/O, real timestamp, no fabricated readings."""
    pref = get_or_create_preference(user)
    if pref.latitude is None or pref.longitude is None:
        raise SecretaryError('LOCATION_REQUIRED', '请先设置天气地区，例如“设置我在武汉”。')
    key=(pref.latitude,pref.longitude,pref.timezone)
    with _weather_cache_lock: saved=_current_weather_cache.get(key)
    if not saved:saved=_read_weather_cache(key)
    if saved:
        try:saved=(saved[0],_validate_current_weather(saved[1],pref.timezone))
        except (ValueError,TypeError,KeyError):saved=None
    stale=False
    if saved and 0<=time.time()-saved[0]<120: data=dict(saved[1])
    else:
        if not _weather_slots.acquire(blocking=False):
            raise SecretaryError('WEATHER_BUSY','天气查询较多，请稍后再试。',503)
        try:
            from secretary_amap import available as amap_available, fetch as fetch_amap
            use_amap=amap_available(pref)
            for attempt in range(2):
                response=None
                try:
                    if use_amap and attempt==1:
                        from shared_io import Lease, SharedBusy
                        with Lease('weather') as lease:
                            if not lease.acquired:raise SharedBusy('WEATHER_BUSY')
                            data=_validate_current_weather(fetch_amap('current'),pref.timezone)
                    else:
                        response=weather_get('https://api.open-meteo.com/v1/forecast',params={
                            'latitude':pref.latitude,'longitude':pref.longitude,'timezone':pref.timezone,
                            'current':'temperature_2m,apparent_temperature,weather_code','forecast_days':1},timeout=(1.5,3.5))
                        response.raise_for_status();data=_validate_current_weather(response.json().get('current') or {},pref.timezone)
                    with _weather_cache_lock:
                        _current_weather_cache[key]=(time.time(),dict(data))
                        while len(_current_weather_cache)>128:_current_weather_cache.popitem(last=False)
                    _write_weather_cache(key,data)
                    break
                except Exception as exc:
                    from flask import current_app
                    current_app.logger.warning('weather_current_failed attempt=%s kind=%s',attempt+1,type(exc).__name__)
                    if attempt==0 and (use_amap or getattr(response,'status_code',None)!=429):continue
                    if saved and 0<=time.time()-saved[0]<=900:
                        data=dict(saved[1]);stale=True;break
                    raise SecretaryError('WEATHER_UNAVAILABLE','天气服务暂时不可用，请稍后再问我。',502) from None
                finally:
                    if response is not None:response.close()
        finally:_weather_slots.release()
    source=data.get('source','Open-Meteo')
    description=data['description'] if 'description' in data else _weather_label(data['weather_code'])
    apparent=data.get('apparent_temperature')
    temperature_text=f"{data['temperature_2m']}℃"+(f"，体感 {apparent}℃" if apparent is not None else '')
    updated=datetime.fromisoformat(data['time']).strftime('%Y-%m-%d %H:%M')
    return {'weather':{'location':pref.location_name,'time':data['time'],'timezone':pref.timezone,
        'temperature':data['temperature_2m'],'apparent_temperature':apparent,
        'description':description,'source':source,'stale':stale},
        'message':f"{pref.location_name}｜{description}，{temperature_text}。\n更新：{updated}\n来源：{source}"+
            ('\n实时查询暂未成功，以上为15分钟内获取的缓存，请留意更新时间。' if stale else '')}


def _validate_current_weather(data,zone='Asia/Shanghai',*,now=None):
    if not isinstance(data,dict):raise ValueError('weather shape')
    from secretary_amap import SOURCE, safe_label, temperature
    if data.get('source')==SOURCE:
        return {'source':SOURCE,'description':safe_label(data['description']),
            'temperature_2m':temperature(data['temperature_2m']),
            'time':_weather_observed_time(data.get('time'),zone,now)}
    for field in ['temperature_2m','apparent_temperature','weather_code']:
        if isinstance(data.get(field),bool) or not isinstance(data.get(field),(int,float)) or not math.isfinite(data[field]):
            raise ValueError('weather shape')
    from secretary_forecast import WMO_CODES
    if not -100<=data['temperature_2m']<=65 or not -130<=data['apparent_temperature']<=85:
        raise ValueError('weather range')
    if type(data['weather_code']) is not int or data['weather_code'] not in WMO_CODES:raise ValueError('weather code')
    return {**{key:data[key] for key in ['temperature_2m','apparent_temperature','weather_code']},
        'time':_weather_observed_time(data.get('time'),zone,now)}


def _weather_observed_time(value,zone,now):
    if not isinstance(value,str) or len(value)>32:raise ValueError('weather timestamp')
    parsed=datetime.fromisoformat(value);tz=ZoneInfo(zone);at=time.time() if now is None else now
    try:
        candidates=[parsed] if parsed.tzinfo else [parsed.replace(tzinfo=tz,fold=fold) for fold in (0,1)
            if parsed.replace(tzinfo=tz,fold=fold).astimezone(timezone.utc).astimezone(tz).replace(tzinfo=None)==parsed]
        allowed=[candidate for candidate in candidates if -900<=at-candidate.timestamp()<=7200]
        if not allowed:raise ValueError('weather observation expired')
        observed=min(allowed,key=lambda value:abs(at-value.timestamp())).astimezone(tz)
    except (ValueError,OverflowError):raise ValueError('weather timestamp') from None
    return observed.isoformat(timespec='minutes')


def _weather_cache_path(key):
    directory=os.environ.get('SECRETARY_WEATHER_CACHE_DIR')
    if not directory:return None
    digest=hashlib.sha256(json.dumps(key,separators=(',',':')).encode()).hexdigest()
    return Path(directory)/(digest+'.json')


def _read_weather_cache(key):
    path=_weather_cache_path(key)
    if path is None:return None
    try:
        with path.open() as file:value=json.loads(file.read(8193))
        timestamp=value['at']
        if not isinstance(timestamp,(int,float)) or not math.isfinite(timestamp) or not 0<=time.time()-timestamp<=900:return None
        return timestamp,_validate_current_weather(value['data'],key[2])
    except (OSError,ValueError,TypeError,KeyError):return None


def _write_weather_cache(key,data):
    path=_weather_cache_path(key)
    if path is None:return
    temporary=None
    try:
        path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
        fd,temporary=tempfile.mkstemp(prefix='.weather-',dir=path.parent)
        with os.fdopen(fd,'w') as file:json.dump({'at':time.time(),'data':data},file)
        os.chmod(temporary,0o600);os.replace(temporary,path)
    except OSError:pass
    finally:
        if temporary and os.path.exists(temporary):
            try:os.unlink(temporary)
            except OSError:pass


class SecretaryError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, details=None):
        super().__init__(message)
        self.code, self.message, self.status, self.details = code, message, status, details or {}


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _tz(value: str | None):
    value = (value or DEFAULT_TIMEZONE).strip()
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError:
        raise SecretaryError("INVALID_TIMEZONE", "时区无效，请使用例如 Asia/Shanghai 或 Europe/London") from None


def _time(value, default):
    value = str(value or default).strip()
    if not _TIME_RE.fullmatch(value):
        raise SecretaryError("INVALID_TIME", "时间格式应为 HH:MM，例如 08:00")
    return value


def get_or_create_preference(user: User, *, commit=False):
    preference = db.session.get(SecretaryPreference, user.id)
    if preference is None:
        try:
            with db.session.begin_nested():
                preference = SecretaryPreference(user_id=user.id)
                db.session.add(preference)
                db.session.flush()
                from push_policy import initialize
                initialize(user,preference)
        except IntegrityError:
            # A QQ turn and the first web visit may create the same defaults.
            # Roll back only this insert, retaining the caller's transaction.
            preference = db.session.get(SecretaryPreference, user.id)
            if preference is None: raise
        if commit:
            db.session.commit()
    return preference


from functools import lru_cache

@lru_cache(maxsize=1)
def district_locations():
    from pathlib import Path
    rows = json.loads((Path(__file__).parent / "static/districts.json").read_text(encoding="utf8"))
    return {" / ".join(row[:3]):tuple(row[3:5]) for row in rows}


def _location(location: str):
    if isinstance(location, str) and location in district_locations():
        lat,lon = district_locations()[location]
        if lat is not None:
            return location,lat,lon
        raise SecretaryError("INVALID_LOCATION","该地区暂缺区县坐标，请输入附近城市查询")

    location = str(location or "").strip()
    if len(location) < 2 or len(location) > 160 or any(ord(ch) < 32 for ch in location):
        raise SecretaryError("INVALID_LOCATION", "请提供城市或地区名称，例如“深圳”")
    try:
        response = weather_get(
            "https://geocoding-api.open-meteo.com/v1/search",
            params={"name": location, "count": 1, "language": "zh", "format": "json"},
            timeout=(3, 8),
        )
        response.raise_for_status()
        result = response.json()
        item = (result.get("results") or [None])[0]
        if not item or not isinstance(item.get("latitude"), (int, float)):
            raise ValueError("not found")
        label = item.get("name") or location
        if item.get("admin1") and item["admin1"] != label:
            label = f"{item['admin1']}·{label}"
        return label[:160], float(item["latitude"]), float(item["longitude"])
    except Exception:
        raise SecretaryError("LOCATION_NOT_FOUND", "暂时找不到这个地区，请换一个城市名称后重试", 502) from None


def preferences(user: User, *, commit=True):
    row = get_or_create_preference(user, commit=commit)
    from secretary_preferences import WINDOW_DEFAULTS
    return {**{key:getattr(row,key) for key in WINDOW_DEFAULTS},
        "enabled": row.enabled, "qq_enabled": row.qq_enabled, "email_enabled": row.email_enabled,
        "meeting_reminders_enabled": row.meeting_reminders_enabled,
        "meeting_reminder_minutes": row.meeting_reminder_minutes,
        "timezone": row.timezone,
        "location": row.location_name,
        "morning_enabled": row.morning_enabled,
        "morning_time": row.morning_time,
        "evening_enabled": row.evening_enabled,
        "evening_time": row.evening_time,
        "temperature_drop_threshold": row.temperature_drop_threshold,
    }


def update_preferences(user: User, body: dict, *, commit=True, default_location=False):
    resolved_location = None
    if default_location:
        resolved_location=('武汉市洪山区',30.49989,114.34375)
    elif 'location' in body or 'location_name' in body:
        raw=body.get('location',body.get('location_name'))
        resolved_location=(None,None,None) if raw in (None,'',False) else _location(raw)
    if db.engine.dialect.name == 'postgresql':
        from sqlalchemy import text
        # Same short transaction boundary as booking mutations/completion.
        # Geocoding above must finish before holding this lock.
        db.session.execute(text('SELECT pg_advisory_xact_lock(9127341)'))
    row = get_or_create_preference(user,commit=False)
    # Concurrent QQ/web partial updates must start from the last committed row.
    db.session.refresh(row)
    from push_policy import legacy_change
    legacy_change(user,row,body)
    if "timezone" in body:
        zone = str(body.get("timezone") or "").strip()
        _tz(zone)
        row.timezone = zone
    if resolved_location is not None:
        row.location_name,row.latitude,row.longitude=resolved_location
    for key in ("morning_enabled", "evening_enabled", "enabled", "qq_enabled", "email_enabled", "meeting_reminders_enabled"):
        if key in body:
            if not isinstance(body[key], bool):
                raise SecretaryError("INVALID_SETTING", f"{key} 必须是布尔值")
            setattr(row, key, body[key])
    if "meeting_reminder_minutes" in body:
        value = body["meeting_reminder_minutes"]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 120:
            raise SecretaryError("INVALID_SETTING", "会议提醒应提前 1 到 120 分钟")
        row.meeting_reminder_minutes = value
    for key, default in (("morning_time", DEFAULT_MORNING), ("evening_time", DEFAULT_EVENING)):
        if key in body:
            setattr(row, key, _time(body[key], default))
    if "temperature_drop_threshold" in body:
        try:
            value = float(body["temperature_drop_threshold"])
        except (TypeError, ValueError):
            raise SecretaryError("INVALID_SETTING", "降温提醒阈值必须是数字") from None
        if not 1 <= value <= 20:
            raise SecretaryError("INVALID_SETTING", "降温提醒阈值应在 1 到 20 摄氏度之间")
        row.temperature_drop_threshold = value
    from secretary_preferences import update as update_windows
    update_windows(row,body)
    row.updated_at = _utc_now()
    db.session.flush()
    if {'meeting_reminders_enabled', 'meeting_reminder_minutes', 'email_enabled'} & body.keys():
        refresh_meeting_reminders(user, row)
    if commit: db.session.commit()
    return preferences(user, commit=commit)


def refresh_meeting_reminders(user, pref):
    """QQ and web update the same pending reminders in the preference transaction.

    A fallback keeps its existing QQ outcome; it must never become a second QQ
    send. Sent, ambiguous email and currently executing calls stay untouched.
    """
    from models import QQNotificationDelivery, MeetingNotification
    now = _utc_now()
    rows = QQNotificationDelivery.query.join(MeetingBooking).filter(
        QQNotificationDelivery.user_id == user.id,
        QQNotificationDelivery.event == 'meeting_reminder',
        QQNotificationDelivery.revision == MeetingBooking.revision,
        MeetingBooking.status == 'confirmed', MeetingBooking.start_time > now,
        QQNotificationDelivery.status.in_(['pending', 'retry', 'paused', 'email_fallback', 'failed', 'delivery_unknown']),
    ).with_for_update(of=QQNotificationDelivery).all()
    for delivery in rows:
        scheduled = max(now, delivery.booking.start_time - timedelta(minutes=pref.meeting_reminder_minutes))
        if delivery.status in {'pending', 'retry', 'paused'}:
            delivery.status = 'pending' if pref.meeting_reminders_enabled else 'paused'
            delivery.scheduled_at = scheduled
        if delivery.fallback_notification_id:
            mail = MeetingNotification.query.filter_by(id=delivery.fallback_notification_id).with_for_update().first()
            if mail and mail.status in {'pending', 'retry', 'paused'}:
                mail.status = 'pending' if pref.meeting_reminders_enabled and pref.email_enabled else 'paused'
                mail.scheduled_at = scheduled


def _parse_due(value, user: User):
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise SecretaryError("INVALID_DUE_TIME", "提醒时间格式无效")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SecretaryError("INVALID_DUE_TIME", "提醒时间格式无效，请使用带时区的时间") from None
    if parsed.tzinfo is None:
        raise SecretaryError("INVALID_DUE_TIME", "提醒时间需要包含时区")
    result = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    if result <= _utc_now():
        raise SecretaryError("INVALID_DUE_TIME", "提醒时间必须在未来")
    return result


def _memo_payload(row):
    stamp = lambda value: value.isoformat() + 'Z' if value else None
    from secretary_repeats import payload as repeat_payload
    return {**repeat_payload(row), "id": row.id, "text": row.text, "due_at": stamp(row.due_at),
            "deadline_at": stamp(row.deadline_at), "priority": row.priority,
            "status": row.status, "created_at": stamp(row.created_at),
            "completed_at": stamp(row.completed_at),
            "completion_source": (row.completion_source or "manual") if row.status == "done" else None,
            "updated_at": stamp(row.updated_at), "revision": row.revision}


def memo_create(user: User, body: dict, *, commit=True, web_request_id=None, web_payload_hash=None):
    text = str(body.get("text") or body.get("memo") or "").strip()
    if not text or len(text) > MAX_MEMO_LENGTH or any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise SecretaryError("INVALID_MEMO", "备忘内容不能为空且不能超过 1000 字")
    from secretary_tasks import fields
    extra = fields(body)
    row = SecretaryMemo(user_id=user.id, text=text, due_at=_parse_due(body.get("due_at"), user), **extra,
                        web_request_id=web_request_id,web_payload_hash=web_payload_hash)
    from secretary_repeats import configure,materialize
    if 'repeat' in body:configure(row,user,body,row.due_at,row.deadline_at)
    db.session.add(row); db.session.flush()
    if row.repeat_json:materialize(row,_utc_now())
    if commit: db.session.commit()
    return {"memo": _memo_payload(row), "message": "已记下。有提醒时间会按时提醒；截止时间单独显示，不会自动作为提醒时间。"}


def memo_create_web(user: User, body: dict):
    """A durable per-user nonce fences browser retries, not memo text itself."""
    if 'request_id' not in body:return memo_create(user,body)
    nonce=body['request_id']
    if not isinstance(nonce,str) or not re.fullmatch(r'[A-Za-z0-9_-]{16,64}',nonce):
        raise SecretaryError('INVALID_REQUEST_ID','备忘请求编号无效，请刷新后重试。')
    from secretary_tasks import fields
    extra = fields(body)
    values = [str(body.get('text') or '').strip(), body.get('due_at') or None]
    if extra['priority'] != 'normal' or extra['deadline_at'] is not None:
        values.append({**extra, 'deadline_at': extra['deadline_at'].isoformat() if extra['deadline_at'] else None})
    if body.get('repeat') not in (None,'none'):
        values.append({'repeat':body.get('repeat'),'repeat_until':body.get('repeat_until') or None})
    fingerprint=hashlib.sha256(json.dumps(values,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    def replay():
        row=SecretaryMemo.query.filter_by(user_id=user.id,web_request_id=nonce).first()
        if not row:return None
        if row.web_payload_hash!=fingerprint:
            raise SecretaryError('REQUEST_REPLAY_MISMATCH','这次请求已用于其他内容，请先刷新核对已有备忘。',409)
        return {'memo':_memo_payload(row),'idempotent':True,'message':'这条备忘已处理，未重复创建；请以当前记录为准。'}
    existing=replay()
    if existing:return existing
    try:
        with db.session.begin_nested():
            result=memo_create(user,body,commit=False,web_request_id=nonce,web_payload_hash=fingerprint)
    except IntegrityError:
        # PostgreSQL's unique index waits for the concurrent winning commit.
        # Only a matching receipt can turn this failure into a replay.
        existing=replay()
        if existing:return existing
        raise
    db.session.commit()
    return {**result,'idempotent':False}


def memo_list(user: User, include_done=False, filters=None):
    from secretary_tasks import query_memos, focus_scope, focus_reasons
    limit=(filters or {}).get('limit',100)
    if type(limit) is not int or not 1<=limit<=100:
        raise SecretaryError('INVALID_LIMIT','一次可查询1至100条备忘。')
    focus = focus_scope(user) if (filters or {}).get('view') == 'focus' else None
    if focus:
        limit = min(limit, 3)
    query = query_memos(user, include_done, filters, focus_context=focus)
    rows = query.limit(limit+1).all()
    memos = [_memo_payload(row) for row in rows[:limit]]
    result = {"memos": memos, "has_more": len(rows) > limit}
    if focus:
        for row, memo in zip(rows[:limit], memos):
            memo['focus_reasons'] = focus_reasons(row, focus)
        result.update(view='focus', focus={key: focus[key] for key in ['date', 'timezone', 'selection_rule']})
    return result


def memo_change(user: User, body: dict, status=None, *, commit=True):
    edit_scope = body.get("edit_scope")
    if edit_scope is not None:
        from secretary_repeats import scoped_change
        return scoped_change(user, body, status, edit_scope=edit_scope, commit=commit)
    # Replace the old 409 REPEAT_INSTANCE dead-end when editing repeat rule on a child occurrence
    if {"repeat", "repeat_until"}.intersection(body) and body.get("memo_id") is not None:
        try:
            memo_id = int(body["memo_id"])
            existing = SecretaryMemo.query.filter_by(id=memo_id, user_id=user.id).first()
            if existing and existing.repeat_parent_id:
                from secretary_repeats import scoped_change
                return scoped_change(user, body, status, edit_scope="this_and_future", commit=commit)
        except (ValueError, TypeError):
            pass
    from secretary_tasks import change
    return change(user, body, status, commit=commit)


def _bindings(user):
    return QQUserBinding.query.filter_by(user_id=user.id, status="active").all()


def _insert_delivery(user, binding, event, key, scheduled_at, text, *, memo=None, pref=None, weather=None):
    delivery_key = _delivery_key(key)
    row = SecretaryDelivery(user_id=user.id, account_id=binding.account_id if binding else "default", target_openid=binding.qq_openid if binding else "",
        event=event, delivery_key=delivery_key, scheduled_at=scheduled_at,
        binding_id=binding.id if binding else None, memo_id=memo.id if memo else None,
        status="pending" if binding else "email_pending",
        source_version=_memo_version(memo) if memo else _pref_version(pref),
        expires_at=(memo.due_at if memo and memo.due_at else scheduled_at) + timedelta(hours=24 if memo else 4) if event!='deadline' else memo.deadline_at,
        payload_json=json.dumps({"text": text, **({'weather':weather} if weather else {})}, ensure_ascii=False))
    try:
        with db.session.begin_nested():
            db.session.add(row); db.session.flush()
        return True
    except IntegrityError:
        return False


def _delivery_key(key):
    return hashlib.sha256(("secretary-v1:" + key).encode("utf-8")).hexdigest()


def _delivery_exists(key):
    return db.session.query(SecretaryDelivery.id).filter_by(delivery_key=_delivery_key(key)).first() is not None


def _daily_refreshable(row, version):
    return (row is not None and row.source_version != version
        and row.status in {'pending','retry','email_pending','email_retry','superseded'}
        and row.invocation_started_at is None and not row.sent_at
        and row.attempts == 0 and row.email_attempts == 0)


def _daily_delivery(user, binding, event, key, scheduled_at, pref, text_factory):
    """Refresh only a never-invoked daily occurrence, retaining its durable key.

    Changing a setting cannot erase a delivery receipt or reuse an external
    idempotency key with a different payload after any transport attempt.
    """
    digest, version = _delivery_key(key), _pref_version(pref)
    from secretary_channels import predecessor,daily_candidates,retarget_unattempted_email
    existing = predecessor(daily_candidates(user,event,key).order_by(SecretaryDelivery.id).all(),binding)
    if existing is not None and not _daily_refreshable(existing,version):
        row=SecretaryDelivery.query.filter_by(id=existing.id).populate_existing().with_for_update(skip_locked=True).first()
        if row:retarget_unattempted_email(row,binding,pref)
        return 0
    if existing is not None:digest=existing.delivery_key
    content = text_factory()  # Weather I/O happens before taking a delivery row lock.
    payload = {'text':content} if isinstance(content,str) else content
    text = payload['text']
    latest = db.session.get(SecretaryPreference,user.id,populate_existing=True)
    if not latest or _pref_version(latest) != version: return 0
    row = SecretaryDelivery.query.filter_by(delivery_key=digest).populate_existing().with_for_update(skip_locked=True).first()
    if row is None:
        if existing is not None: return 0  # A sender owns the existing row.
        return int(_insert_delivery(user,binding,event,key,scheduled_at,text,pref=latest,weather=payload.get('weather')))
    if not _daily_refreshable(row,version): return 0
    row.source_version, row.payload_json = version,json.dumps(payload,ensure_ascii=False)
    row.scheduled_at, row.expires_at = scheduled_at, scheduled_at+timedelta(hours=4)
    # A channel toggle must not reset a receipt's original recipient. A never
    # attempted email can move to QQ only when email has actually been disabled.
    row.status = 'pending' if row.target_openid else 'email_pending'
    retarget_unattempted_email(row,binding,latest)
    row.error_code, row.claim_token, row.claimed_at = None,None,None
    return 1


def _weather(pref):
    if os.environ.get('SECRETARY_FORECAST_RESILIENCE_ENABLED','true').lower()!='false':
        from secretary_forecast import get_forecast
        return get_forecast(pref,now=_utc_now(),refresh=True)
    if pref.latitude is None or pref.longitude is None:
        return None
    response = weather_get("https://api.open-meteo.com/v1/forecast", params={
        "latitude": pref.latitude, "longitude": pref.longitude,
        "daily": "temperature_2m_max,temperature_2m_min,weather_code",
        "forecast_days": 8, "timezone": pref.timezone,
    }, timeout=(3, 8))
    response.raise_for_status()
    from secretary_forecast import extended
    today = _utc_now().replace(tzinfo=timezone.utc).astimezone(_tz(pref.timezone)).date()
    return {**extended(response.json(), today),'fetched_at':_utc_now().replace(tzinfo=timezone.utc).timestamp()}


def _weather_label(code):
    if code == 0: return "晴"
    if code in {1, 2, 3}: return "多云"
    if code in {45, 48}: return "雾"
    if code in {51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82}: return "有雨"
    if code in {71, 73, 75, 77, 85, 86}: return "有雪"
    if code in {95, 96, 99}: return "雷雨"
    return "天气变化"


def _agenda(user, local_date, tz):
    from flask import current_app
    if current_app.config.get('SECRETARY_AGENDA_ENABLED',True):
        from secretary_agenda import agenda
        now=_utc_now()
        if now.replace(tzinfo=timezone.utc).astimezone(tz).date()!=local_date:
            now=datetime.combine(local_date,datetime.min.time(),tz).astimezone(timezone.utc).replace(tzinfo=None)
        return agenda(user,'today',now=now)['message'].replace('今天的日程','今日安排',1)
    start = datetime.combine(local_date, datetime.min.time(), tz).astimezone(timezone.utc).replace(tzinfo=None)
    end = datetime.combine(local_date+timedelta(days=1), datetime.min.time(), tz).astimezone(timezone.utc).replace(tzinfo=None)
    bookings = MeetingBooking.query.filter(MeetingBooking.user_id == user.id,
        MeetingBooking.status == "confirmed", MeetingBooking.start_time >= start,
        MeetingBooking.start_time < end).order_by(MeetingBooking.start_time).limit(20).all()
    task_date = func.coalesce(SecretaryMemo.deadline_at, SecretaryMemo.due_at)
    memos = SecretaryMemo.query.filter(SecretaryMemo.user_id == user.id, SecretaryMemo.status == "open",
        or_(task_date.is_(None), task_date < end)).order_by(
            case((SecretaryMemo.priority == 'high',0),(SecretaryMemo.priority == 'normal',1),else_=2),
            task_date.is_(None), task_date, SecretaryMemo.id).limit(20).all()
    lines = ["今日安排"]
    if bookings:
        lines += [f"会议 {b.start_time.replace(tzinfo=timezone.utc).astimezone(tz):%H:%M}｜{b.title}" for b in bookings]
    for memo in memos:
        date = memo.deadline_at or memo.due_at
        label = '重要 · ' if memo.priority == 'high' else ''
        if date:
            label += (('逾期 · ' if memo.deadline_at else '提醒已到 · ') if date < start else '') + ('截止 ' if memo.deadline_at else '提醒 ') + date.replace(tzinfo=timezone.utc).astimezone(tz).strftime('%m-%d %H:%M')
        else:label += '未定时间'
        lines.append(f"待办 {label}｜{memo.text}")
    if not bookings and not memos: lines.append("今天暂时没有已记录的会议或备忘。")
    return "\n".join(lines)


def _schedule_for_user(user, pref, now):
    if not pref.enabled: return 0
    try: tz = _tz(pref.timezone)
    except SecretaryError: return 0
    local = now.replace(tzinfo=timezone.utc).astimezone(tz)
    bindings = _bindings(user) if pref.qq_enabled else []
    if not bindings and pref.email_enabled:
        from reminder_channel import recipient as _recipient
        if _recipient(user): bindings = [None]
    if not bindings: return 0
    from push_policy import profile, read, daily_at
    from push_jobs import schedule
    person=read(f'user:{user.id}')
    values=profile(user,pref)[0]
    values.update(morning_time=pref.morning_time,evening_time=pref.evening_time)
    count=schedule(user,pref,bindings,now,local,values,person)
    outbox = SecretaryDelivery.query.filter(SecretaryDelivery.event=='memo_reminder',SecretaryDelivery.memo_id == SecretaryMemo.id,
        SecretaryDelivery.user_id == user.id, SecretaryDelivery.source_version == SecretaryMemo.reminder_version)
    missing_target = or_(*(~outbox.filter_by(binding_id=binding.id if binding else None).exists()
                          for binding in bindings))
    due_memos = SecretaryMemo.query.filter(SecretaryMemo.user_id == user.id,
        or_(SecretaryMemo.status == "open",
            and_(SecretaryMemo.status == "done", SecretaryMemo.completion_source == "automatic")),
        SecretaryMemo.reminder_suppressed.is_(False), SecretaryMemo.due_at.isnot(None), SecretaryMemo.due_at <= now,
        SecretaryMemo.due_at > now-timedelta(hours=24)).order_by(
            missing_target.desc(), SecretaryMemo.due_at, SecretaryMemo.id).limit(20).all()
    for memo in due_memos if values['memo_enabled'] else []:
        choice=person.get('slots',{}).get(f'memo_reminder#{memo.id}#{_memo_version(memo)}')
        if choice=='skip' or choice=='later' and now<memo.due_at+timedelta(minutes=30):continue
        text = f"备忘提醒\n{memo.text}"
        for binding in bindings:
            key = f"memo:{memo.id}:{binding.id if binding else 'email'}:{_memo_version(memo)}"
            from secretary_channels import predecessor,retarget_unattempted_email
            previous = predecessor(SecretaryDelivery.query.filter_by(event='memo_reminder',memo_id=memo.id, user_id=user.id,
                source_version=_memo_version(memo)).order_by(SecretaryDelivery.id).with_for_update().all(),binding)
            if previous:retarget_unattempted_email(previous,binding,pref)
            if not previous and not _delivery_exists(key):
                count += _insert_delivery(user, binding, "memo_reminder", key, now, text, memo=memo)
    morning_at = daily_at(local.date(),'morning_brief',values,person,tz)
    if pref.morning_enabled and morning_at and morning_at <= local < morning_at+timedelta(hours=4):
        key = f"morning:{user.id}:{local.date().isoformat()}"
        def morning_text():
            text=f"早上好，{user.display_name or user.username}。\n"+_agenda(user,local.date(),tz)
            if values['weather_am'] and pref.location_name:
                try:
                    live=current_weather(user)['message'].splitlines()[0]
                    return dict(text=text,weather={'morning':live})
                except SecretaryError:
                    pass
            return text
        for binding in bindings:
            count += _daily_delivery(user,binding,'morning_brief',key+f":{binding.id if binding else 'email'}",
                morning_at.astimezone(timezone.utc).replace(tzinfo=None),pref,
                morning_text)
    evening_at = daily_at(local.date(),'weather_brief',values,person,tz)
    if pref.evening_enabled and evening_at and evening_at <= local < evening_at+timedelta(hours=4) and pref.location_name:
        key = f"weather:{user.id}:{local.date().isoformat()}"
        def weather_text():
            from secretary_forecast import ForecastUnavailable
            try:
                weather = _weather(pref)
                from secretary_outlook import build
                from secretary_weather_render import plain
                from flask import current_app
                meeting = False
                if current_app.config.get('SECRETARY_AGENDA_ENABLED',True):
                    from secretary_agenda import agenda
                    meeting = any(e['kind']=='meeting' for e in agenda(user,'tomorrow',now=now)['events'])
                report = build(weather,pref,local.date(),meeting)
                from secretary_weather_updates import official
                report['official'] = official(pref,local)
                if values['report']=='精简':
                    report.update(slots=[],notes=[],advice=report['advice'][:2])
                if values['agenda_enabled']:
                    from push_jobs import summary
                    report['advice'].insert(0,summary(user,pref,'weather_brief',local.date()))
                text = plain(report)
                meta = dict(state=weather.get('cache_state','fresh'),forecast_date=local.date().isoformat(),
                            fetched_at=weather.get('fetched_at'),report=report)
            except ForecastUnavailable as exc:
                if not exc.final:raise
                text=f"晚间天气｜{pref.location_name}\n天气更新失败，暂无有效缓存，未生成预报。"
                meta={'state':'unavailable','error_code':exc.code,'forecast_date':local.date().isoformat()}
            except Exception:
                text = f"晚间天气｜{pref.location_name}\n天气服务暂时不可用，稍后可再问我。"
                meta={'state':'unavailable','error_code':'WEATHER_INTERNAL_ERROR','forecast_date':local.date().isoformat()}
            return {'text':text,'weather':meta}
        for binding in bindings:
            from secretary_forecast import ForecastUnavailable
            try:
                count += _daily_delivery(user,binding,'weather_brief',key+f":{binding.id if binding else 'email'}",
                    evening_at.astimezone(timezone.utc).replace(tzinfo=None),pref,weather_text)
            except ForecastUnavailable:
                # A bounded transport cooldown is persisted separately. Leave
                # today's outbox key unused until data or final failure exists.
                continue
        from secretary_weather_updates import follow_up
        count += follow_up(user,pref,now,local,evening_at,bindings,key)
    return count


def schedule_daily(now=None, *, progress_lane='secretary'):
    now = now or _utc_now(); count = 0
    from secretary_repeats import generate
    generate(now)
    # Accounts without an active QQ binding have no delivery target. Their
    # default settings already exist (migration/first use); don't do two extra
    # queries per account every thirty seconds just to rediscover that fact.
    from models import MeetingPreference, NoticeAddress, EmailConfig
    users = User.query.filter(User.is_active_flag.is_(True), or_(
        QQUserBinding.query.filter(QQUserBinding.user_id == User.id,
            QQUserBinding.status == 'active').exists(),
        EmailConfig.query.filter(EmailConfig.owner_scope=="personal", EmailConfig.owner_user_id==User.id, EmailConfig.health_status=="ok").exists(),
        NoticeAddress.query.filter(NoticeAddress.user_id == User.id, NoticeAddress.team_id == User.team_id, NoticeAddress.email_enabled.is_(True)).exists(),
        MeetingPreference.query.filter(MeetingPreference.user_id == User.id,
            MeetingPreference.email_enabled.is_(True), MeetingPreference.email.isnot(None)).exists()))
    # Materialize active target user IDs before committing per user: PostgreSQL
    # destroys NO HOLD server-side cursors (yield_per) on the first commit().
    user_ids = [uid for uid, in users.with_entities(User.id).order_by(User.id).all()]
    for user_id in user_ids:
        user = db.session.get(User, user_id)
        if not user or not user.is_active:
            continue
        pref = get_or_create_preference(user)
        count += _schedule_for_user(user, pref, now)
        # Do not retain one user's delivery locks during the next user's weather I/O.
        db.session.commit()
        from worker_health import progress
        progress(progress_lane)
    db.session.commit()
    return count


def _memo_version(memo):
    if not memo: return None
    if memo.reminder_version: return memo.reminder_version
    return hashlib.sha256(json.dumps([memo.text, str(memo.due_at), str(memo.updated_at)], ensure_ascii=False).encode()).hexdigest()


def _pref_version(pref):
    if not pref: return None
    return hashlib.sha256(json.dumps([pref.timezone, pref.location_name, pref.latitude, pref.longitude,
        pref.morning_enabled, pref.morning_time, pref.evening_enabled, pref.evening_time,
        pref.temperature_drop_threshold], ensure_ascii=False).encode()).hexdigest()


def _invalid(row, now):
    # No fallback to an unversioned target: a deleted/rebound identity fails closed.
    user = db.session.get(User, row.user_id, populate_existing=True)
    binding = db.session.get(QQUserBinding, row.binding_id, populate_existing=True) if row.binding_id else None
    email_only = row.binding_id is None and row.target_openid == "" and row.status.startswith('email_')
    if not user or not user.is_active or (not email_only and (not binding or binding.status != "active" or binding.user_id != row.user_id or binding.account_id != row.account_id or binding.qq_openid != row.target_openid)):
        return "RECIPIENT_REVOKED"
    if not row.expires_at or row.expires_at <= now: return "DELIVERY_EXPIRED"
    if row.event == "memo_reminder":
        memo = db.session.get(SecretaryMemo, row.memo_id, populate_existing=True) if row.memo_id else None
        deliverable = memo and (memo.status == "open" or
            (memo.status == "done" and memo.completion_source == "automatic"))
        if not deliverable or memo.user_id != row.user_id or memo.reminder_suppressed or _memo_version(memo) != row.source_version:
            return "MEMO_SUPERSEDED"
        if memo.due_at and memo.due_at <= now-timedelta(hours=24):return 'MEMO_EXPIRED'
    elif row.event in {"morning_brief", "weather_brief"}:
        pref = db.session.get(SecretaryPreference, row.user_id, populate_existing=True)
        if not pref or _pref_version(pref) != row.source_version or not getattr(pref, "morning_enabled" if row.event == "morning_brief" else "evening_enabled"):
            return "PREFERENCES_CHANGED"
        if row.event == 'weather_brief':
            meta = json.loads(row.payload_json).get('weather',{})
            local = now.replace(tzinfo=timezone.utc).astimezone(_tz(pref.timezone))
            if meta.get('forecast_date') and meta['forecast_date'] != local.date().isoformat():
                return 'DELIVERY_EXPIRED'
            if meta.get('fetched_at') and local.timestamp()-meta['fetched_at']>21600:
                return 'DELIVERY_EXPIRED'
    elif row.event not in {'self_test','weekly','monthly','overdue','deadline'}: return "INVALID_EVENT"
    if row.event!='self_test':
        from push_jobs import gate
        reason=gate(row,db.session.get(SecretaryPreference,row.user_id),now)
        if reason:return reason
    return None


def migrate_legacy_deliveries():
    """One-time metadata backfill. Never sends, changes OAuth, or recreates sent jobs."""
    rows = SecretaryDelivery.query.filter(SecretaryDelivery.binding_id.is_(None)).all()
    for row in rows:
        binding = QQUserBinding.query.filter_by(user_id=row.user_id, account_id=row.account_id, qq_openid=row.target_openid, status="active").first()
        if not binding:
            if row.status in {"pending", "retry"}: row.status = "superseded"
            continue
        row.binding_id = binding.id
        if row.event == "memo_reminder":
            memo = next((m for m in SecretaryMemo.query.filter_by(user_id=row.user_id).all()
                if _delivery_key(f"memo:{m.id}:{binding.id}") == row.delivery_key), None)
            if memo and json.loads(row.payload_json).get("text") == f"备忘提醒\n{memo.text}":
                row.memo_id, row.source_version = memo.id, _memo_version(memo)
        else:
            row.source_version = _pref_version(db.session.get(SecretaryPreference, row.user_id))
        row.expires_at = row.scheduled_at + timedelta(hours=24 if row.event == "memo_reminder" else 4)
        if row.event == "memo_reminder" and not row.memo_id and row.status in {"pending", "retry"}:
            row.status = "superseded"
    db.session.commit()
    return len(rows)


def _text(row):
    from push_jobs import decorate, text_for
    from push_policy import CUSTOM
    text=text_for(row) if row.event in CUSTOM else _original_text(row)
    return decorate(row,text)


def _original_text(row):
    # A queued morning snapshot must not retain a subsequently deleted memo.
    if row.event == "morning_brief":
        user = db.session.get(User, row.user_id)
        pref = db.session.get(SecretaryPreference, row.user_id)
        tz = _tz(pref.timezone)
        day = row.scheduled_at.replace(tzinfo=timezone.utc).astimezone(tz).date()
        return f"早上好，{user.display_name or user.username}。\n" + _agenda(user, day, tz)
    return json.loads(row.payload_json).get("text", "")


def _send(row, sender):
    from qq_notifications import _openclaw_send
    target = type("SecretaryTarget", (), {"account_id": row.account_id, "target_openid": row.target_openid,
        "idempotency_key": row.delivery_key, "expires_at": min(row.expires_at, _utc_now() + timedelta(seconds=30))})()
    return sender(target, _text(row)) if sender else _openclaw_send(target, _text(row))


def _send_email(row, sender=None):
    import os, smtplib, ssl
    from email.message import EmailMessage
    from reminder_channel import recipient as _recipient
    from meeting_notifications import smtp_config
    user = db.session.get(User, row.user_id)
    address = _recipient(user)
    if not address: return False
    message = EmailMessage()
    cfg = smtp_config()
    if row.event == "weather_brief":
        from secretary_weather_render import compose
        compose(message,json.loads(row.payload_json))
    else:
        from push_policy import NAMES
        message["Subject"] = NAMES[row.event]
    message["From"], message["To"] = cfg["username"], address
    message["Message-ID"] = f"<secretary-{row.delivery_key}@notification.local>"
    if row.event != "weather_brief":
        message.set_content(_text(row)+( "\n\nQQ 消息未获成功回执，已切换邮件通知。" if row.target_openid else "\n\n已按个人秘书设置通过邮件通知。"))
    if sender: return sender(message) is True
    if not cfg["username"] or not cfg["password"]: return False
    # SMTP has no exactly-once receipt query. An exception after DATA is held unknown.
    with smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=10, context=ssl.create_default_context()) as smtp:
        smtp.login(cfg["username"], cfg["password"])
        return not smtp.send_message(message)


def recover_stale(now=None, lease_seconds=120):
    now = now or _utc_now()
    rows = SecretaryDelivery.query.filter(SecretaryDelivery.status.in_(["sending", "email_sending"]),
        or_(SecretaryDelivery.claimed_at < now-timedelta(seconds=lease_seconds), SecretaryDelivery.claimed_at.is_(None))).with_for_update(skip_locked=True).all()
    for row in rows:
        invalid = _invalid(row, now)
        if invalid: row.status, row.error_code = "superseded", invalid
        elif row.invocation_started_at is None:
            row.status = "email_pending" if row.status == "email_sending" else "retry"
            row.error_code = "CLAIM_RECOVERED"
        else:
            row.status = "email_unknown" if row.status == "email_sending" else "email_pending"
            row.error_code = "DELIVERY_UNKNOWN"
        row.scheduled_at = now
        row.claim_token = None
    db.session.commit()
    return len(rows)


@serialized('notification',busy_result=0)
def send_due(limit=5, sender=None, email_sender=None, now=None):
    from runtime_controls import notifications_paused
    if notifications_paused(): return 0
    now = now or _utc_now(); sent = 0
    from secretary_preferences import reconsider_deferred
    reconsider_deferred(SecretaryDelivery,now)
    recover_stale(now)
    deadline = time.monotonic()+20
    statuses = ["pending", "retry", "email_pending", "email_retry"]
    for _ in range(limit):
        if time.monotonic() >= deadline: break
        blocked = SecretaryPreference.query.filter(SecretaryPreference.user_id == SecretaryDelivery.user_id,
            or_(SecretaryPreference.enabled.is_(False),
                SecretaryPreference.qq_enabled.is_(False) & SecretaryPreference.email_enabled.is_(False),
                SecretaryDelivery.status.in_(['email_pending','email_retry']) & SecretaryPreference.email_enabled.is_(False))).exists()
        row = SecretaryDelivery.query.filter(~blocked, SecretaryDelivery.status.in_(statuses),
            SecretaryDelivery.scheduled_at <= now).order_by(SecretaryDelivery.scheduled_at, SecretaryDelivery.id).with_for_update(skip_locked=True).first()
        if not row: db.session.rollback(); break
        invalid = _invalid(row, now)
        if invalid:
            row.status, row.error_code = "superseded", invalid
            db.session.commit(); continue
        pref = get_or_create_preference(row.user)
        from secretary_preferences import delivery_after
        postponed=delivery_after(pref,now,row.event)
        if postponed>now:
            row.scheduled_at=postponed;row.error_code='PREFERENCE_DEFERRED';row.claimed_at=now
            db.session.commit();continue
        mail = row.status.startswith("email_") or not pref.qq_enabled
        token = str(uuid.uuid4()); row.status = "email_sending" if mail else "sending"
        row.claim_token, row.claimed_at, row.invocation_started_at = token, now, None
        row_id = row.id
        if mail: row.email_attempts += 1
        else: row.attempts += 1
        db.session.commit()
        # Second validity gate after the durable claim, immediately before invocation.
        row = SecretaryDelivery.query.filter_by(id=row_id, claim_token=token).with_for_update().first()
        if not row: db.session.rollback(); continue
        invalid = _invalid(row, _utc_now())
        if invalid:
            row.status, row.error_code, row.claim_token = "superseded", invalid, None
            db.session.commit(); continue
        pref = db.session.get(SecretaryPreference, row.user_id, populate_existing=True)
        if notifications_paused() or (pref and (not pref.enabled or not (pref.email_enabled if mail else pref.qq_enabled))):
            row.status, row.claim_token, row.scheduled_at = ('email_pending' if mail else 'pending'), None, _utc_now()+timedelta(seconds=30)
            db.session.commit(); continue
        # Reserve spacing while locking only this user's preferences, then
        # commit the invocation marker before any external transport.
        pref=SecretaryPreference.query.filter_by(user_id=row.user_id).populate_existing().with_for_update().first()
        gate_now=_utc_now();postponed=delivery_after(pref,gate_now,row.event,reserve=True)
        if postponed>gate_now:
            row.status='email_pending' if mail else 'pending';row.claim_token=None;row.scheduled_at=postponed
            row.error_code='PREFERENCE_DEFERRED'
            row.claimed_at=gate_now
            if mail:row.email_attempts=max(0,row.email_attempts-1)
            else:row.attempts=max(0,row.attempts-1)
            db.session.commit();continue
        from secretary_channels import email_already_invoked
        if mail and email_already_invoked(row):
            row.status='superseded';row.error_code='CHANNEL_ALREADY_ATTEMPTED';row.claim_token=None
            row.email_attempts=max(0,row.email_attempts-1)
            db.session.commit();continue
        row.invocation_started_at = _utc_now(); db.session.commit()
        try:
            result = _send_email(row, email_sender) if mail else _send(row, sender)
        except Exception:
            from qq_notifications import DeliveryResult
            result = None if mail else DeliveryResult(unknown=True, error_code="SECRETARY_DELIVERY_UNKNOWN")
        row = SecretaryDelivery.query.filter_by(id=row_id, claim_token=token,
            status="email_sending" if mail else "sending").with_for_update().first()
        if not row: db.session.rollback(); continue
        if mail:
            row.status = "email_sent" if result is True else "email_unknown" if result is None else "failed"
            row.error_code = None if result is True else "SECRETARY_EMAIL_UNKNOWN" if result is None else "SECRETARY_EMAIL_FAILED"
            if result is True: row.sent_at = _utc_now(); sent += 1
        elif result and getattr(result, "accepted", False) and getattr(result, "message_id", None):
            row.status, row.sent_at, row.provider_message_id, row.error_code = "sent", _utc_now(), result.message_id, None
            from push_jobs import mirror_email
            mirror_email(row)
            sent += 1
        else:
            row.error_code = getattr(result, "error_code", None) or "SECRETARY_QQ_SEND_FAILED"
            # Unknown QQ acceptance must never trigger another QQ send.
            pref = db.session.get(SecretaryPreference, row.user_id, populate_existing=True)
            row.status = "retry" if result and not result.unknown and result.retryable and row.attempts < 3 else ("email_pending" if not pref or pref.email_enabled else "failed")
            row.scheduled_at = _utc_now()+timedelta(seconds=min(300, 15*2**(row.attempts-1)) if row.status == "retry" else 1)
        row.claim_token = None; db.session.commit()
        from worker_health import progress
        progress('secretary')
    return sent


def run_once():
    # Recovery/delivery must proceed even if agenda/weather scheduling fails.
    try:
        from secretary_tasks import complete_due_memos
        complete_due_memos()
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.warning("secretary_auto_completion_failed")
    try:
        schedule_daily()
    except Exception:
        db.session.rollback()
        from flask import current_app
        current_app.logger.warning("secretary_schedule_failed")
    return send_due()
