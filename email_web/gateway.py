"""Embedded OpenAI-compatible Gateway for the email application.

This module intentionally has no dependency on mailbox configuration, SMTP
settings, backup credentials, or Codex invite data. It shares only the
application's authentication, CSRF and audit infrastructure.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import requests
from flask import Blueprint, Response, flash, jsonify, redirect, render_template, request, session, stream_with_context, url_for
from flask_login import current_user, login_required
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from models import (
    AuditLog,
    GatewayAPIKey,
    GatewayRateWindow,
    GatewayRoute,
    GatewayUpstream,
    GatewayUsage,
    LogManager,
    SYSTEM_ADMIN_USERNAME,
    db,
)

gateway_bp = Blueprint("gateway", __name__)
_FAILURE_THRESHOLD = 3
_CIRCUIT_BREAK_SECONDS = 300
_UPSTREAM_TIMEOUT_SECONDS = 120


def is_gateway_operator() -> bool:
    return bool(current_user.is_authenticated and current_user.username == SYSTEM_ADMIN_USERNAME)


def _client_ip() -> str:
    forwarded = request.headers.get("X-Forwarded-For", "")
    return (forwarded.split(",")[0].strip() or request.remote_addr or "")[:80]


def _client_device() -> str:
    return (request.headers.get("User-Agent") or "")[:1000]


def _audit(action: str, status: str, message: str) -> None:
    LogManager.add_log(
        current_user._get_current_object() if current_user.is_authenticated else None,
        action=action,
        status=status,
        message=message,
        ip_address=_client_ip(),
        device=_client_device(),
        visible_to_admin=False,
    )


def _safe_upstream_url(value: str) -> str | None:
    raw = (value or "").strip().rstrip("/")
    parsed = urlsplit(raw)
    if parsed.scheme != "https" or not parsed.netloc:
        return None
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        return None
    return raw


def _gateway_key_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _extract_gateway_key() -> str:
    candidate = (request.headers.get("X-API-Key") or "").strip()
    auth = (request.headers.get("Authorization") or "").strip()
    if not candidate and auth.lower().startswith("bearer "):
        candidate = auth[7:].strip()
    return candidate


def _api_error(message: str, status: int, code: str):
    return jsonify({"error": {"message": message, "type": "gateway_error", "code": code}}), status


def _authenticate_gateway_key() -> tuple[GatewayAPIKey | None, tuple | None]:
    secret = _extract_gateway_key()
    if not secret:
        return None, _api_error("Missing Gateway API key.", 401, "missing_api_key")
    key = GatewayAPIKey.query.filter_by(secret_hash=_gateway_key_hash(secret)).first()
    now = datetime.utcnow()
    if not key or not key.enabled or (key.expires_at and key.expires_at <= now):
        return None, _api_error("Invalid Gateway API key.", 401, "invalid_api_key")

    minute = now.replace(second=0, microsecond=0)
    window = GatewayRateWindow.query.filter_by(api_key_id=key.id, window_start=minute).first()
    if not window:
        window = GatewayRateWindow(api_key_id=key.id, window_start=minute, request_count=0)
        db.session.add(window)
        try:
            db.session.flush()
        except IntegrityError:
            db.session.rollback()
            key = GatewayAPIKey.query.filter_by(secret_hash=_gateway_key_hash(secret)).first()
            if not key or not key.enabled or (key.expires_at and key.expires_at <= now):
                return None, _api_error("Invalid Gateway API key.", 401, "invalid_api_key")
            window = GatewayRateWindow.query.filter_by(api_key_id=key.id, window_start=minute).first()
            if not window:
                return None, _api_error("Gateway rate window unavailable.", 503, "rate_window_unavailable")
    if window.request_count >= max(1, key.requests_per_minute):
        db.session.rollback()
        return None, _api_error("Gateway rate limit exceeded.", 429, "rate_limit_exceeded")
    window.request_count += 1
    key.last_used_at = now
    db.session.commit()
    return key, None


def _within_token_quota(key: GatewayAPIKey) -> bool:
    now = datetime.utcnow()
    if key.daily_token_limit is not None:
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        daily = db.session.query(func.coalesce(func.sum(GatewayUsage.total_tokens), 0)).filter(
            GatewayUsage.api_key_id == key.id,
            GatewayUsage.created_at >= day_start,
        ).scalar() or 0
        if daily >= key.daily_token_limit:
            return False
    if key.monthly_token_limit is not None:
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        monthly = db.session.query(func.coalesce(func.sum(GatewayUsage.total_tokens), 0)).filter(
            GatewayUsage.api_key_id == key.id,
            GatewayUsage.created_at >= month_start,
        ).scalar() or 0
        if monthly >= key.monthly_token_limit:
            return False
    return True


def _allowed_models(key: GatewayAPIKey) -> set[str]:
    try:
        values = json.loads(key.allowed_models_json or "[]")
    except (TypeError, ValueError, json.JSONDecodeError):
        return set()
    return {str(value).strip() for value in values if str(value).strip()}


def _key_allows_model(key: GatewayAPIKey, model: str) -> bool:
    allowed = _allowed_models(key)
    return not allowed or model in allowed


def _record_usage(key: GatewayAPIKey, route: GatewayRoute | None, model: str, status_code: int, latency_ms: int | None, usage: dict | None = None) -> None:
    usage = usage or {}
    db.session.add(GatewayUsage(
        api_key_id=key.id,
        upstream_id=route.upstream_id if route else None,
        public_model=model[:160],
        status_code=status_code,
        prompt_tokens=max(0, int(usage.get("prompt_tokens") or 0)),
        completion_tokens=max(0, int(usage.get("completion_tokens") or 0)),
        total_tokens=max(0, int(usage.get("total_tokens") or 0)),
        latency_ms=latency_ms,
    ))
    db.session.commit()


def _mark_upstream_result(upstream: GatewayUpstream, success: bool) -> None:
    if success:
        upstream.consecutive_failures = 0
        upstream.circuit_open_until = None
    else:
        upstream.consecutive_failures += 1
        if upstream.consecutive_failures >= _FAILURE_THRESHOLD:
            upstream.circuit_open_until = datetime.utcnow() + timedelta(seconds=_CIRCUIT_BREAK_SECONDS)
    db.session.commit()


def _route_for_model(model: str) -> GatewayRoute | None:
    return GatewayRoute.query.join(GatewayUpstream).filter(
        GatewayRoute.public_model == model,
        GatewayRoute.enabled.is_(True),
        GatewayUpstream.enabled.is_(True),
    ).first()


def _upstream_chat_url(base_url: str) -> str:
    return f"{base_url}/chat/completions" if base_url.endswith("/v1") else f"{base_url}/v1/chat/completions"


@gateway_bp.route("/admin/ai-gateway", methods=["GET", "POST"])
@login_required
def gateway_admin():
    if not is_gateway_operator():
        return "Not found.", 404

    if request.method == "POST":
        action = request.form.get("action") or ""
        if action == "add_upstream":
            name = (request.form.get("display_name") or "").strip()
            base_url = _safe_upstream_url(request.form.get("base_url") or "")
            secret = request.form.get("api_key") or ""
            if not name or not base_url or not secret:
                flash("请填写名称、HTTPS 地址和上游 API Key。", "danger")
            elif GatewayUpstream.query.filter_by(display_name=name).first():
                flash("该上游名称已存在。", "danger")
            else:
                upstream = GatewayUpstream(display_name=name, base_url=base_url)
                upstream.set_api_key(secret)
                db.session.add(upstream)
                db.session.commit()
                _audit("gateway_upstream_create", "success", f"新增 Gateway 上游：{name}")
                flash("上游已保存；密钥已加密且不会再次显示。", "success")
        elif action == "import_upstreams":
            try:
                entries = json.loads(request.form.get("upstreams_json") or "[]")
                if not isinstance(entries, list):
                    raise ValueError("expected array")
                created = skipped = 0
                for entry in entries:
                    if not isinstance(entry, dict):
                        skipped += 1
                        continue
                    name = str(entry.get("display_name") or "").strip()
                    base_url = _safe_upstream_url(str(entry.get("base_url") or ""))
                    secret = str(entry.get("api_key") or "")
                    if not name or not base_url or not secret or GatewayUpstream.query.filter_by(display_name=name).first():
                        skipped += 1
                        continue
                    upstream = GatewayUpstream(display_name=name, base_url=base_url)
                    upstream.set_api_key(secret)
                    db.session.add(upstream)
                    created += 1
                db.session.commit()
                _audit("gateway_upstream_import", "success", f"批量导入 Gateway 上游：新增 {created}，跳过 {skipped}")
                flash(f"导入完成：新增 {created}，跳过 {skipped}。", "success")
            except (TypeError, ValueError, json.JSONDecodeError):
                db.session.rollback()
                flash("导入失败：请提供合法 JSON 数组，且每项包含 display_name、base_url、api_key。", "danger")
        elif action == "add_route":
            public_model = (request.form.get("public_model") or "").strip()
            upstream_model = (request.form.get("upstream_model") or "").strip()
            upstream = db.session.get(GatewayUpstream, request.form.get("upstream_id", type=int))
            if not public_model or not upstream_model or not upstream:
                flash("请完整填写模型映射。", "danger")
            elif GatewayRoute.query.filter_by(public_model=public_model).first():
                flash("公开模型名已存在。", "danger")
            else:
                db.session.add(GatewayRoute(public_model=public_model, upstream_model=upstream_model, upstream_id=upstream.id))
                db.session.commit()
                _audit("gateway_route_create", "success", f"新增 Gateway 路由：{public_model}")
                flash("模型映射已保存。", "success")
        elif action == "create_key":
            label = (request.form.get("label") or "").strip()
            rpm = request.form.get("requests_per_minute", type=int) or 30
            daily_limit = request.form.get("daily_token_limit", type=int)
            monthly_limit = request.form.get("monthly_token_limit", type=int)
            allowed_models = sorted({item.strip() for item in (request.form.get("allowed_models") or "").split(",") if item.strip()})
            if not label:
                flash("请填写 API Key 名称。", "danger")
            else:
                plaintext = "gw_" + secrets.token_urlsafe(32)
                db.session.add(GatewayAPIKey(
                    label=label,
                    secret_hash=_gateway_key_hash(plaintext),
                    key_prefix=plaintext[:16],
                    requests_per_minute=max(1, min(rpm, 10000)),
                    allowed_models_json=json.dumps(allowed_models),
                    daily_token_limit=max(1, daily_limit) if daily_limit else None,
                    monthly_token_limit=max(1, monthly_limit) if monthly_limit else None,
                ))
                db.session.commit()
                session["gateway_new_key"] = plaintext
                _audit("gateway_key_create", "success", f"创建 Gateway API Key：{label}")
                flash("API Key 已创建，只会在本页显示一次。", "success")
        elif action in {"toggle_key", "toggle_upstream", "toggle_route"}:
            model = {"toggle_key": GatewayAPIKey, "toggle_upstream": GatewayUpstream, "toggle_route": GatewayRoute}[action]
            target = db.session.get(model, request.form.get("id", type=int))
            if not target:
                flash("目标不存在。", "danger")
            else:
                target.enabled = not target.enabled
                db.session.commit()
                _audit(f"gateway_{action}", "success", f"更新 Gateway {action} 状态")
                flash("状态已更新。", "success")
        return redirect(url_for("gateway.gateway_admin"))

    new_key = session.pop("gateway_new_key", None)
    upstreams = GatewayUpstream.query.order_by(GatewayUpstream.created_at.desc()).all()
    routes = GatewayRoute.query.order_by(GatewayRoute.public_model.asc()).all()
    keys = GatewayAPIKey.query.order_by(GatewayAPIKey.created_at.desc()).all()
    usage_rows = GatewayUsage.query.order_by(GatewayUsage.created_at.desc()).limit(100).all()
    audit_rows = AuditLog.query.filter(AuditLog.action.like("gateway_%")).order_by(AuditLog.requested_at.desc()).limit(100).all()
    total_tokens = db.session.query(func.coalesce(func.sum(GatewayUsage.total_tokens), 0)).scalar() or 0
    _audit("gateway_console_open", "success", "打开嵌入式 AI Gateway 管理后台")
    return render_template("ai_gateway_admin.html", upstreams=upstreams, routes=routes, keys=keys, usage_rows=usage_rows, audit_rows=audit_rows, total_tokens=total_tokens, new_key=new_key)


@gateway_bp.route("/gateway/v1/models", methods=["GET"])
def gateway_models():
    key, error = _authenticate_gateway_key()
    if error:
        return error
    if not _within_token_quota(key):
        return _api_error("Gateway token quota exceeded.", 429, "quota_exceeded")
    models = GatewayRoute.query.filter_by(enabled=True).join(GatewayUpstream).filter(GatewayUpstream.enabled.is_(True)).all()
    models = [item for item in models if _key_allows_model(key, item.public_model)]
    return jsonify({"object": "list", "data": [{"id": item.public_model, "object": "model", "owned_by": "embedded-gateway"} for item in models]})


@gateway_bp.route("/gateway/v1/chat/completions", methods=["POST"])
def gateway_chat_completions():
    key, error = _authenticate_gateway_key()
    if error:
        return error
    if not _within_token_quota(key):
        return _api_error("Gateway token quota exceeded.", 429, "quota_exceeded")
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        return _api_error("A JSON request with model is required.", 400, "invalid_request")
    model = payload["model"].strip()
    if not _key_allows_model(key, model):
        return _api_error("Model is not permitted for this API key.", 403, "model_not_permitted")
    route = _route_for_model(model)
    if not route:
        return _api_error("Model is unavailable.", 404, "model_not_found")
    if route.upstream.circuit_open_until and route.upstream.circuit_open_until > datetime.utcnow():
        return _api_error("Model is temporarily unavailable.", 503, "upstream_circuit_open")

    upstream_payload = dict(payload)
    upstream_payload["model"] = route.upstream_model
    started = time.monotonic()
    try:
        upstream_response = requests.post(
            _upstream_chat_url(route.upstream.base_url),
            json=upstream_payload,
            headers={"Authorization": f"Bearer {route.upstream.api_key}", "Content-Type": "application/json"},
            timeout=_UPSTREAM_TIMEOUT_SECONDS,
            stream=bool(payload.get("stream")),
        )
    except requests.RequestException:
        _mark_upstream_result(route.upstream, False)
        _record_usage(key, route, model, 502, int((time.monotonic() - started) * 1000))
        return _api_error("Upstream request failed.", 502, "upstream_unavailable")

    latency_ms = int((time.monotonic() - started) * 1000)
    if payload.get("stream"):
        _mark_upstream_result(route.upstream, upstream_response.status_code < 500)
        _record_usage(key, route, model, upstream_response.status_code, latency_ms)
        return Response(
            stream_with_context(upstream_response.iter_content(chunk_size=8192)),
            status=upstream_response.status_code,
            content_type=upstream_response.headers.get("Content-Type", "text/event-stream"),
        )

    try:
        response_body = upstream_response.json()
    except ValueError:
        response_body = {"error": {"message": "Upstream returned an invalid response."}}
    _mark_upstream_result(route.upstream, upstream_response.status_code < 500)
    _record_usage(key, route, model, upstream_response.status_code, latency_ms, response_body.get("usage") if isinstance(response_body, dict) else None)
    return jsonify(response_body), upstream_response.status_code
