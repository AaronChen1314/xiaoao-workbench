"""Human-friendly Chinese error translation for mailbox POP3/SMTP and Tencent Meeting APIs."""
from __future__ import annotations

import socket
import ssl


def translate_mail_error(exc_or_code, raw_message: str = "") -> tuple[str, str]:
    """Map POP3/SMTP exceptions or error strings to (code, friendly_chinese_tip)."""
    if isinstance(exc_or_code, (TimeoutError, socket.timeout)):
        return (
            "TIMEOUT",
            "连接邮箱服务器超时，请检查服务器地址/端口（QQ 邮箱为 pop.qq.com:995）或稍后重试。",
        )
    if isinstance(exc_or_code, ssl.SSLError):
        return (
            "SSL_ERROR",
            "SSL 安全连接失败，请确认使用加密端口（QQ 邮箱 POP3 为 995）且网络可正常访问。",
        )
    if isinstance(exc_or_code, ConnectionRefusedError):
        return (
            "CONNECTION_REFUSED",
            "邮箱服务器拒绝连接，请核对 POP3 主机地址与端口号是否正确。",
        )

    text = f"{exc_or_code or ''} {raw_message or ''}".lower()
    if "535" in text or "auth" in text or "login fail" in text or "password" in text or "authorization" in text:
        return (
            "AUTH_FAILED",
            "授权码填错或已过期，请确认填的是 16 位邮箱授权码（不是 QQ/邮箱登录密码），并检查未多粘贴空格。",
        )
    if "pop3" in text and ("not open" in text or "disabled" in text or "enable" in text or "service is not" in text or "unable" in text):
        return (
            "POP3_DISABLED",
            "该邮箱尚未开启 POP3 服务，请登录邮箱网页版「设置 → 账户」开启 POP3/SMTP 后重新生成授权码。",
        )
    if "frequency" in text or "too many" in text or "rate" in text or "limit" in text:
        return (
            "RATE_LIMITED",
            "邮箱服务器触发频控，请等待 1–2 分钟后再点击测试。",
        )
    if "550" in text or "user not found" in text or "invalid user" in text or "no such user" in text:
        return (
            "INVALID_USER",
            "邮箱地址格式有误或该邮箱不存在，请核对 @ 前后拼写。",
        )
    if "timeout" in text or "timed out" in text:
        return (
            "TIMEOUT",
            "连接邮箱服务器超时，请检查主机/端口（QQ 邮箱为 pop.qq.com:995）或稍后重试。",
        )
    if "ssl" in text or "gaierror" in text or "name or service not known" in text or "connection" in text or isinstance(exc_or_code, OSError):
        return (
            "CONNECTION_ERROR",
            "无法连接到邮箱服务器，请核对主机名（如 pop.qq.com）和端口（995），或稍后重试。",
        )
    return (
        "UNKNOWN_MAIL_ERROR",
        "邮箱连接异常，请核对邮箱地址与 16 位授权码；若反复失败可联系系统管理员 协助排查。",
    )


def translate_meeting_error(code: str | None, raw_message: str = "") -> tuple[str, str]:
    """Map Tencent Meeting CLI/OAuth/OpenAPI errors to (code, friendly_chinese_tip)."""
    normalized = (code or "").strip().upper()
    text = f"{normalized} {raw_message or ''}".lower()

    if "expired" in text or normalized in {"EXPIRED", "REFRESH_TOKEN_EXPIRED", "AUTH_EXPIRED"}:
        return (
            "AUTH_EXPIRED",
            "腾讯会议登录授权已过期，点击「重新扫码授权」用微信/腾讯会议扫码即可恢复（历史会议不受影响）。",
        )
    if "not logged in" in text or normalized in {"IDLE", "UNCONFIGURED", "NOT_LOGGED_IN"}:
        return (
            "NOT_LOGGED_IN",
            "尚未绑定腾讯会议账号，请先完成扫码授权或填写 API 密钥后再测试。",
        )
    if normalized == "CLI_UNAVAILABLE" or "unavailable" in text:
        return (
            "CLI_UNAVAILABLE",
            "服务器会议组件暂未就绪，请联系系统管理员 处理。",
        )
    if normalized == "TIMEOUT" or "timeout" in text or "timed out" in text:
        return (
            "TIMEOUT",
            "腾讯会议接口响应超时，请稍后点击「重试测试」；若刚提交预约请先刷新列表核对避免重复。",
        )
    if normalized in {"TENCENT_10001", "AUTH_FAILURE", "INVALID_SIGNATURE"} or "signature" in text or "authfailure" in text or "secret" in text:
        return (
            "OPENAPI_AUTH_FAILED",
            "腾讯会议 API 密钥（SecretId / SecretKey）校验失败，请核对密钥未填反且未带多余空格。",
        )
    if normalized in {"TENCENT_20001", "PERMISSION_DENIED"} or "permission" in text:
        return (
            "PERMISSION_DENIED",
            "当前腾讯会议账号无建会权限或套餐受限，请检查账号权限或更换有权限的账号重新授权。",
        )
    if normalized == "OPENAPI_INCOMPLETE":
        return (
            "OPENAPI_INCOMPLETE",
            "请完整填写 AppId、SecretId 和 SecretKey（或切换回免密钥的「扫码授权」模式）。",
        )
    return (
        normalized or "MEETING_ERROR",
        "腾讯会议连通检查未通过，请重试授权或联系系统管理员（支持无偿远程指导）。",
    )
