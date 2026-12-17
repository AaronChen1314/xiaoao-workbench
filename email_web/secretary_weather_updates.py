"""Opt-in evening follow-ups. The durable outbox owns all transport and receipts."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path


def official(pref, local):
    """Optional trusted server-side export. Never treat forecast codes as bulletins."""
    root = os.environ.get('SECRETARY_OFFICIAL_WEATHER_DIR')
    if not root:
        return None
    try:
        path = Path(root)/'active.json'
        if path.stat().st_size > 262144:
            return None
        records = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(records,list):
            return None
        candidates = []
        for item in records:
            if not isinstance(item,dict) or item.get('location')!=pref.location_name:
                continue
            level = item.get('level')
            if level not in ('蓝色','黄色','橙色','红色'):
                continue
            if not all(isinstance(item.get(k),str) and 0<len(item[k])<=60 for k in ('issuer','title')):
                continue
            issued = datetime.fromisoformat(item['issued'])
            expires = datetime.fromisoformat(item['expires'])
            if issued <= local < expires and local-issued < timedelta(hours=24):
                rank = ('蓝色','黄色','橙色','红色').index(level)+1
                candidates.append((rank, f"{item['issuer']} · {item['title']}（{level}，至{expires.astimezone(local.tzinfo):%m/%d %H:%M}）"))
        if candidates:
            rank,text = max(candidates)
            return dict(rank=rank,text=text)
    except (OSError,ValueError,KeyError,TypeError,OverflowError):
        return None


def change(old, new):
    before = old.get('official') or {}
    after = new.get('official') or {}
    if after.get('rank',0)>before.get('rank',0):
        return '官方预警更新 · '+after['text']
    if new['severity']>old.get('severity',0):
        return '风险升高 · '+new['summary']
    for index,(a,b) in enumerate(zip(old.get('signals',[]),new.get('signals',[]))):
        if a['kind']!=b['kind']:
            continue
        name = ('明天','后天')[index]
        if b['low']<=a['low']-5:
            return f"{name}预报下调至 {b['low']:g}℃，准备保暖衣物"
        if a['pop'] is not None and b['pop'] is not None and a['pop']<40 and b['pop']>=75:
            return name+'降水概率明显上升，提前备好雨具'
    return None


def follow_up(user,pref,now,local,evening_at,bindings,key):
    from push_policy import profile
    if not profile(user,pref)[0]['followup_enabled'] and str(user.id) not in os.environ.get('SECRETARY_WEATHER_FOLLOWUP_USERS','').split(','):
        return 0
    if local < evening_at+timedelta(minutes=30) or local.minute%30>=2:
        return 0
    from secretary import _daily_delivery, _pref_version
    from secretary_channels import daily_candidates
    from secretary_forecast import get_forecast, ForecastUnavailable
    from secretary_outlook import build
    from secretary_weather_render import plain
    from secretary_preferences import delivery_after
    if delivery_after(pref,now,'weather_brief')>now:
        return 0
    extra = key+':change'
    if daily_candidates(user,'weather_brief',extra+':email').first():
        return 0
    rows = daily_candidates(user,'weather_brief',key+':email').all()
    sent = [r for r in rows if r.sent_at and r.source_version==_pref_version(pref)]
    if not sent:
        return 0
    old = json.loads(sent[0].payload_json).get('weather',{}).get('report')
    if not old:
        return 0
    try:
        data = get_forecast(pref,now=now)
        current = build(data,pref,local.date())
    except (ForecastUnavailable,ValueError):
        return 0
    current['official'] = official(pref,local)
    summary = change(old,current)
    if not summary:
        return 0
    current.update(summary=summary,update=True)
    payload = dict(text=plain(current),weather=dict(state=data['cache_state'],report=current,
                   forecast_date=local.date().isoformat(),fetched_at=data['fetched_at']))
    return sum(_daily_delivery(user,b,'weather_brief',extra+f":{b.id if b else 'email'}",
               now,pref,lambda:payload) for b in bindings if any(r.binding_id==(b.id if b else None) for r in sent))
