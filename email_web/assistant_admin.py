"""Unified XiaoAo Assistant Admin Hub (system-admin only).

Provides a single operations console for user adoption, QQ 20-user quota
monitoring, encrypted multi-channel bot configuration, unified channel
bindings management, and daily usage/error/rate-limit telemetry.

All ORM models are resolved dynamically inside request/helper functions so
module reloads in tests never hold stale SQLAlchemy registries.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from functools import wraps
from urllib.parse import urlsplit

import requests
from flask import Blueprint, abort, current_app, flash, jsonify, make_response, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

ALLOWED_CHANNEL_TYPES = frozenset({"qqbot", "wecom", "feishu", "dingtalk", "telegram", "custom"})
ALLOWED_BOT_STATUSES = frozenset({"active", "degraded", "disabled"})
ALLOWED_BINDING_STATUSES = frozenset({"active", "pending", "revoked"})
DEFAULT_QQ_QUOTA = 20
MAX_CREDENTIALS_BYTES = 16384
_BOT_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,80}$")
_PROVIDER_LABELS = {"llm": "对话模型", "stt": "语音识别"}


def _provider_fields(form):
    base_url = form.get("base_url", "").strip().rstrip("/")
    model = form.get("model", "").strip()
    api_key = form.get("api_key", "").strip()
    try:
        url = urlsplit(base_url)
        _ = url.port
        if not url.hostname or any((url.username, url.password, url.query, url.fragment)):
            return None
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}):
            return None
    except ValueError:
        return None
    if not model or len(model) > 255 or len(base_url) > 2048 or len(api_key) > 4096:
        return None
    if "\\" in base_url or any(ch.isspace() for ch in base_url):
        return None
    if any(_has_control_chars(item) for item in (base_url, model, api_key)):
        return None
    return base_url, model, api_key


def _check_chat_provider(provider):
    from assistant_web import _call_llm_completion

    try:
        response = _call_llm_completion(provider, [{"role": "user", "content": "Reply with OK."}])
        return bool(response.get("choices"))
    except (requests.RequestException, ValueError, AttributeError):
        return False


def _models():
    import models as active_models
    return active_models


def _core():
    import assistant_core as active_core
    return active_core


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.isoformat() + "Z"


def _parse_health_json(raw: str | None) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or 127 <= ord(ch) < 160 for ch in value)


def _quota_alert_level(active_count: int, max_quota: int) -> tuple[float, float, str]:
    if max_quota <= 0:
        return 1.0, 100.0, "critical"
    ratio = round(active_count / max_quota, 4)
    percent = round((active_count * 100.0) / max_quota, 1)
    if percent >= 90.0:
        level = "critical"
    elif percent >= 75.0:
        level = "warning"
    else:
        level = "normal"
    return ratio, percent, level


def _require_system_admin_api(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if not current_user.is_authenticated:
            return jsonify(ok=False, error="AUTH_REQUIRED", message="请先登录系统管理员账号。"), 401
        if not getattr(current_user, "is_system_admin", False):
            return jsonify(ok=False, error="FORBIDDEN", message="仅系统管理员可访问统一小奥助理管理后台。"), 403
        return fn(*args, **kwargs)

    return wrapper


def _collect_active_binding_sets(m):
    """Return deduplicated active binding identity sets by (channel_type, bot_id).

    Deduplicates QQ bindings across legacy `QQUserBinding` and unified
    `ChannelBinding` using `(bot_id, external_user_id)` so dual-written rows
    are never double-counted.
    """
    active_identities: dict[tuple[str, str], set[str]] = {}

    for bot_id, openid in (
        m.db.session.query(m.QQUserBinding.account_id, m.QQUserBinding.qq_openid)
        .filter(m.QQUserBinding.status == "active")
        .all()
    ):
        key = ("qqbot", (bot_id or "default").strip() or "default")
        active_identities.setdefault(key, set()).add(str(openid or "").strip())

    for channel_type, bot_id, ext_id in (
        m.db.session.query(
            m.ChannelBinding.channel_type,
            m.ChannelBinding.bot_id,
            m.ChannelBinding.external_user_id,
        )
        .filter(m.ChannelBinding.status == "active")
        .all()
    ):
        key = ((channel_type or "qqbot").strip().lower(), (bot_id or "default").strip() or "default")
        active_identities.setdefault(key, set()).add(str(ext_id or "").strip())

    return {key: len(ids) for key, ids in active_identities.items()}


def _serialize_bot(row, active_counts: dict[tuple[str, str], int]) -> dict:
    """Serialize BotChannelConfig without ever exposing ciphertext or plaintext secrets."""
    channel_type = (row.channel_type or "qqbot").strip().lower()
    bot_id = (row.bot_id or "default").strip() or "default"
    return {
        "id": row.id,
        "channel_type": channel_type,
        "bot_id": bot_id,
        "display_name": row.display_name,
        "max_user_quota": int(row.max_user_quota or DEFAULT_QQ_QUOTA),
        "has_credentials": bool(row.encrypted_credentials),
        "status": row.status,
        "active_bindings": int(active_counts.get((channel_type, bot_id), 0)),
        "last_health_at": _iso(row.last_health_at),
        "health": _parse_health_json(row.health_json),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "readonly": False,
    }


def _aggregate_usage_window(m, start_date_str: str) -> dict:
    rows = (
        m.db.session.query(
            m.AssistantUsageDaily.channel_type,
            func.coalesce(func.sum(m.AssistantUsageDaily.request_count), 0),
            func.coalesce(func.sum(m.AssistantUsageDaily.llm_calls), 0),
            func.coalesce(func.sum(m.AssistantUsageDaily.stt_calls), 0),
            func.coalesce(func.sum(m.AssistantUsageDaily.error_count), 0),
            func.coalesce(func.sum(m.AssistantUsageDaily.rate_limited_count), 0),
            func.coalesce(func.sum(m.AssistantUsageDaily.total_latency_ms), 0),
        )
        .filter(m.AssistantUsageDaily.stat_date >= start_date_str)
        .group_by(m.AssistantUsageDaily.channel_type)
        .order_by(m.AssistantUsageDaily.channel_type.asc())
        .all()
    )

    by_channel = []
    tot_req = tot_llm = tot_stt = tot_err = tot_rl = tot_lat = 0
    for ch, req_c, llm_c, stt_c, err_c, rl_c, lat_ms in rows:
        req_i = int(req_c or 0)
        llm_i = int(llm_c or 0)
        stt_i = int(stt_c or 0)
        err_i = int(err_c or 0)
        rl_i = int(rl_c or 0)
        lat_i = int(lat_ms or 0)
        tot_req += req_i
        tot_llm += llm_i
        tot_stt += stt_i
        tot_err += err_i
        tot_rl += rl_i
        tot_lat += lat_i
        by_channel.append(
            {
                "channel_type": ch,
                "request_count": req_i,
                "llm_calls": llm_i,
                "stt_calls": stt_i,
                "error_count": err_i,
                "error_rate": round(err_i / req_i, 4) if req_i > 0 else 0.0,
                "rate_limited_count": rl_i,
                "total_latency_ms": lat_i,
                "avg_latency_ms": round(lat_i / req_i, 1) if req_i > 0 else 0.0,
            }
        )

    return {
        "since_date": start_date_str,
        "by_channel": by_channel,
        "totals": {
            "request_count": tot_req,
            "llm_calls": tot_llm,
            "stt_calls": tot_stt,
            "error_count": tot_err,
            "error_rate": round(tot_err / tot_req, 4) if tot_req > 0 else 0.0,
            "rate_limited_count": tot_rl,
            "total_latency_ms": tot_lat,
            "avg_latency_ms": round(tot_lat / tot_req, 1) if tot_req > 0 else 0.0,
        },
    }


def _collect_anomaly_users(m, start_date_str: str, limit: int = 10) -> list[dict]:
    req_sum = func.coalesce(func.sum(m.AssistantUsageDaily.request_count), 0)
    err_sum = func.coalesce(func.sum(m.AssistantUsageDaily.error_count), 0)
    rl_sum = func.coalesce(func.sum(m.AssistantUsageDaily.rate_limited_count), 0)
    llm_sum = func.coalesce(func.sum(m.AssistantUsageDaily.llm_calls), 0)
    stt_sum = func.coalesce(func.sum(m.AssistantUsageDaily.stt_calls), 0)

    rows = (
        m.db.session.query(
            m.AssistantUsageDaily.user_id,
            m.User.username,
            m.User.display_name,
            req_sum.label("request_count"),
            err_sum.label("error_count"),
            rl_sum.label("rate_limited_count"),
            llm_sum.label("llm_calls"),
            stt_sum.label("stt_calls"),
        )
        .outerjoin(m.User, m.User.id == m.AssistantUsageDaily.user_id)
        .filter(m.AssistantUsageDaily.stat_date >= start_date_str)
        .group_by(m.AssistantUsageDaily.user_id, m.User.username, m.User.display_name)
        .having((err_sum > 0) | (rl_sum > 0))
        .order_by((err_sum + rl_sum).desc(), err_sum.desc(), rl_sum.desc(), req_sum.desc())
        .limit(limit)
        .all()
    )
    items = []
    for uid, username, display_name, req_c, err_c, rl_c, llm_c, stt_c in rows:
        req_i = int(req_c or 0)
        err_i = int(err_c or 0)
        rl_i = int(rl_c or 0)
        items.append(
            {
                "user_id": uid,
                "username": username or f"user#{uid}",
                "display_name": display_name or username or f"用户#{uid}",
                "request_count": req_i,
                "llm_calls": int(llm_c or 0),
                "stt_calls": int(stt_c or 0),
                "error_count": err_i,
                "rate_limited_count": rl_i,
                "error_rate": round(err_i / req_i, 4) if req_i > 0 else 0.0,
            }
        )
    return items


def _build_overview_payload() -> dict:
    m = _models()
    db = m.db
    now = datetime.utcnow()
    cutoff_7d = now - timedelta(days=7)
    cutoff_30d = now - timedelta(days=30)

    total_users = int(m.User.query.count())
    new_7d = int(m.User.query.filter(m.User.created_at >= cutoff_7d).count())
    new_30d = int(m.User.query.filter(m.User.created_at >= cutoff_30d).count())

    login_7d_ids = {
        uid for (uid,) in db.session.query(m.User.id).filter(m.User.last_login >= cutoff_7d).all()
    }
    msg_7d_ids = {
        uid
        for (uid,) in db.session.query(m.AssistantMessage.user_id)
        .filter(m.AssistantMessage.created_at >= cutoff_7d)
        .distinct()
        .all()
    }
    login_30d_ids = {
        uid for (uid,) in db.session.query(m.User.id).filter(m.User.last_login >= cutoff_30d).all()
    }
    msg_30d_ids = {
        uid
        for (uid,) in db.session.query(m.AssistantMessage.user_id)
        .filter(m.AssistantMessage.created_at >= cutoff_30d)
        .distinct()
        .all()
    }

    web_msg_user_ids = {
        uid
        for (uid,) in db.session.query(m.AssistantMessage.user_id)
        .filter(m.AssistantMessage.channel_type == "web")
        .distinct()
        .all()
    }
    web_usage_user_ids = {
        uid
        for (uid,) in db.session.query(m.AssistantUsageDaily.user_id)
        .filter(
            m.AssistantUsageDaily.channel_type == "web",
            m.AssistantUsageDaily.request_count > 0,
        )
        .distinct()
        .all()
    }
    web_push_subscribers = int(
        db.session.query(func.count(func.distinct(m.WebPushSubscription.user_id)))
        .filter(m.WebPushSubscription.is_active.is_(True))
        .scalar()
        or 0
    )

    users_summary = {
        "total": total_users,
        "active_7d": len(login_7d_ids | msg_7d_ids),
        "active_30d": len(login_30d_ids | msg_30d_ids),
        "new_7d": new_7d,
        "new_30d": new_30d,
        "web_assistant_users": len(web_msg_user_ids | web_usage_user_ids),
        "web_push_subscribers": web_push_subscribers,
    }

    active_counts = _collect_active_binding_sets(m)
    bot_rows = m.BotChannelConfig.query.order_by(m.BotChannelConfig.id.asc()).all()

    if bot_rows:
        channels = [_serialize_bot(row, active_counts) for row in bot_rows]
    else:
        channels = [
            {
                "id": None,
                "channel_type": "qqbot",
                "bot_id": "default",
                "display_name": "默认 QQ 机器人（内置）",
                "max_user_quota": DEFAULT_QQ_QUOTA,
                "has_credentials": bool((os.environ.get("OPENCLAW_MEETING_SHARED_SECRET") or "").strip()),
                "status": "active" if current_app.config.get("QQ_ASSISTANT_ENABLED", False) else "disabled",
                "active_bindings": int(active_counts.get(("qqbot", "default"), 0)),
                "last_health_at": None,
                "health": {},
                "created_at": None,
                "updated_at": None,
                "readonly": True,
            }
        ]

    # Build QQ quota per bot_id across BotChannelConfig(channel_type='qqbot') and active bindings
    qq_config_by_bot: dict[str, object] = {
        (row.bot_id or "default").strip() or "default": row
        for row in bot_rows
        if (row.channel_type or "").strip().lower() == "qqbot"
    }
    qq_bot_ids = list(qq_config_by_bot.keys())
    for (ch_type, b_id), count in active_counts.items():
        if ch_type == "qqbot" and b_id not in qq_config_by_bot and count > 0:
            qq_bot_ids.append(b_id)
    if not qq_bot_ids:
        qq_bot_ids = ["default"]

    severity_rank = {"normal": 0, "warning": 1, "critical": 2}
    quota_items = []
    highest_level = "normal"
    total_active_qq = 0
    total_quota_qq = 0
    for b_id in qq_bot_ids:
        cfg = qq_config_by_bot.get(b_id)
        max_quota = int(cfg.max_user_quota) if cfg and cfg.max_user_quota else DEFAULT_QQ_QUOTA
        active_cnt = int(active_counts.get(("qqbot", b_id), 0))
        ratio, percent, level = _quota_alert_level(active_cnt, max_quota)
        if severity_rank[level] > severity_rank[highest_level]:
            highest_level = level
        total_active_qq += active_cnt
        total_quota_qq += max_quota
        quota_items.append(
            {
                "bot_id": b_id,
                "display_name": cfg.display_name if cfg else ("默认 QQ 机器人" if b_id == "default" else b_id),
                "active_bindings": active_cnt,
                "active_count": active_cnt,
                "max_user_quota": max_quota,
                "remaining": max(0, max_quota - active_cnt),
                "usage_ratio": ratio,
                "usage_percent": percent,
                "alert_level": level,
                "status": cfg.status if cfg else ("active" if current_app.config.get("QQ_ASSISTANT_ENABLED", False) else "disabled"),
            }
        )

    qq_quota = {
        "items": quota_items,
        "total_active": total_active_qq,
        "total_quota": total_quota_qq,
        "highest_alert_level": highest_level,
    }

    today_bj = (now + timedelta(hours=8)).date()
    start_7d_str = (today_bj - timedelta(days=6)).isoformat()
    start_30d_str = (today_bj - timedelta(days=29)).isoformat()

    usage = {
        "last_7d": _aggregate_usage_window(m, start_7d_str),
        "last_30d": _aggregate_usage_window(m, start_30d_str),
        "anomaly_users": _collect_anomaly_users(m, start_7d_str, limit=10),
    }

    return {
        "ok": True,
        "generated_at": _iso(now),
        "users": users_summary,
        "qq_quota": qq_quota,
        "channels": channels,
        "usage": usage,
    }


def _collect_unified_bindings(*, q: str = "", channel: str = "", status: str = "") -> list[dict]:
    m = _models()
    core = _core()
    clean_q = (q or "").strip().lower()
    clean_channel = (channel or "").strip().lower()
    clean_status = (status or "").strip().lower()

    results = []
    seen_identities: set[tuple[str, str, str]] = set()

    ch_rows = (
        m.ChannelBinding.query.options(joinedload(m.ChannelBinding.user))
        .order_by(m.ChannelBinding.id.desc())
        .all()
    )
    for row in ch_rows:
        ch_type = (row.channel_type or "qqbot").strip().lower()
        b_id = (row.bot_id or "default").strip() or "default"
        ext_id = str(row.external_user_id or "").strip()
        seen_identities.add((ch_type, b_id, ext_id))

        user = row.user
        username = user.username if user else ""
        display_name = (user.display_name or user.username) if user else f"用户#{row.user_id}"
        item = {
            "id": row.id,
            "source": "channel",
            "user_id": row.user_id,
            "username": username,
            "display_name": display_name,
            "channel_type": ch_type,
            "bot_id": b_id,
            "external_user_id": core.mask_openid(ext_id),
            "status": (row.status or "").strip().lower(),
            "bind_source": row.bind_source or "self_code",
            "bound_at": _iso(row.bound_at),
            "revoked_at": _iso(row.revoked_at),
            "last_seen_at": _iso(row.last_seen_at),
            "_sort_ts": (row.last_seen_at or row.bound_at or row.created_at or datetime.min).timestamp(),
        }
        results.append(item)

    qq_rows = (
        m.QQUserBinding.query.options(joinedload(m.QQUserBinding.user))
        .order_by(m.QQUserBinding.id.desc())
        .all()
    )
    for row in qq_rows:
        b_id = (row.account_id or "default").strip() or "default"
        ext_id = str(row.qq_openid or "").strip()
        if ("qqbot", b_id, ext_id) in seen_identities:
            continue
        seen_identities.add(("qqbot", b_id, ext_id))

        user = row.user
        username = user.username if user else ""
        display_name = (user.display_name or user.username) if user else f"用户#{row.user_id}"
        item = {
            "id": row.id,
            "source": "qq",
            "user_id": row.user_id,
            "username": username,
            "display_name": display_name,
            "channel_type": "qqbot",
            "bot_id": b_id,
            "external_user_id": core.mask_openid(ext_id),
            "status": (row.status or "").strip().lower(),
            "bind_source": "legacy_qq",
            "bound_at": _iso(row.approved_at or row.requested_at),
            "revoked_at": _iso(row.updated_at) if row.status == "revoked" else None,
            "last_seen_at": _iso(row.last_seen_at),
            "_sort_ts": (row.last_seen_at or row.approved_at or row.created_at or datetime.min).timestamp(),
        }
        results.append(item)

    filtered = []
    for item in results:
        if clean_channel and item["channel_type"] != clean_channel:
            continue
        if clean_status and item["status"] != clean_status:
            continue
        if clean_q:
            haystack = f"{item['username']} {item['display_name']} {item['bot_id']}".lower()
            if clean_q not in haystack:
                continue
        filtered.append(item)

    status_order = {"active": 0, "pending": 1, "revoked": 2}
    filtered.sort(key=lambda it: (status_order.get(it["status"], 9), -it["_sort_ts"]))
    for item in filtered:
        item.pop("_sort_ts", None)
    return filtered


def create_blueprint(limiter) -> Blueprint:
    bp = Blueprint("assistant_admin", __name__)

    @bp.get("/admin/assistant-hub")
    @login_required
    def page():
        if not getattr(current_user, "is_system_admin", False):
            abort(403)
        resp = make_response(
            render_template(
                "assistant_admin.html",
                qq_assistant_enabled=bool(current_app.config.get("QQ_ASSISTANT_ENABLED", False)),
                web_assistant_enabled=bool(current_app.config.get("WEB_ASSISTANT_ENABLED", True)),
                web_push_enabled=bool(current_app.config.get("WEB_PUSH_ENABLED", True)),
                local_providers=([
                    (kind, label, _models().db.session.get(_models().AssistantProviderSettings, kind))
                    for kind, label in _PROVIDER_LABELS.items()
                ] if current_app.config.get("XIAOAO_WINDOWS_LOCAL") else []),
            )
        )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/admin/assistant-hub/provider/<kind>")
    @login_required
    @limiter.limit("12 per minute")
    def save_provider(kind):
        if not current_app.config.get("XIAOAO_WINDOWS_LOCAL") or kind not in _PROVIDER_LABELS:
            abort(404)
        if not current_user.is_system_admin:
            abort(403)
        m = _models()
        row = m.db.session.get(m.AssistantProviderSettings, kind)
        action = request.form.get("action")
        if action == "reset":
            if row:
                m.db.session.delete(row)
                m.db.session.commit()
            flash("已恢复启动配置。", "success")
        elif action == "test" and kind == "llm":
            from assistant_web import _llm_config

            config = _llm_config()
            if not config["configured"]:
                flash("请先保存对话模型设置。", "danger")
            else:
                m.db.session.remove()
                if _check_chat_provider(config):
                    flash("对话模型已返回测试回复。", "success")
                else:
                    flash("对话测试失败，请核对接口地址、模型名称和 API Key。", "danger")
        elif action == "save":
            values = _provider_fields(request.form)
            if values is None:
                flash("请输入有效的 HTTPS 接口地址与模型名称。本机接口也支持 HTTP。", "danger")
            else:
                base_url, model, api_key = values
                clear_key = request.form.get("clear_key") == "1"
                if row and row.encrypted_api_key and row.base_url != base_url and not (api_key or clear_key):
                    flash("更换接口地址时，请填写新 API Key 或勾选清除。", "danger")
                else:
                    encrypted_key = row.encrypted_api_key if row else ""
                    if api_key or clear_key:
                        encrypted_key = m.encrypt_secret(api_key) if api_key else ""
                    values = {"base_url": base_url, "model": model, "encrypted_api_key": encrypted_key}
                    if row is None:
                        m.db.session.add(m.AssistantProviderSettings(kind=kind, **values))
                    else:
                        # Write the endpoint and its key as a pair, including unchanged fields.
                        m.AssistantProviderSettings.query.filter_by(kind=kind).update(values)
                    try:
                        m.db.session.commit()
                    except IntegrityError:
                        m.db.session.rollback()
                        flash("设置刚被更新，请重新提交。", "danger")
                    else:
                        flash("设置已保存。", "success")
        else:
            abort(400)
        return redirect(url_for(".page", _anchor="web-provider-settings"), code=303)

    @bp.get("/api/admin/assistant/overview")
    @_require_system_admin_api
    @limiter.limit("120 per minute")
    def overview_api():
        payload = _build_overview_payload()
        resp = jsonify(payload)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.get("/api/admin/assistant/bindings")
    @_require_system_admin_api
    @limiter.limit("120 per minute")
    def bindings_api():
        q = request.args.get("q", "")
        channel = request.args.get("channel", "")
        status = request.args.get("status", "")
        items = _collect_unified_bindings(q=q, channel=channel, status=status)
        resp = jsonify(ok=True, total=len(items), bindings=items)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/api/admin/assistant/bindings/<int:binding_id>/revoke")
    @_require_system_admin_api
    @limiter.limit("60 per minute")
    def revoke_binding_api(binding_id: int):
        m = _models()
        core = _core()
        db = m.db
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请求体格式无效。"), 400
        source = str(data.get("source") or "").strip().lower()
        if source and source not in {"channel", "qq"}:
            return jsonify(ok=False, error="INVALID_SOURCE", message="source 参数仅支持 channel 或 qq。"), 400

        ch_row = None
        qq_row = None
        if source == "channel":
            ch_row = db.session.get(m.ChannelBinding, binding_id)
        elif source == "qq":
            qq_row = db.session.get(m.QQUserBinding, binding_id)
        else:
            ch_row = db.session.get(m.ChannelBinding, binding_id)
            if ch_row is None:
                qq_row = db.session.get(m.QQUserBinding, binding_id)

        if ch_row is None and qq_row is None:
            return jsonify(ok=False, error="BINDING_NOT_FOUND", message="未找到对应的渠道绑定记录。"), 404

        admin_actor = db.session.get(m.User, current_user.id)
        now = datetime.utcnow()

        if ch_row is not None:
            channel_type = (ch_row.channel_type or "qqbot").strip().lower()
            bot_id = (ch_row.bot_id or "default").strip() or "default"
            ext_id = str(ch_row.external_user_id or "").strip()
            target_user_id = ch_row.user_id
            current_status = (ch_row.status or "").strip().lower()
        else:
            channel_type = "qqbot"
            bot_id = (qq_row.account_id or "default").strip() or "default"
            ext_id = str(qq_row.qq_openid or "").strip()
            target_user_id = qq_row.user_id
            current_status = (qq_row.status or "").strip().lower()

        if current_status == "revoked":
            return jsonify(
                ok=True,
                already_revoked=True,
                revoked_count=0,
                message="该绑定已处于撤销状态。",
            )

        target_user = db.session.get(m.User, target_user_id)

        if channel_type == "qqbot" and current_status == "active" and target_user is not None:
            res = core.unbind_qq_channel(
                target_user,
                account_id=bot_id,
                qq_openid=ext_id,
                actor=admin_actor,
            )
            return jsonify(
                ok=True,
                revoked_count=res.get("revoked_count", 1),
                message=f"已撤销用户 {target_user.username} 的 QQ 绑定（bot={bot_id}）。",
            )

        # Fallback for pending QQ bindings, non-qqbot channels, or orphan rows:
        # dual-write revoked, supersede pending QQActionRequests, and log audit entry.
        revoked_qq_ids = []
        if channel_type == "qqbot":
            matching_qq = m.QQUserBinding.query.filter_by(
                account_id=bot_id, qq_openid=ext_id
            ).all()
            if qq_row is not None and qq_row not in matching_qq:
                matching_qq.append(qq_row)
            for q_item in matching_qq:
                if q_item.status != "revoked":
                    q_item.status = "revoked"
                    q_item.updated_at = now
                revoked_qq_ids.append(q_item.id)
            matching_ch = m.ChannelBinding.query.filter_by(
                channel_type="qqbot", bot_id=bot_id, external_user_id=ext_id
            ).all()
            if ch_row is not None and ch_row not in matching_ch:
                matching_ch.append(ch_row)
            for c_item in matching_ch:
                if c_item.status != "revoked":
                    c_item.status = "revoked"
                    c_item.revoked_at = now
                    c_item.updated_at = now
        elif ch_row is not None:
            ch_row.status = "revoked"
            ch_row.revoked_at = now
            ch_row.updated_at = now

        if revoked_qq_ids:
            m.QQActionRequest.query.filter(
                m.QQActionRequest.binding_id.in_(revoked_qq_ids),
                m.QQActionRequest.status == "pending",
            ).update({"status": "superseded"}, synchronize_session=False)

        masked_ext = core.mask_openid(ext_id)
        m.LogManager.add_log(
            admin_actor,
            action="assistant_binding_revoked",
            status="success",
            module="qq" if channel_type == "qqbot" else "admin",
            target_object=f"渠道绑定:{channel_type}/{bot_id}",
            message=f"管理员撤销用户 {target_user_id} 的 {channel_type} 绑定（bot={bot_id}，标识={masked_ext}）",
            visible_to_admin=False,
            commit=False,
        )
        db.session.commit()
        return jsonify(ok=True, revoked_count=1, message="渠道绑定已撤销。")

    @bp.post("/api/admin/assistant/bots")
    @_require_system_admin_api
    @limiter.limit("60 per minute")
    def upsert_bot_api():
        m = _models()
        db = m.db
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请求体必须为 JSON 对象。"), 400

        bot_id = str(data.get("bot_id") or "").strip()
        if not bot_id or not _BOT_ID_RE.match(bot_id):
            return (
                jsonify(
                    ok=False,
                    error="INVALID_BOT_ID",
                    message="bot_id 仅允许 1~80 位字母、数字及 . _ : - 字符。",
                ),
                400,
            )

        display_name = str(data.get("display_name") or "").strip()
        if not display_name or len(display_name) > 120 or _has_control_chars(display_name):
            return (
                jsonify(
                    ok=False,
                    error="INVALID_DISPLAY_NAME",
                    message="机器人名称不能为空且不能超过 120 字。",
                ),
                400,
            )

        channel_type = str(data.get("channel_type") or "qqbot").strip().lower()
        if channel_type not in ALLOWED_CHANNEL_TYPES:
            return (
                jsonify(
                    ok=False,
                    error="INVALID_CHANNEL_TYPE",
                    message="不支持的渠道类型。",
                ),
                400,
            )

        status = str(data.get("status") or "active").strip().lower()
        if status not in ALLOWED_BOT_STATUSES:
            return (
                jsonify(
                    ok=False,
                    error="INVALID_STATUS",
                    message="状态仅支持 active、degraded 或 disabled。",
                ),
                400,
            )

        raw_quota = data.get("max_user_quota", DEFAULT_QQ_QUOTA)
        if isinstance(raw_quota, bool):
            return jsonify(ok=False, error="INVALID_QUOTA", message="用户配额上限必须为正整数。"), 400
        try:
            max_user_quota = int(raw_quota)
        except (TypeError, ValueError):
            return jsonify(ok=False, error="INVALID_QUOTA", message="用户配额上限必须为正整数。"), 400
        if not (1 <= max_user_quota <= 100000):
            return (
                jsonify(ok=False, error="INVALID_QUOTA", message="用户配额上限必须在 1 到 100000 之间。"),
                400,
            )

        raw_credentials = data.get("credentials")
        clear_credentials = bool(data.get("clear_credentials", False))
        encrypted_to_store = None
        should_update_credentials = False

        if raw_credentials is not None:
            if isinstance(raw_credentials, dict):
                cleaned_dict = {
                    str(k).strip(): v
                    for k, v in raw_credentials.items()
                    if str(k).strip() and not m.is_secret_mask(str(v) if v is not None else "")
                }
                if cleaned_dict:
                    serialized = json.dumps(cleaned_dict, ensure_ascii=False, separators=(",", ":"))
                    if len(serialized.encode("utf-8")) > MAX_CREDENTIALS_BYTES:
                        return jsonify(ok=False, error="CREDENTIALS_TOO_LARGE", message="凭证内容过大。"), 400
                    encrypted_to_store = m.encrypt_secret(serialized)
                    should_update_credentials = True
            elif isinstance(raw_credentials, str):
                trimmed = raw_credentials.strip()
                if trimmed and not m.is_secret_mask(trimmed):
                    if len(trimmed.encode("utf-8")) > MAX_CREDENTIALS_BYTES:
                        return jsonify(ok=False, error="CREDENTIALS_TOO_LARGE", message="凭证内容过大。"), 400
                    encrypted_to_store = m.encrypt_secret(trimmed)
                    should_update_credentials = True
            else:
                return (
                    jsonify(
                        ok=False,
                        error="INVALID_CREDENTIALS",
                        message="credentials 必须为字符串或 JSON 对象。",
                    ),
                    400,
                )

        if not should_update_credentials and clear_credentials:
            encrypted_to_store = None
            should_update_credentials = True

        now = datetime.utcnow()
        row = m.BotChannelConfig.query.filter_by(bot_id=bot_id).first()
        created = row is None
        if created:
            row = m.BotChannelConfig(
                channel_type=channel_type,
                bot_id=bot_id,
                display_name=display_name,
                max_user_quota=max_user_quota,
                encrypted_credentials=encrypted_to_store if should_update_credentials else None,
                status=status,
                created_at=now,
                updated_at=now,
            )
            db.session.add(row)
        else:
            row.channel_type = channel_type
            row.display_name = display_name
            row.max_user_quota = max_user_quota
            row.status = status
            if should_update_credentials:
                row.encrypted_credentials = encrypted_to_store
            row.updated_at = now

        db.session.flush()
        admin_actor = db.session.get(m.User, current_user.id)
        cred_note = "已更新加密凭证" if (should_update_credentials and encrypted_to_store) else (
            "已清空凭证" if should_update_credentials else "凭证保持不变"
        )
        m.LogManager.add_log(
            admin_actor,
            action="assistant_bot_saved",
            status="success",
            module="admin",
            target_object=f"机器人:{bot_id}",
            message=(
                f"{'新增' if created else '更新'}渠道机器人 {bot_id}"
                f"（渠道={channel_type}，配额={max_user_quota}，状态={status}，{cred_note}）"
            ),
            visible_to_admin=False,
            commit=False,
        )
        db.session.commit()

        active_counts = _collect_active_binding_sets(m)
        return jsonify(
            ok=True,
            created=created,
            bot=_serialize_bot(row, active_counts),
            message=f"机器人「{display_name}」配置已保存。",
        )

    @bp.post("/api/admin/assistant/bots/<int:bot_id>/status")
    @_require_system_admin_api
    @limiter.limit("60 per minute")
    def update_bot_status_api(bot_id: int):
        m = _models()
        db = m.db
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请求体格式无效。"), 400

        new_status = str(data.get("status") or "").strip().lower()
        if new_status not in ALLOWED_BOT_STATUSES:
            return (
                jsonify(
                    ok=False,
                    error="INVALID_STATUS",
                    message="状态仅支持 active、degraded 或 disabled。",
                ),
                400,
            )

        row = db.session.get(m.BotChannelConfig, bot_id)
        if row is None:
            return jsonify(ok=False, error="BOT_NOT_FOUND", message="未找到对应的渠道机器人配置。"), 404

        prev_status = row.status
        row.status = new_status
        row.updated_at = datetime.utcnow()

        admin_actor = db.session.get(m.User, current_user.id)
        m.LogManager.add_log(
            admin_actor,
            action="assistant_bot_status_updated",
            status="success",
            module="admin",
            target_object=f"机器人:{row.bot_id}",
            message=f"切换渠道机器人 {row.bot_id} 状态：{prev_status} -> {new_status}",
            visible_to_admin=False,
            commit=False,
        )
        db.session.commit()

        active_counts = _collect_active_binding_sets(m)
        return jsonify(
            ok=True,
            bot=_serialize_bot(row, active_counts),
            message=f"机器人「{row.display_name}」状态已切换为 {new_status}。",
        )

    return bp


def register(app, api) -> Blueprint:
    limiter = api["limiter"] if isinstance(api, dict) else api
    bp = create_blueprint(limiter)
    app.register_blueprint(bp)
    return bp
