import base64
import email
import email.utils
import poplib
import re
import socket
from datetime import datetime, timezone
from email.header import decode_header
from fetch_guidance import failure


def decode_str(value):
    try:
        decoded, charset = decode_header(value or "")[0]
        if isinstance(decoded, bytes):
            return decoded.decode(charset or "utf-8", errors="ignore")
        return str(decoded)
    except Exception:
        return str(value or "")


def get_email_body(msg):
    try:
        if msg.is_multipart():
            for part in msg.walk():
                if part.get_content_type() in ["text/plain", "text/html"]:
                    payload = part.get_payload(decode=True)
                    if payload:
                        return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
        else:
            payload = msg.get_payload(decode=True)
            if payload:
                return payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")
    except Exception:
        pass
    return ""


def is_target_message(subject: str, sender: str) -> bool:
    text = f"{subject} {sender}".lower()
    return "openai" in text or "chatgpt" in text


def fetch_latest_verification_code(
    email_addr,
    pwd_b64,
    status_callback=None,
    *,
    pop_host: str = "pop.qq.com",
    pop_port: int = 995,
):
    def emit(stage, message):
        if status_callback:
            status_callback(stage, message)

    emit("prepare", "正在准备邮箱授权信息")
    try:
        current_pwd = base64.b64decode(pwd_b64).decode("utf-8")
    except Exception:
        return failure("error", "invalid_config")

    pop3 = None
    stage = "connect"
    try:
        emit("connect", "正在连接邮箱服务器")
        pop3 = poplib.POP3_SSL(pop_host or "pop.qq.com", int(pop_port or 995), timeout=15)
        stage = "login"
        emit("login", "正在验证邮箱授权码")
        pop3.user(email_addr)
        pop3.pass_(current_pwd)
        stage = "read"
        emit("count", "正在检查邮箱邮件数量")
        msg_count, _ = pop3.stat()
        if msg_count <= 0:
            return failure("not_found", "empty_mailbox")

        emit("read", "正在读取最新邮件")
        resp, lines, octets = pop3.retr(msg_count)
        msg = email.message_from_bytes(b"\r\n".join(lines))
        subject = decode_str(msg.get("Subject", ""))
        sender = decode_str(msg.get("From", ""))

        date_str = msg.get("Date")
        if date_str:
            try:
                emit("time_check", "正在校验邮件时间")
                msg_date = email.utils.parsedate_to_datetime(date_str)
                if msg_date.tzinfo is None:
                    msg_date = msg_date.replace(tzinfo=timezone.utc)
                diff = (datetime.now(timezone.utc) - msg_date.astimezone(timezone.utc)).total_seconds()
                if diff >= 180:
                    return failure("not_found", "expired")
                if diff < -60:
                    return failure("not_found", "invalid_time")
            except Exception:
                return failure("not_found", "invalid_time")
        else:
            return failure("not_found", "invalid_time")

        if not is_target_message(subject, sender):
            return failure("not_found", "wrong_message")

        emit("parse", "正在解析验证码")
        body = get_email_body(msg)
        clean_body = re.sub(r"<style.*?>.*?</style>", "", body, flags=re.IGNORECASE | re.DOTALL)
        clean_body = re.sub(r"<[^>]+>", " ", clean_body)
        matches = re.findall(r"(?<![#=])\b\d{6}\b", clean_body)
        valid_codes = [code for code in matches if code != "202123"]
        if valid_codes:
            return {"status": "success", "message": "成功获取 ChatGPT 验证码。", "code": valid_codes[0]}
        return failure("not_found", "no_code")
    except (TimeoutError, socket.timeout):
        return failure("error", "timeout")
    except poplib.error_proto:
        return failure("error", "auth_error" if stage == "login" else "protocol_error")
    except OSError:
        return failure("error", "connection_error")
    except Exception:
        return failure("error", "unknown")
    finally:
        if pop3:
            try:
                # No delete command is issued; close avoids another network wait.
                pop3.close()
            except Exception:
                pass
