"""HTTPS transactional delivery; response bodies and keys never reach logs."""
import os
from email.utils import getaddresses, parseaddr
import requests


class MailHTTPError(Exception):
    def __init__(self, code, *, retry=False, unknown=False):
        super().__init__(code)
        self.code, self.retry, self.unknown = code, retry, unknown


def provider():
    return os.environ.get('MEETING_EMAIL_PROVIDER','brevo').strip().lower()


def configured():
    name=provider()
    return bool(name in {'brevo','resend'} and os.environ.get(name.upper()+'_API_KEY','').strip()
                and parseaddr(os.environ.get('MEETING_EMAIL_FROM',''))[1])


def payload(message):
    name=provider()
    sender=os.environ.get('MEETING_EMAIL_FROM','').strip()
    to=[address for _,address in getaddresses(message.get_all('To',[])) if address]
    cc=[address for _,address in getaddresses(message.get_all('Cc',[])) if address]
    if not configured() or not to: raise MailHTTPError('HTTP_MAIL_CONFIG_INCOMPLETE')
    if name=='resend':
        result=dict(from_=sender,to=to,subject=str(message['Subject']),text=message.get_content())
        result['from']=result.pop('from_')
        if cc: result['cc']=cc
        return result
    display,email=parseaddr(sender)
    result={'sender':{'email':email,'name':display or '腾讯会议预约'},
            'to':[{'email':x} for x in to], 'subject':str(message['Subject']), 'textContent':message.get_content()}
    if cc: result['cc']=[{'email':x} for x in cc]
    return result


def send(saved_payload, key, name):
    if name not in {'brevo','resend'}: raise MailHTTPError('HTTP_MAIL_PROVIDER_INVALID')
    token=os.environ.get(name.upper()+'_API_KEY','').strip()
    if not token: raise MailHTTPError('HTTP_MAIL_CONFIG_INCOMPLETE')
    headers={'Content-Type':'application/json','Accept':'application/json'}
    if name=='resend':
        url='https://api.resend.com/emails'
        headers.update({'Authorization':'Bearer '+token,'Idempotency-Key':key})
    else:
        url='https://api.brevo.com/v3/smtp/email'
        headers['api-key']=token
    try:
        response=requests.post(url,json=saved_payload,headers=headers,timeout=(3,8),allow_redirects=False)
    except requests.ConnectTimeout:
        raise MailHTTPError('HTTP_MAIL_CONNECT_TIMEOUT',retry=True) from None
    except requests.RequestException:
        # Resend has documented 24-hour idempotency; Brevo ambiguous sends are held.
        raise MailHTTPError('HTTP_MAIL_RESULT_UNKNOWN',retry=name=='resend',unknown=name!='resend') from None
    try:
        status=response.status_code
        if status==429: raise MailHTTPError('HTTP_MAIL_RATE_LIMIT',retry=True)
        if status>=500:
            raise MailHTTPError('HTTP_MAIL_SERVER_ERROR',retry=name=='resend',unknown=name!='resend')
        if status in {401,403}: raise MailHTTPError('HTTP_MAIL_AUTH_OR_SENDER_REJECTED')
        if not 200<=status<300: raise MailHTTPError('HTTP_MAIL_REJECTED_'+str(status))
        try: data=response.json()
        except ValueError: data={}
        remote_id=data.get('id' if name=='resend' else 'messageId') if isinstance(data,dict) else None
        if not isinstance(remote_id,str) or not remote_id:
            raise MailHTTPError('HTTP_MAIL_RESULT_UNKNOWN',retry=name=='resend',unknown=name!='resend')
        return remote_id[:255]
    finally: response.close()
