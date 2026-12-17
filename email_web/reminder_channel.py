"""Use the user's own team, never the operator's temporary browser scope."""
def resolve(user):
    from models import db, NoticeAddress, MeetingPreference, EmailConfig
    if not user or not user.is_active:
        return "", "账号不可用"
    address = db.session.get(NoticeAddress, (user.team_id, user.id)) if user.team_id else None
    if address is None:
        address = db.session.get(MeetingPreference, user.id)
    if address is not None:
        email = (address.email or "").strip()
        if not email:
            return "", "尚未设置通知邮箱"
        return email, "" if address.email_enabled else "通知邮箱已停用"
    if user.is_independent_user:
        box=EmailConfig.query.filter_by(owner_scope="personal",owner_user_id=user.id).first()
        if box:
            issue={"ok":"","untested":"邮箱连接尚未验证","auth_failed":"邮箱授权失败，请更新授权码"}
            return box.email_address,issue.get(box.health_status,"邮箱连接异常，请重新测试")
    return "", "尚未设置通知邮箱"


def recipient(user):
    email,issue=resolve(user)
    return "" if issue else email


def details(user):
    from meeting_notifications import smtp_config
    email,issue=resolve(user)
    if issue:
        return email,issue
    cfg=smtp_config()
    if not cfg["username"] or not cfg["password"]:
        return email,"系统发信授权未配置，请联系管理员"
    return email,""
