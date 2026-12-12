"""Lightweight pure-stdlib SVG captcha generator and session verifier."""
from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from flask import current_app, session

_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_SESSION_KEY = "signup_captcha_v1"
_TTL_SECONDS = 300


def _sign(code: str, issued_at: int) -> str:
    secret = (current_app.secret_key or "dev-captcha-secret").encode("utf-8")
    payload = f"{code.upper()}:{issued_at}".encode("utf-8")
    return hmac.new(secret, payload, hashlib.sha256).hexdigest()


def generate_captcha_svg(length: int = 4) -> str:
    """Create a fresh SVG captcha and store only its HMAC + timestamp in session."""
    code = "".join(secrets.choice(_ALPHABET) for _ in range(length))
    issued_at = int(time.time())
    session[_SESSION_KEY] = {"sig": _sign(code, issued_at), "ts": issued_at}

    width, height = 132, 44
    lines = []
    for _ in range(4):
        x1 = secrets.randbelow(width // 2)
        y1 = secrets.randbelow(height)
        x2 = width // 2 + secrets.randbelow(width // 2)
        y2 = secrets.randbelow(height)
        lines.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
            f'stroke="#64748b" stroke-opacity="0.45" stroke-width="1.3"/>'
        )
    dots = []
    for _ in range(16):
        cx = 4 + secrets.randbelow(width - 8)
        cy = 4 + secrets.randbelow(height - 8)
        dots.append(f'<circle cx="{cx}" cy="{cy}" r="1.1" fill="#475569" fill-opacity="0.45"/>')

    chars = []
    colors = ("#0f172a", "#0369a1", "#1d4ed8", "#0f766e")
    for idx, ch in enumerate(code):
        x = 18 + idx * 27 + secrets.randbelow(4)
        y = 30 + secrets.randbelow(5) - 2
        angle = secrets.randbelow(25) - 12
        color = colors[secrets.randbelow(len(colors))]
        chars.append(
            f'<text x="{x}" y="{y}" fill="{color}" font-family="monospace,sans-serif" '
            f'font-size="23" font-weight="700" transform="rotate({angle} {x} {y})">{ch}</text>'
        )

    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="图形验证码">'
        f'<rect width="100%" height="100%" rx="8" fill="#f1f5f9"/>'
        f'{"".join(lines)}{"".join(dots)}{"".join(chars)}</svg>'
    )


def verify_captcha(user_input: str | None) -> bool:
    """Verify captcha once and invalidate immediately to prevent replay."""
    record = session.pop(_SESSION_KEY, None)
    if not isinstance(record, dict) or not user_input:
        return False
    cleaned = "".join(user_input.strip().upper().split())
    if not cleaned:
        return False
    try:
        issued_at = int(record.get("ts") or 0)
    except (TypeError, ValueError):
        return False
    if int(time.time()) - issued_at > _TTL_SECONDS:
        return False
    expected = _sign(cleaned, issued_at)
    actual = str(record.get("sig") or "")
    return bool(actual) and hmac.compare_digest(expected, actual)
