"""One compact snapshot for QQ, multipart email and the private web view."""
from pathlib import Path
from jinja2 import Environment, FileSystemLoader, select_autoescape

templates = Environment(loader=FileSystemLoader(Path(__file__).parent/'templates'),
                        autoescape=select_autoescape(['html']))


def plain(r):
    rows = ['🌙 '+r['location']+' · '+r['summary']]
    if r.get('official'):
        rows.insert(0,'官方预警｜'+r['official']['text'])
    if r['risks']:
        rows.append('风险研判｜'+'；'.join(r['risks']))
    for name,c in zip(('明天','后天'),r['cards']):
        rows.append(' · '.join([name+' '+c['date'],c['label'],c['temp'],*c['extra']]))
    if r['trend']: rows.append('后天较明天 '+r['trend'])
    if r['slots']: rows.append('  '.join(' '.join(s) for s in r['slots']))
    if r['notes']: rows.append(' · '.join(r['notes']))
    rows.extend(r['advice'])
    if r['prepare']: rows.append('今晚准备｜'+'、'.join(r['prepare']))
    if r['footer']: rows.append(r['footer'])
    return '\n'.join(rows)


def html(report):
    return templates.get_template('secretary_outlook.html').render(r=report)


def compose(message, payload):
    report = payload.get('weather',{}).get('report')
    subject = (report['location']+'｜'+report['summary']) if report else '晚间天气'
    if report and report.get('official'):
        subject = '官方预警｜'+report['official']['text']
    message['Subject'] = ' '.join(subject.split())[:100]
    message.set_content(payload['text'])
    if report:
        message.add_alternative(html(report),subtype='html')
