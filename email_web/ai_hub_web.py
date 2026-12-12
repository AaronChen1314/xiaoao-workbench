"""Public read-only web routes and cached JSON APIs for the AI Hub section."""
from __future__ import annotations

from datetime import datetime
from flask import Blueprint, abort, jsonify, make_response, render_template, request
from flask_login import current_user, login_required

from ai_hub_service import (
    AiHubService,
    AiHubValidationError,
    _sanitize_deep,
    merge_reset_overrides,
    naive_utc_to_shanghai_iso,
    shanghai_input_to_naive_utc,
)
from permissions_catalog import user_has_permission

_VALID_TABS = ("selected", "all", "hot", "leaderboard", "resets")
_VALID_RESET_PRODUCTS = ("antigravity", "codex")


def _public_json(payload: dict, status: int = 200):
    response = jsonify(payload)
    response.status_code = status
    if status == 200:
        response.headers["Cache-Control"] = "public, max-age=60, stale-while-revalidate=180"
    else:
        response.headers["Cache-Control"] = "no-store"
    return response


def _private_html(html: str, status: int = 200):
    response = make_response(html, status)
    response.headers["Cache-Control"] = "private, no-store"
    response.vary.add("Cookie")
    return response


def create_blueprint(limiter, service: AiHubService | None = None) -> Blueprint:
    """Create the `/ai-hub` and `/api/ai-hub/*` blueprint."""
    hub = service or AiHubService()
    bp = Blueprint("ai_hub", __name__)

    @bp.before_request
    def _check_authenticated_access():
        if request.path.startswith("/admin/quota-resets") or request.path.startswith("/api/admin/quota-resets"):
            if not current_user.is_authenticated:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "请先登录系统管理员账号。"}), 401
                return None  # @login_required on route handles redirect
            if not current_user.is_system_admin:
                if request.path.startswith("/api/"):
                    return jsonify({"error": "仅系统管理员可操作额度重置管理。"}), 403
                abort(403)
            return None
        if current_user.is_authenticated and not user_has_permission(current_user, "ai_hub.view"):
            if request.path.startswith("/api/"):
                return jsonify({"error": "当前账号无权访问 AI 情报模块，请联系系统管理员。"}), 403
            abort(403)

    @bp.errorhandler(AiHubValidationError)
    def _handle_validation_error(exc: AiHubValidationError):
        return _public_json({"error": str(exc)}, status=400)

    @bp.get("/ai-hub")
    @bp.get("/ai-hub/<tab>")
    def page(tab: str | None = None):
        requested = (tab or request.args.get("tab") or "selected").strip().lower()
        initial_tab = requested if requested in _VALID_TABS else "selected"
        req_product = (request.args.get("product") or "antigravity").strip().lower()
        initial_product = req_product if req_product in _VALID_RESET_PRODUCTS else "antigravity"
        return _private_html(
            render_template("ai_hub.html", initial_tab=initial_tab, initial_product=initial_product)
        )

    def _load_override(product: str):
        from models import QuotaResetOverride
        return QuotaResetOverride.query.filter_by(product=product).first()

    @bp.get("/api/ai-hub/resets")
    @limiter.limit("60 per minute")
    def api_resets():
        product = (request.args.get("product") or "antigravity").strip().lower()
        scope = (request.args.get("scope") or "recent").strip().lower()
        data = hub.get_resets(product=product, scope=scope)
        override = _load_override(product)
        merged = merge_reset_overrides(data, override, now_ts=hub.clock())
        merged.pop("source", None)
        resp = jsonify(_sanitize_deep(merged))
        resp.status_code = 200
        resp.headers["Cache-Control"] = "no-cache"
        return resp

    @bp.get("/admin/quota-resets")
    @login_required
    def admin_resets_page():
        if not current_user.is_system_admin:
            abort(403)
        return _private_html(render_template("quota_reset_admin.html"))

    @bp.get("/api/admin/quota-resets")
    @login_required
    @limiter.limit("60 per minute")
    def api_admin_resets_get():
        if not current_user.is_system_admin:
            return jsonify({"error": "仅系统管理员可访问。"}), 403
        from models import AuditLog
        products = {}
        for prod in _VALID_RESET_PRODUCTS:
            api_data = hub.get_resets(product=prod, scope="recent")
            override = _load_override(prod)
            products[prod] = merge_reset_overrides(api_data, override, now_ts=hub.clock())
        logs = (
            AuditLog.query.filter(AuditLog.action.like("quota_reset_%"))
            .order_by(AuditLog.requested_at.desc(), AuditLog.id.desc())
            .limit(20)
            .all()
        )
        return jsonify({
            "products": products,
            "logs": [
                {
                    "id": row.id,
                    "action": row.action,
                    "status": row.status,
                    "message": row.message,
                    "username": row.user.username if row.user else "system",
                    "createdAt": naive_utc_to_shanghai_iso(row.requested_at),
                }
                for row in logs
            ],
        })

    @bp.post("/api/admin/quota-resets/<product>")
    @login_required
    @limiter.limit("30 per minute")
    def api_admin_resets_update(product: str):
        if not current_user.is_system_admin:
            return jsonify({"error": "仅系统管理员可修改额度重置设置。"}), 403
        prod = (product or "").strip().lower()
        if prod not in _VALID_RESET_PRODUCTS:
            return jsonify({"error": "产品参数无效。"}), 400
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return jsonify({"error": "请求体必须为 JSON。"}), 400

        action = str(body.get("action") or "save_all").strip()
        if action not in {"save_manual", "clear_manual", "save_hard_reset", "clear_hard_reset", "save_all"}:
            return jsonify({"error": "无效的操作类型。"}), 400

        from models import db, QuotaResetOverride, LogManager

        row = QuotaResetOverride.query.filter_by(product=prod).first()
        if row is None:
            row = QuotaResetOverride(product=prod)
            db.session.add(row)

        actor = current_user._get_current_object()
        now_utc = datetime.utcnow()
        audit_actions: list[tuple[str, str]] = []

        if action in {"save_manual", "save_all"} and "manualLastResetAt" in body:
            raw_manual = body.get("manualLastResetAt")
            if raw_manual in (None, ""):
                row.manual_last_reset_at = None
                audit_actions.append(("quota_reset_manual_clear", f"{prod} 清除人工上次重置时间"))
            else:
                parsed_manual = shanghai_input_to_naive_utc(raw_manual)
                if parsed_manual is None:
                    return jsonify({"error": "上次重置时间格式无效（需为北京时间精确到分钟）。"}), 400
                row.manual_last_reset_at = parsed_manual
                audit_actions.append(
                    ("quota_reset_manual_set", f"{prod} 设置人工上次重置时间为 {naive_utc_to_shanghai_iso(parsed_manual)}")
                )
        elif action == "clear_manual":
            row.manual_last_reset_at = None
            audit_actions.append(("quota_reset_manual_clear", f"{prod} 清除人工上次重置时间"))

        if action in {"save_hard_reset", "save_all"} and (
            "hardResetEnabled" in body or "hardResetTargetAt" in body
        ):
            enabled = bool(body.get("hardResetEnabled"))
            raw_target = body.get("hardResetTargetAt")
            if not enabled:
                row.hard_reset_enabled = False
                if raw_target in (None, ""):
                    row.hard_reset_target_at = None
                audit_actions.append(("quota_reset_hard_clear", f"{prod} 关闭硬重置倒计时"))
            else:
                parsed_target = shanghai_input_to_naive_utc(raw_target)
                if parsed_target is None:
                    return jsonify({"error": "开启硬重置倒计时时，必须提供有效目标时间（北京时间精确到分钟）。"}), 400
                row.hard_reset_enabled = True
                row.hard_reset_target_at = parsed_target
                audit_actions.append(
                    ("quota_reset_hard_set", f"{prod} 开启硬重置倒计时，目标时间 {naive_utc_to_shanghai_iso(parsed_target)}")
                )
        elif action == "clear_hard_reset":
            row.hard_reset_enabled = False
            row.hard_reset_target_at = None
            audit_actions.append(("quota_reset_hard_clear", f"{prod} 清除硬重置倒计时"))

        row.updated_by_id = actor.id
        row.updated_by_username = actor.display_name or actor.username
        row.updated_at = now_utc

        for act_key, msg in audit_actions:
            LogManager.add_log(
                actor,
                action=act_key,
                status="success",
                message=msg,
                visible_to_admin=False,
                commit=False,
            )
        db.session.commit()

        api_data = hub.get_resets(product=prod, scope="recent")
        merged = merge_reset_overrides(api_data, row, now_ts=hub.clock())
        return jsonify({"ok": True, "data": merged})

    @bp.get("/api/ai-hub/items")
    @limiter.limit("90 per minute")
    def api_items():
        mode = (request.args.get("mode") or "selected").strip().lower()
        window = (request.args.get("window") or "24h").strip().lower()
        category = (request.args.get("category") or "").strip().lower()
        q = request.args.get("q") or ""
        cursor = request.args.get("cursor") or ""
        raw_limit = request.args.get("limit") or "20"
        try:
            limit = int(raw_limit)
        except ValueError:
            raise AiHubValidationError("每页条数格式无效")
        return _public_json(
            hub.get_items(mode=mode, window=window, category=category, q=q, limit=limit, cursor=cursor)
        )

    @bp.get("/api/ai-hub/hot-topics")
    @limiter.limit("60 per minute")
    def api_hot_topics():
        return _public_json(hub.get_hot_topics())

    @bp.get("/api/ai-hub/stories/<public_id>")
    @limiter.limit("60 per minute")
    def api_story(public_id: str):
        return _public_json(hub.get_story(public_id))

    @bp.get("/api/ai-hub/leaderboard")
    @limiter.limit("60 per minute")
    def api_leaderboard():
        board = (request.args.get("board") or "overall").strip().lower()
        return _public_json(hub.get_leaderboard(board=board))

    @bp.get("/api/ai-hub/leaderboard/model/<slug>")
    @limiter.limit("60 per minute")
    def api_leaderboard_model(slug: str):
        return _public_json(hub.get_leaderboard_model(slug))

    return bp
