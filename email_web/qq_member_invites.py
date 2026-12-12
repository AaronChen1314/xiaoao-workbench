"""Single-use QQ member invitations claimed through QQ's friend event."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
import re
import secrets
from urllib.parse import urlsplit

import requests
from sqlalchemy.exc import IntegrityError

import models


_INVITE_COMMAND = re.compile(
    r"将\s*QQ\s*账号为\s*([1-9][0-9]{4,11})\s*的用户\s*[，,]\s*"
    r"姓名为\s*([^\r\n]{1,120}?)\s*添加至小奥同学[。！!]?",
    re.IGNORECASE,
)
_INVITE_TOKEN = re.compile(r"xo_[A-Za-z0-9_-]{27}")


class InvitationError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def parse_invite_command(text):
    match = _INVITE_COMMAND.fullmatch(text)
    return (match[1], match[2].strip()) if match and match[2].strip() else None


def _now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _official_share_url(token):
    appid = os.environ.get("QQBOT_APP_ID")
    secret = os.environ.get("QQBOT_CLIENT_SECRET")
    if not (appid and secret):
        raise InvitationError("请先配置 QQ 机器人凭据。", 503)
    try:
        with requests.Session() as session:
            response = session.post(
                "https://api.bot.qq.com/app/getAppAccessToken",
                json={"appId": appid, "clientSecret": secret}, timeout=8, allow_redirects=False,
            )
            response.raise_for_status()
            access_token = response.json()["access_token"]
            response = session.post(
                "https://api.bot.qq.com/v2/generate_url_link",
                json={"callback_data": token}, headers={"Authorization": f"QQBot {access_token}"},
                timeout=8, allow_redirects=False,
            )
            response.raise_for_status()
            url = response.json()["data"]["url"]
            target = urlsplit(url)
            if target.scheme != "https" or target.hostname != "qun.qq.com" or target.username or target.password:
                raise ValueError("unexpected QQ sharing origin")
    except (requests.RequestException, ValueError, KeyError, TypeError):
        raise InvitationError("QQ 暂时无法生成分享链接，请检查机器人配置。", 502) from None
    return url


def issue_invitation(actor, qq_number, display_name):
    if not actor.is_active or not actor.is_system_admin:
        raise InvitationError("只有管理员可以邀请新成员。", 403)
    db = models.db
    if models.User.query.filter_by(username=qq_number).first():
        raise InvitationError("该账号已经存在，请在成员管理中查看。")
    now = _now()
    account_id = os.environ.get("XIAOAO_QQ_ACCOUNT_ID", "default")
    row = models.QQMemberInvitation.query.filter_by(qq_number=qq_number).first()
    if row and row.openid and now < row.expires_at:
        raise InvitationError("对方已领取邀请，请让对方在 QQ 私聊发送「你好」。")
    token = "xo_" + secrets.token_urlsafe(20)
    # Ask QQ before holding a database write lock.
    url = _official_share_url(token)
    fields = {
        "display_name": display_name, "token_hash": sha256(token.encode()).hexdigest(),
        "account_id": account_id, "openid": None, "created_by_id": actor.id,
        "expires_at": now + timedelta(hours=24),
    }
    try:
        if row:
            changed = models.QQMemberInvitation.query.filter_by(
                id=row.id, token_hash=row.token_hash, openid=row.openid, activated_at=None,
            ).update(fields)
            if changed != 1:
                raise InvitationError("邀请状态已更新，请刷新后重试。")
        else:
            db.session.add(models.QQMemberInvitation(qq_number=qq_number, **fields))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        raise InvitationError("该账号已存在有效邀请。") from None
    return url


def claim_friend_invitation(account_id, openid, callback_data):
    if not isinstance(callback_data, str) or not _INVITE_TOKEN.fullmatch(callback_data):
        return False
    token_hash = sha256(callback_data.encode()).hexdigest()
    q = models.QQMemberInvitation.query.filter_by(
        account_id=account_id, token_hash=token_hash, activated_at=None,
    ).filter(models.QQMemberInvitation.expires_at > _now())
    try:
        changed = q.filter_by(openid=None).update({"openid": openid})
        # A replay from the same recipient leaves the original claim in place.
        claimed = changed == 1 or q.filter_by(openid=openid).first() is not None
        models.db.session.commit()
        return claimed
    except IntegrityError:
        models.db.session.rollback()
        return False


def activate_greeting(account_id, openid):
    db = models.db
    row = models.QQMemberInvitation.query.filter_by(account_id=account_id, openid=openid).first()
    if not row:
        return None
    binding = models.QQUserBinding.query.filter_by(account_id=account_id, qq_openid=openid).first()
    if row.activated_at:
        if binding and binding.user_id == row.user_id and binding.status == "active" and binding.user.is_active:
            return "你好，你的账号已绑定。"
        return None
    now = _now()
    if row.expires_at <= now:
        return "这份邀请已过期，请联系管理员重新邀请。"
    if binding or models.User.query.filter_by(username=row.qq_number).first():
        return "当前账号已有记录，请联系管理员核对。"
    creator = db.session.get(models.User, row.created_by_id)
    if not creator or not creator.is_active or not creator.is_system_admin:
        return "这份邀请已停用，请联系管理员。"
    try:
        changed = models.QQMemberInvitation.query.filter_by(id=row.id, activated_at=None).filter(
            models.QQMemberInvitation.expires_at > now,
        ).update({"activated_at": now})
        if changed != 1:
            db.session.rollback()
            return "邀请正在处理，请稍后再发一次「你好」。"
        member = models.User(username=row.qq_number, display_name=row.display_name, role="user",
                             parent_admin_id=creator.id, registration_source="qq_invitation")
        db.session.add(member)
        db.session.flush()
        row.user_id = member.id
        db.session.add(models.QQUserBinding(
            account_id=account_id, qq_openid=openid, user_id=member.id, status="active",
            approved_at=now, approved_by_id=creator.id,
        ))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return "当前账号已有记录，请联系管理员核对。"
    return f"你好，{member.display_name}。你的普通用户账号已绑定。"
