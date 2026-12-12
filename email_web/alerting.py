"""Minimal SMTP alerting for GitHub Actions failures."""

from __future__ import annotations

import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from datetime import timezone, timedelta
from fetch_guidance import GUIDES


@dataclass(frozen=True)
class AlertConfig:
    smtp_host: str
    smtp_port: int
    smtp_username: str
    smtp_auth_code: str
    recipients: tuple[str, ...]


def alert_config_from_env(*, recipients: tuple[str, ...] | None = None) -> AlertConfig:
    values = {
        "ALERT_SMTP_USERNAME": os.environ.get("ALERT_SMTP_USERNAME", "").strip(),
        "ALERT_SMTP_AUTH_CODE": os.environ.get("ALERT_SMTP_AUTH_CODE", "").strip(),
        "ALERT_EMAIL_TO": ",".join(recipients) if recipients is not None else os.environ.get("ALERT_EMAIL_TO", "").strip(),
    }
    missing = [name for name, value in values.items() if not value]
    if missing:
        raise RuntimeError("Missing email alert configuration: " + ", ".join(missing))
    try:
        port = int(os.environ.get("ALERT_SMTP_PORT", "465"))
    except ValueError as exc:
        raise RuntimeError("ALERT_SMTP_PORT must be an integer") from exc
    recipients = tuple(item.strip() for item in values["ALERT_EMAIL_TO"].split(",") if item.strip())
    if not recipients:
        raise RuntimeError("ALERT_EMAIL_TO must contain at least one address")
    return AlertConfig(
        smtp_host=os.environ.get("ALERT_SMTP_HOST", "smtp.qq.com").strip() or "smtp.qq.com",
        smtp_port=port,
        smtp_username=values["ALERT_SMTP_USERNAME"],
        smtp_auth_code=values["ALERT_SMTP_AUTH_CODE"],
        recipients=recipients,
    )


def build_alert_message(config: AlertConfig) -> EmailMessage:
    workflow = os.environ.get("ALERT_WORKFLOW_NAME", "GitHub Actions workflow")[:160]
    repository = os.environ.get("ALERT_REPOSITORY", "unknown repository")[:200]
    run_url = os.environ.get("ALERT_RUN_URL", "")[:500]
    event = os.environ.get("ALERT_EVENT", "unknown")[:80]
    ref_name = os.environ.get("ALERT_REF_NAME", "unknown")[:160]
    status = os.environ.get("ALERT_STATUS", "failure")[:40]
    summary = os.environ.get(
        "ALERT_SUMMARY",
        "自动维护任务执行失败，请打开 GitHub Actions 查看失败步骤。",
    )[:1000]
    prefix = os.environ.get("ALERT_SUBJECT_PREFIX", "[邮件获取系统告警]")[:80]

    message = EmailMessage()
    message["Subject"] = f"{prefix} {workflow}：{status}"
    message["From"] = config.smtp_username
    message["To"] = ", ".join(config.recipients)
    message.set_content(
        "\n".join([
            "邮件获取系统检测到自动任务异常。",
            "",
            f"任务：{workflow}",
            f"仓库：{repository}",
            f"触发方式：{event}",
            f"分支：{ref_name}",
            f"状态：{status}",
            f"说明：{summary}",
            "",
            f"查看详情：{run_url or '未提供运行链接'}",
            "",
            "此邮件不包含数据库连接串、授权码、验证码或用户操作明细。",
        ])
    )
    return message


def _masked_email(value: str) -> str:
    local, separator, domain = (value or "").partition("@")
    if not separator:
        return "***"
    visible = local[:2] if len(local) > 2 else local[:1]
    return f"{visible}***@{domain}"


def build_fetch_failure_message(config: AlertConfig, event) -> EmailMessage:
    trigger = event.claimed_at
    beijing = timezone(timedelta(hours=8))
    timestamp = ((trigger.replace(tzinfo=timezone.utc) if trigger.tzinfo is None else trigger)
        .astimezone(beijing).strftime('%m-%d %H:%M')) if trigger else '未提供'
    reason = getattr(event, 'reason_code', 'unknown')
    if event.failure_status == 'not_found':
        advice = '本次邮箱已通过授权并读取，授权码大概率正常。可能尚未在 ChatGPT 发送验证码、邮件未到达或已过期；请先询问用户是否已发送，再检查邮件。'
    else:
        advice = GUIDES.get(reason, GUIDES['unknown'])[1]
    outcome = '未找到' if event.failure_status == 'not_found' else '提取失败'
    message = EmailMessage()
    message["Subject"] = (
        f"[邮件获取系统告警] 用户连续获取验证码失败 {event.failure_count} 次"
    )
    message["From"] = config.smtp_username
    message["To"] = ", ".join(config.recipients)
    message.set_content(
        "\n".join([
            f"用户：{event.display_name}（{event.username}） · 管理员：{event.owner_name}",
            f"时间：{timestamp}（北京时间） · 邮箱：{_masked_email(event.email_address)}",
            f"连续未成功：{event.failure_count} 次（自上次成功起）；最近：{outcome} / {GUIDES.get(reason, GUIDES['unknown'])[0]}",
            f"建议：{advice}",
        ])
    )
    return message


def send_email_message(
    message: EmailMessage,
    config: AlertConfig,
    smtp_factory=None,
) -> None:
    factory = smtp_factory or smtplib.SMTP_SSL
    context = ssl.create_default_context()
    with factory(config.smtp_host, config.smtp_port, timeout=20, context=context) as smtp:
        smtp.login(config.smtp_username, config.smtp_auth_code)
        smtp.send_message(message)


def send_alert(config: AlertConfig | None = None, smtp_factory=None) -> None:
    config = config or alert_config_from_env()
    send_email_message(build_alert_message(config), config, smtp_factory=smtp_factory)


def build_team_application_message(
    config: AlertConfig,
    *,
    username: str,
    requested_team_name: str,
    college: str,
    advisor: str,
    contact_qq: str = "",
    review_url: str = "",
) -> EmailMessage:
    """Build system-admin notification email for a new/resubmitted team-admin application."""
    message = EmailMessage()
    message["Subject"] = f"[小奥工作台] 新团队管理员申请待审核：{requested_team_name}"
    message["From"] = config.smtp_username
    message["To"] = ", ".join(config.recipients)
    message.set_content(
        "\n".join([
            "收到一条新的团队管理员注册/升级申请，请及时前往后台审核：",
            "",
            f"申请人账号：{username}",
            f"申请团队名称：{requested_team_name}",
            f"所属学院（保密字段）：{college}",
            f"所属导师（保密字段）：{advisor}",
            f"联系 QQ：{contact_qq or '未填写'}",
            "",
            f"审核入口：{review_url or '/admin/team-applications'}",
            "",
            "提示：学院及导师信息仅用于平台内部审核与统计，请勿对外转发。",
        ])
    )
    return message


def send_team_application_notice(
    *,
    username: str,
    requested_team_name: str,
    college: str,
    advisor: str,
    contact_qq: str = "",
    review_url: str = "",
    smtp_factory=None,
) -> bool:
    """Best-effort email alert to system admin; returns False if SMTP is unconfigured or fails."""
    try:
        config = alert_config_from_env()
    except RuntimeError:
        return False
    msg = build_team_application_message(
        config,
        username=username,
        requested_team_name=requested_team_name,
        college=college,
        advisor=advisor,
        contact_qq=contact_qq,
        review_url=review_url,
    )
    try:
        send_email_message(msg, config, smtp_factory=smtp_factory)
        return True
    except Exception:
        return False
