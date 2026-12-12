"""Stable, safe failure categories shared by the extractor and reporting."""
GUIDES = {
    "empty_mailbox": ("邮箱暂无邮件", "请先在 ChatGPT 发起验证码请求，确认已发送后稍等再提取。"),
    "expired": ("验证码邮件已过期", "请回到 ChatGPT 重新发送验证码，发送后 3 分钟内提取。"),
    "wrong_message": ("最新邮件不是验证码邮件", "请确认 ChatGPT 使用的是当前所选邮箱，并重新发送验证码后提取。"),
    "no_code": ("邮件中未找到有效验证码", "请在 ChatGPT 重新发送验证码；若反复出现，请联系管理员检查邮件格式。"),
    "invalid_time": ("无法校验邮件时间", "无法确认这封邮件是否仍有效，请重新发送验证码；反复出现时联系管理员。"),
    "auth_error": ("邮箱授权失败", "联系管理员检查 QQ 邮箱 POP3 是否开启、授权码是否失效。无需修改 ChatGPT 密码。"),
    "invalid_config": ("邮箱配置无法读取", "请联系管理员重新保存此邮箱的授权码，或选择其他已授权邮箱。"),
    "timeout": ("邮箱连接或读取超时", "稍后手动重试，或选择其他已授权邮箱；反复超时请联系管理员。"),
    "connection_error": ("邮箱服务连接失败", "稍后重试；若其他邮箱也失败，请联系管理员检查服务网络。"),
    "protocol_error": ("邮箱服务返回异常", "稍后重试或联系管理员检测邮箱连通性。"),
    "invalid_code": ("返回的验证码格式无效", "请重新发送验证码再提取；反复出现请联系管理员。"),
    "unknown": ("原因未识别", "先确认 ChatGPT 已发送验证码，再重试；仍失败请联系管理员。"),
}


def failure(status, reason, message=None):
    title, guidance = GUIDES[reason]
    return {"status": status, "reason_code": reason, "message": message or title, "guidance": guidance}


def attach_guidance(result):
    if result.get("status") in ("success", "busy", "cooldown"):
        return result
    reason = result.get("reason_code")
    if reason not in GUIDES:
        reason = "unknown"
    result["reason_code"] = reason
    result["guidance"] = GUIDES[reason][1]
    return result
