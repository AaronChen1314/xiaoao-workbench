"""Decision rules for local calendar days. Never infer hourly timing from daily data."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

SNOW = {71,73,75,77,85,86}
STORM = {95,96,99}
ICE = {56,57,66,67}
RAIN = {51,53,55,61,63,65,80,81,82} | ICE | STORM


def condition(code):
    if code in STORM: return '⛈ 雷雨'
    if code in ICE: return '🌧 冻雨'
    if code in SNOW: return '❄ 降雪'
    if code in {65,82}: return '🌧 强降雨'
    if code in RAIN: return '🌦 有雨'
    if code in {45,48}: return '🌫 雾'
    return {0:'☀ 晴',1:'🌤 晴间多云',2:'⛅ 多云',3:'☁ 阴'}[code]


def wet(hour):
    return hour['code'] in RAIN | SNOW or (hour.get('mm') or 0)>0


def describe(day):
    d = date.fromisoformat(day['date'])
    name = f"{d:%m/%d} 周{'一二三四五六日'[d.weekday()]}"
    if 'night_temperature' in day:
        label = day['day_description']+' / '+day['night_description']
        return dict(date=name,label=label,temp=f"昼 {day['day_temperature']}° · 夜 {day['night_temperature']}°",extra=[])
    extra = []
    if 'feel_min' in day and 'feel_max' in day:
        extra.append(f"体感 {day['feel_min']:g}～{day['feel_max']:g}°")
    if 'pop' in day: extra.append(f"降水 {day['pop']:g}%")
    if 'wind' in day: extra.append(f"最大风速 {day['wind']:g} km/h")
    return dict(date=name,label=condition(day['code']),temp=f"{day['low']:g}～{day['high']:g}℃",extra=extra)


def risks(day, previous):
    codes = {day.get('code')} | {h['code'] for h in day.get('hours',[])}
    label = describe(day)['label']
    low = day.get('low',day.get('night_temperature'))
    high = day.get('high',day.get('day_temperature'))
    drop = previous.get('low',previous.get('night_temperature')) - low
    rules = [
        (codes & STORM or '雷' in label,3,'雷电','户外活动改期'),
        (codes & ICE or '冻雨' in label,3,'冻雨','避免骑行'),
        (day.get('rain',0)>=50 and codes & RAIN or '暴雨' in label,3,'暴雨风险','绕开低洼路段'),
        (codes & {65,82},2,'强降雨','避开积水路段'),
        (day.get('wind',0)>=39 or '大风' in label,2,'大风','避开临时搭建物'),
        (high>=35,3 if high>=40 else 2,'高温','避开午后户外运动'),
        (codes & SNOW or '雪' in label,3 if 75 in codes or '暴雪' in label else 2,'降雪','穿防滑鞋'),
        (low<=0 and ('雨' in label or '雪' in label or codes & (RAIN|SNOW)),2,'路面可能结冰','通勤优先公共交通'),
        (drop>=8 and low<=4,2,'寒潮风险','备好厚外套'),
        (codes & {45,48} or '雾' in label,2,'雾天能见度低','出发前确认路况'),
        ((day.get('aqi') or 0)>150,2,'空气污染风险','运动改在室内'),
    ]
    return sorted([(level,title,action) for match,level,title,action in rules if match],reverse=True)


def risk_lines(alerts, pair):
    """Combine the same hazard across both dates, retaining timing where supported."""
    groups = {}
    for level,i,title,action in alerts:
        hours = pair[i].get('hours',[])
        when = ('明天','后天')[i]
        codes = {'雾天能见度低':{45,48},'雷电':STORM,'降雪':SNOW,'冻雨':ICE,'强降雨':{65,82}}.get(title,set())
        hits = [h['hour'] for h in hours if h['code'] in codes]
        if len(hours)==24 and hits and hits[-1]-hits[0]+1==len(hits):
            when += f" {hits[0]:02}–{hits[-1]+1:02}时"
        groups.setdefault((title,action),[]).append(when)
    lines = []
    for (title,action),times in groups.items():
        span = '、'.join(times).replace('–24时、后天 00–','时至后天')
        if title=='雾天能见度低':
            title,action = '有雾','出门查路况'
        lines.append(span+' '+title+'，'+action)
    return lines[:3]


def hourly(day, pref, work):
    hours = day.get('hours',[])
    by = {h['hour']:h for h in hours}
    slots, notes = [], []
    for title, time in [('早晨',7),('午间',12),('傍晚',18),('夜间',22)]:
        if time in by:
            h = by[time]
            slots.append([f'{title} {time:02}:00',condition(h['code']),f"{h['temp']:g}°"])
    if work:
        start = int((pref.work_start or '09:00')[:2])
        end = int((pref.work_end or '18:00')[:2])
        for title, period in [('上班',[start-1,start]),('下班',[end,end+1])]:
            hits = [by[t] for t in period if t in by and wet(by[t])]
            if hits:
                notes.append(title+('有雪' if any(h['code'] in SNOW for h in hits) else '有降水'))
            elif all(t in by and by[t].get('pop') is not None and by[t]['pop']<30 for t in period):
                notes.append(title+'降水概率低')
    if len(by)==24:
        cold, hot = [fn(hours,key=lambda h:h['temp']) for fn in (min,max)]
        if cold['temp']!=hot['temp']:
            notes.append(f"最冷 {cold['hour']:02}时 · 最暖 {hot['hour']:02}时")
        spans = []
        for t in range(24):
            if wet(by[t]):
                if spans and spans[-1][1]==t: spans[-1][1]+=1
                else: spans.append([t,t+1])
        if spans:
            notes.insert(0,'预计降水 '+('间歇持续' if len(spans)>3 else '、'.join(f'{a:02}–{b:02}时' for a,b in spans)))
    return slots,notes


def window(day):
    by = {h['hour']:h for h in day.get('hours',[])}
    def good(h):
        return (h and not wet(h) and h['code']<=3 and 5<=h['temp']<=30 and
                h.get('pop') is not None and h['pop']<30 and h.get('wind') is not None and h['wind']<25)
    choices = [t for t in range(7,18) if all(good(by.get(k)) for k in (t,t+1))]
    if choices:
        t = min(choices,key=lambda t:abs(20-by[t]['temp'])+by[t]['pop']/5)
        return f'{t:02}:00–{t+2:02}:00'


def build(data, pref, today, meeting=False):
    days = {d['date']:d for d in data.get('future') or [data['tomorrow']]}
    dates = [(today+timedelta(days=i)).isoformat() for i in range(1,8)]
    if data['date']!=today.isoformat() or dates[0] not in days:
        raise ValueError('FORECAST_DATE')
    a, b = days[dates[0]], days.get(dates[1])
    work = str(date.fromisoformat(dates[0]).weekday()) in (pref.work_days or '0,1,2,3,4').split(',')
    slots, notes = hourly(a,pref,work)
    pair = [a,b] if b else [a]
    cards = [describe(d) for d in pair]
    threshold = float(pref.temperature_drop_threshold)
    hazards = [risks(d,prev) for d,prev in zip(pair,[data,a])]
    alerts = sorted([(level,i,title,action) for i,items in enumerate(hazards)
                     for level,title,action in items],key=lambda r:(-r[0],r[1]))
    low, high = ('low','high') if 'low' in a else ('night_temperature','day_temperature')
    temp = a.get('feel_min',a[low])
    def damp(d):
        return (any(c in describe(d)['label'] for c in '雨雪') or d.get('pop',0)>=50 or
                d.get('rain',0)>0 or any(wet(h) for h in d.get('hours',[])))
    wet_day = damp(a)
    trend = ''
    if b:
        delta = b[high]-a[high]
        trend = ('最高温' if high=='high' else '白天气温') + (f" {'↑' if delta>0 else '↓'}{abs(delta):g}℃" if delta else '持平')
        if a[low]!=b[low]:
            trend += (' · 最低温' if low=='low' else ' · 夜温') + f' {b[low]-a[low]:+g}℃'
    drop = data[low]-a[low] >= threshold
    turn = ''
    if b and cards[0]['label']!=cards[1]['label']:
        label = b.get('day_description') or cards[1]['label'].split(' ')[-1]
        turn = '后天'+('有雾' if label=='雾' else label)
    if b and wet_day and not damp(b) and b.get('code') in {0,1}:
        turn = '后天转晴'
    if alerts:
        _,i,title,action = alerts[0]
        summary = ('明天','后天')[i]+title+'，'+action
        if not i and title=='降雪' and '上班有雪' in notes:
            summary = '明天早高峰有雪，注意防滑'
            notes.remove('上班有雪')
    elif drop:
        summary = '明天'+('夜间气温' if low!='low' else '最低温')+'将明显下降，出门加件外套'
    elif wet_day:
        summary = '明天上班带伞' if '上班有降水' in notes else '明天有降水可能，出门带伞'
    elif b and damp(b):
        summary = '后天可能有降水，户外安排优先放在明天'
    elif b and abs(b[high]-a[high])>=3:
        summary = '后天'+trend.split(' · ')[0]+('，适当减衣' if delta>0 else '，备好外套')
    else:
        summary = '明天早晚偏凉，带件外套' if temp<16 else '明天可轻装出门，长时间外出记得补水'
    if turn and '后天' not in summary and len(summary+turn)<=18: summary += '，'+turn
    if '上班带伞' in summary:
        notes.remove('上班有降水')
    if drop and not alerts and wet_day:
        summary = '明天气温明显下降，带伞加衣'+('，'+turn if turn else '')
    prepare = []
    outfit = ('羽绒服＋保暖内搭' if temp<=3 else '厚外套＋针织衫' if temp<=10 else
              '薄外套＋长袖' if temp<=18 else '轻薄透气短袖')
    advice = ['穿衣 · '+outfit]
    if temp<=3: prepare += ['围巾手套','保暖外套','厚袜']
    if wet_day: prepare = ['防滑鞋' if a[low]<=0 else '折叠伞','核对出行路线']+prepare+['防水包套']
    if a[high]>=30: prepare += ['水杯','遮阳帽','防晒用品']
    if hazards[0] or wet_day:
        advice.append(('通勤' if work else '出行')+' · '+('提前核对公共交通班次' if wet_day else hazards[0][0][2]))
        if meeting: prepare.insert(0,'确认会议时间及参会方式')
    elif work: advice.append('通勤 · '+('早晚温差大，分层穿搭' if a[high]-a[low]>=10 else '步行接驳可按平时安排'))
    if b and wet_day and not damp(b) and not hazards[1] and b.get('code') in {0,1,2}:
        advice.append('晾晒 · 留到后天白天')
    for i,d in enumerate(pair):
        if not hazards[i] and (best:=window(d)):
            advice.append('户外 · '+('明天','后天')[i]+' '+best+' 较适宜')
            break
    if len(advice)<3 and hazards[0]: advice.append('运动 · 优先室内')
    if len(advice)<3 and wet_day: advice.append('洗车 · 等降水结束后再安排')
    if len(advice)<3 and not wet_day and a.get('code') in {0,1,2}: advice.append('外出 · 长时间在户外可带遮阳帽')
    footer = ''
    if data.get('fetched_at'):
        stamp = datetime.fromtimestamp(data['fetched_at'],ZoneInfo(pref.timezone))
        footer = f'更新于 {stamp:%m/%d %H:%M}'
    if data.get('source'): footer += ' · 来源：'+data['source']
    if data.get('cache_state')=='cached': footer += ' · 缓存预报'
    if not b: footer += ' · 后天预报暂缺'
    return dict(signals=[dict(kind=low,low=d[low],pop=d.get('pop')) for d in pair],
        location=pref.location_name,summary=summary,cards=cards,trend=trend,slots=slots,notes=notes,
        risks=risk_lines(alerts,pair),
        severity=max((r[0] for r in alerts),default=0),advice=advice[:5],prepare=list(dict.fromkeys(prepare))[:4],footer=footer.strip(' ·'))
