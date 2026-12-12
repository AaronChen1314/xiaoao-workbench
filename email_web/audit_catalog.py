"""Centralized audit catalog, module inference, role formatting, and secret redaction."""
from __future__ import annotations

import re

MODULE_LABELS: dict[str, str] = {
    "auth": "认证登录",
    "onboarding": "首次初始化",
    "account": "个人中心",
    "mail": "邮件获取",
    "meeting": "腾讯会议",
    "secretary": "个人秘书",
    "formula": "公式识别",
    "team": "团队管理",
    "admin": "后台管理",
    "backup": "备份维护",
    "qq": "QQ 助手",
    "research": "科研工具",
    "other": "其他",
}

ACTION_LABELS: dict[str, str] = {
    "login": "登录",
    "login_failed": "登录失败",
    "logout": "退出登录",
    "login_anomaly": "异常登录",
    "user_signup": "普通用户注册",
    "team_admin_signup": "申请团队管理员",
    "team_admin_resubmit": "重提团队管理员申请",
    "team_admin_upgrade_request": "申请升级团队管理员",
    "team_admin_approved": "通过团队管理员申请",
    "team_admin_rejected": "驳回团队管理员申请",
    "complete_onboarding": "完成初始化设置",
    "personal_mail_bind": "绑定个人邮箱",
    "personal_meeting_bind": "绑定个人腾讯会议",
    "update_profile": "更新个人资料",
    "change_password": "修改或设置密码",
    "fetch_code": "提取验证码",
    "fetch_blocked": "提取限流/保护拦截",
    "test_email": "测试邮箱连接",
    "add_email": "新增平台邮箱",
    "delete_email": "删除平台邮箱",
    "assign_email_owner": "分配邮箱归属",
    "update_email_auth_code": "更新邮箱授权码",
    "permission_grant": "授予邮箱权限",
    "permission_revoke": "撤销邮箱权限",
    "member_permissions_update": "更新成员细粒度权限",
    "permission_template": "应用权限模板",
    "meeting_book": "预约腾讯会议",
    "meeting_create": "创建腾讯会议",
    "meeting_instant": "发起立即会议",
    "meeting_update": "修改腾讯会议",
    "meeting_cancel": "取消腾讯会议",
    "meeting_series_create": "创建周期会议",
    "meeting_series_cancel": "取消周期会议",
    "meeting_access_grant": "开放会议预约权限",
    "meeting_access_revoke": "关闭会议预约权限",
    "meeting_access_bulk_grant": "批量开放会议预约权限",
    "meeting_access_bulk_revoke": "批量关闭会议预约权限",
    "meeting_auth_access_grant": "开放会议授权权限",
    "meeting_auth_access_revoke": "关闭会议授权权限",
    "meeting_auth_access_bulk_grant": "批量开放会议授权权限",
    "meeting_auth_access_bulk_revoke": "批量关闭会议授权权限",
    "oauth_start": "发起会议扫码授权",
    "secretary_memo_create": "创建秘书备忘",
    "secretary_memo_update": "修改秘书备忘",
    "secretary_memo_complete": "完成/归档秘书备忘",
    "secretary_memo_delete": "删除秘书备忘",
    "secretary_preferences_update": "更新个人秘书偏好",
    "formula_recognize": "公式识别请求",
    "formula_quota_bulk": "调整公式识别额度",
    "quota_reset_manual_set": "设置额度上次重置时间",
    "quota_reset_manual_clear": "清除额度上次重置时间",
    "quota_reset_hard_set": "设置硬重置倒计时",
    "quota_reset_hard_clear": "关闭或清除硬重置倒计时",
    "team_invite_create": "生成团队邀请码",
    "team_invite_update": "修改团队邀请码",
    "team_invite_reset": "重置团队邀请码",
    "team_invite_disable": "停用团队邀请码",
    "team_invite_delete": "删除团队邀请码",
    "join_team_via_code": "通过邀请码加入团队",
    "team_join_request": "提交入队申请",
    "team_join_cancel": "撤销入队申请",
    "team_join_approve": "审核通过入队申请",
    "team_join_reject": "驳回入队申请",
    "team_admin_invite_created": "发出管理员邀请",
    "team_admin_invite_reissued": "重发管理员邀请",
    "team_admin_invite_revoked": "撤销管理员邀请",
    "team_admin_invite_accepted": "激活管理员账号",
    "team_handoff": "调整主备管理员",
    "member_organization_change": "调整成员角色或团队",
    "member_roster_import": "批量导入成员",
    "import_users": "批量导入用户",
    "add_user": "新增成员",
    "delete_user": "删除成员",
    "edit_user_profile": "更新成员资料备注",
    "update_admin_note": "更新系统管理员内部备注",
    "bulk_users_enable": "批量启用成员",
    "bulk_users_disable": "批量停用成员",
    "bulk_users_note": "批量更新成员说明",
    "add_admin": "新增团队管理员",
    "delete_admin": "删除团队管理员",
    "set_admin_active": "调整管理员状态",
    "set_admin_password": "设置管理员初始密码",
    "set_alert_email": "设置告警邮箱",
    "account_activation_export": "导出账号激活链接",
    "notifications_pause": "暂停全局通知",
    "notifications_resume": "恢复全局通知",
    "notification_retry": "重试失败通知",
    "export_backup": "导出完整备份",
    "export_compact_backup": "导出精简备份",
    "restore_backup": "恢复数据备份",
    "local_stack_backup": "云端全栈加密备份",
    "qq_bind": "绑定 QQ 助手",
    "qq_unbind": "解绑 QQ 助手",
    "qq_assistant": "QQ 助手操作",
}

_SENSITIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"postgres(?:ql)?://[^\s\"']+", re.I), "[database-url-redacted]"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._\-~+/=]{8,}\b", re.I), "Bearer [token-redacted]"),
    (re.compile(r"\b(?:github_pat_|ghp_|gho_|ghu_|ghs_|sk-)[A-Za-z0-9_\-]{8,}\b"), "[token-redacted]"),
    (
        re.compile(
            r"(?i)\b(password|passwd|pwd|auth_code|secret_id|secret_key|api_key|access_token|refresh_token|token|authorization)\b\s*[:=]\s*([^\s,;\"']+|\"[^\"]*\"|'[^']*')"
        ),
        r"\1=[已脱敏]",
    ),
    (
        re.compile(r"(验证码|auth_code|授权码|密钥|密码)\s*[:：为是]?\s*[A-Za-z0-9_\-]{4,32}"),
        r"\1=[已脱敏]",
    ),
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize_audit_text(text: str | None, *, max_len: int = 500) -> str:
    """Strip control characters, redact secrets/tokens/codes, and bound length."""
    if not text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub(" ", str(text)).strip()
    for pattern, repl in _SENSITIVE_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[: max(0, max_len - 1)] + "…"
    return cleaned


def infer_module(action: str | None) -> str:
    """Infer platform feature module from action name."""
    act = (action or "").strip().lower()
    if not act:
        return "other"
    if act in {"login", "login_failed", "logout", "login_anomaly", "user_signup", "team_admin_signup", "team_admin_resubmit", "account_activation_export"}:
        return "auth"
    if act in {"complete_onboarding"}:
        return "onboarding"
    if act in {"update_profile", "change_password", "personal_mail_bind", "personal_meeting_bind", "team_admin_upgrade_request"}:
        return "account"
    if act.startswith("fetch_") or act in {
        "test_email", "add_email", "delete_email", "assign_email_owner",
        "update_email_auth_code", "permission_grant", "permission_revoke", "mail_alert",
    }:
        return "mail"
    if act.startswith("meeting_") or act in {"oauth_start", "series_shift", "bulk_cancel"}:
        return "meeting"
    if act.startswith("secretary_"):
        return "secretary"
    if act.startswith("formula_"):
        return "formula"
    if act.startswith("qq_"):
        return "qq"
    if act.startswith("team_") or act in {"join_team_via_code", "member_organization_change", "member_roster_import", "permission_template", "member_permissions_update"}:
        return "team"
    if act in {"export_backup", "export_compact_backup", "restore_backup", "local_stack_backup"}:
        return "backup"
    if act in {
        "add_user", "delete_user", "edit_user_profile", "update_admin_note", "import_users",
        "bulk_users_enable", "bulk_users_disable", "bulk_users_note",
        "add_admin", "delete_admin", "set_admin_active", "set_admin_password",
        "set_alert_email", "notifications_pause", "notifications_resume", "notification_retry",
    } or act.startswith("gateway_"):
        return "admin"
    return "other"


def module_label(module: str | None, action: str | None = None) -> str:
    key = (module or infer_module(action)).strip().lower()
    return MODULE_LABELS.get(key, MODULE_LABELS["other"])


def action_label(action: str | None) -> str:
    key = (action or "").strip()
    return ACTION_LABELS.get(key, key or "未知操作")


def format_role_label(user) -> str:
    if not user:
        return "系统/匿名"
    if getattr(user, "is_system_admin", False):
        return "系统管理员"
    if getattr(user, "is_admin", False):
        return "团队管理员"
    return "普通用户"
