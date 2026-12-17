"""Keep logical reminders across channel changes without reusing receipts."""
def predecessor(rows, binding):
    from models import db, QQUserBinding
    for row in rows:
        if row.binding_id == (binding.id if binding else None) and bool(row.target_openid) == bool(binding):
            return row
    for row in rows:
        if binding and not row.target_openid:
            return row
        if not binding:
            target=db.session.get(QQUserBinding,row.binding_id) if row.binding_id else None
            valid=target and target.status=='active' and target.user_id==row.user_id and target.account_id==row.account_id and target.qq_openid==row.target_openid
            # Retain completed/uncertain receipts, even if a binding changed.
            if valid or row.invocation_started_at or row.sent_at or row.attempts or row.email_attempts:
                return row
    return None


def retarget_unattempted_email(row, binding, pref):
    if (binding and not pref.email_enabled and not row.target_openid
            and row.status in {'email_pending','email_retry'}
            and not row.invocation_started_at and not row.sent_at
            and row.attempts==0 and row.email_attempts==0):
        row.binding_id=binding.id;row.account_id=binding.account_id;row.target_openid=binding.qq_openid
        row.status='pending';row.error_code=None;row.claim_token=None;row.claimed_at=None
        # Preserve its durable key: no transport has ever used it.


def daily_candidates(user, event, key):
    from models import SecretaryDelivery,QQUserBinding
    from secretary import _delivery_key
    base=key.rsplit(':',1)[0]
    targets=['email']+[str(value[0]) for value in QQUserBinding.query.with_entities(QQUserBinding.id).filter_by(user_id=user.id).all()]
    return SecretaryDelivery.query.filter(SecretaryDelivery.user_id==user.id,
        SecretaryDelivery.event==event,SecretaryDelivery.delivery_key.in_([_delivery_key(base+':'+target) for target in targets]))


def email_already_invoked(row):
    from models import SecretaryDelivery
    query=SecretaryDelivery.query.filter(SecretaryDelivery.user_id==row.user_id,
        SecretaryDelivery.event==row.event,SecretaryDelivery.id!=row.id,
        SecretaryDelivery.email_attempts>0,SecretaryDelivery.invocation_started_at.isnot(None))
    if row.event in {'memo_reminder','deadline'}:
        query=query.filter(SecretaryDelivery.memo_id==row.memo_id,SecretaryDelivery.source_version==row.source_version)
    elif row.event in {'morning_brief','weather_brief','weekly','monthly','overdue'}:
        # Daily expiry retains the original schedule through quiet-hour defers.
        query=query.filter(SecretaryDelivery.source_version==row.source_version,SecretaryDelivery.expires_at==row.expires_at)
    else:
        return False
    return query.first() is not None
