"""Web-native XiaoAo Assistant (conversation, voice STT, meeting/secretary tools, and QQ self-bind)."""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta, timezone

import requests
from flask import Blueprint, abort, current_app, jsonify, make_response, render_template, request
from flask_login import current_user, login_required

MAX_AUDIO_BYTES = 5 * 1024 * 1024
MAX_HISTORY_FOR_LLM = 10
MAX_TOOL_ROUNDS = 4

_SECRETARY_ACTIONS = frozenset({
    "agenda",
    "secretary_status",
    "secretary_settings",
    "weather_current",
    "memo_create",
    "memo_list",
    "memo_done",
    "memo_delete",
    "memo_update",
    "memo_archive",
    "memo_restore",
    "memo_reopen",
    "memo_batch",
})

_TOOL_PARAMETERS = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "action": {
            "type": "string",
            "enum": [
                "agenda",
                "weather_current",
                "secretary_status",
                "secretary_settings",
                "memo_create",
                "memo_list",
                "memo_done",
                "memo_delete",
                "memo_update",
                "memo_archive",
                "memo_restore",
                "memo_reopen",
                "memo_batch",
                "query",
                "resolve_contacts",
                "prepare",
            ],
            "description": "要执行的助手动作。新建/修改/取消腾讯会议使用 prepare（生成待用户点击确认的草稿）；参加已有会议提醒使用 memo_create。",
        },
        "operation": {"type": "string", "enum": ["create", "update", "cancel"]},
        "title": {"type": "string", "maxLength": 200},
        "start_time": {"type": "string", "description": "带时区的 ISO-8601 时间，例如 +08:00"},
        "duration_minutes": {"type": "integer", "enum": [30, 60, 90, 120, 180, 240]},
        "participant_names": {"type": "array", "items": {"type": "string"}, "maxItems": 100},
        "contact_ids": {"type": "array", "items": {"type": "integer"}, "maxItems": 100},
        "booking_id": {"type": "integer"},
        "upcoming": {"type": "boolean"},
        "scope": {"type": "string", "enum": ["mine", "team"]},
        "from": {"type": "string"},
        "until": {"type": "string"},
        "text": {"type": "string", "maxLength": 1000},
        "due_at": {"type": ["string", "null"], "description": "带时区 ISO-8601 提醒时间"},
        "deadline_at": {"type": ["string", "null"], "description": "带时区 ISO-8601 截止时间"},
        "memo_id": {"type": "integer"},
        "memo_query": {"type": "string", "maxLength": 120},
        "priority": {"type": "string", "enum": ["low", "normal", "high"]},
        "view": {"type": "string", "enum": ["all", "today", "tomorrow", "week", "overdue", "focus"]},
        "q": {"type": "string", "maxLength": 120},
        "status_filter": {"type": "string", "enum": ["open", "done", "archived", "deleted", "all"]},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
        "repeat": {"type": "string", "enum": ["none", "daily", "weekly", "weekdays", "monthly"]},
        "repeat_until": {"type": ["string", "null"]},
        "location": {"type": "string", "maxLength": 160},
        "timezone": {"type": "string", "maxLength": 64},
        "morning_enabled": {"type": "boolean"},
        "morning_time": {"type": "string"},
        "evening_enabled": {"type": "boolean"},
        "evening_time": {"type": "string"},
        "temperature_drop_threshold": {"type": "number", "minimum": 1, "maximum": 20},
        "enabled": {"type": "boolean"},
        "qq_enabled": {"type": "boolean"},
        "email_enabled": {"type": "boolean"},
        "meeting_reminders_enabled": {"type": "boolean"},
        "meeting_reminder_minutes": {"type": "integer", "minimum": 1, "maximum": 120},
        "quiet_enabled": {"type": "boolean"},
        "quiet_start": {"type": "string"},
        "quiet_end": {"type": "string"},
        "work_hours_only": {"type": "boolean"},
        "work_start": {"type": "string"},
        "work_end": {"type": "string"},
        "work_days": {"type": "string"},
        "notification_interval_minutes": {"type": "integer", "minimum": 0, "maximum": 120},
        "expected_revision": {"type": "integer"},
        "include_done": {"type": "boolean"},
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": 10,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "memo_create",
                            "memo_update",
                            "memo_done",
                            "memo_delete",
                            "memo_archive",
                            "memo_restore",
                            "memo_reopen",
                        ],
                    },
                    "text": {"type": "string", "maxLength": 1000},
                    "due_at": {"type": ["string", "null"]},
                    "deadline_at": {"type": ["string", "null"]},
                    "priority": {"type": "string", "enum": ["low", "normal", "high"]},
                    "memo_id": {"type": "integer"},
                    "memo_query": {"type": "string", "maxLength": 120},
                    "expected_revision": {"type": "integer"},
                    "repeat": {"type": "string", "enum": ["none", "daily", "weekly", "weekdays", "monthly"]},
                    "repeat_until": {"type": ["string", "null"]},
                },
                "required": ["action"],
            },
        },
    },
    "required": ["action"],
}


def _models():
    import models as active_models
    return active_models


def _core():
    import assistant_core as active_core
    return active_core


def _user_has_permission(user, key: str) -> bool:
    import permissions_catalog as active_perm
    return active_perm.user_has_permission(user, key)


def _secretary_error_cls():
    import secretary as active_secretary
    return active_secretary.SecretaryError


def _notification_router():
    try:
        import notification_router as active_router
        return active_router
    except ImportError:
        return None


def _llm_config() -> dict:
    if saved := _saved_provider_config("llm"):
        return saved
    base_url = (
        os.environ.get("WEB_ASSISTANT_LLM_BASE_URL")
        or os.environ.get("MEETING_LLM_BASE_URL")
        or current_app.config.get("WEB_ASSISTANT_LLM_BASE_URL")
        or ""
    ).strip()
    api_key = (
        os.environ.get("WEB_ASSISTANT_LLM_API_KEY")
        or os.environ.get("MEETING_LLM_API_KEY")
        or current_app.config.get("WEB_ASSISTANT_LLM_API_KEY")
        or ""
    ).strip()
    model = (
        os.environ.get("WEB_ASSISTANT_LLM_MODEL")
        or os.environ.get("MEETING_LLM_MODEL")
        or current_app.config.get("WEB_ASSISTANT_LLM_MODEL")
        or ""
    ).strip()
    return {
        "configured": bool(base_url and model),
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "model": model,
    }


def _stt_config() -> dict:
    if saved := _saved_provider_config("stt"):
        return saved
    base_url = (
        os.environ.get("WEB_ASSISTANT_STT_BASE_URL")
        or os.environ.get("MEETING_STT_BASE_URL")
        or current_app.config.get("WEB_ASSISTANT_STT_BASE_URL")
        or ""
    ).strip()
    api_key = (
        os.environ.get("WEB_ASSISTANT_STT_API_KEY")
        or os.environ.get("MEETING_STT_API_KEY")
        or current_app.config.get("WEB_ASSISTANT_STT_API_KEY")
        or ""
    ).strip()
    model = (
        os.environ.get("WEB_ASSISTANT_STT_MODEL")
        or os.environ.get("MEETING_STT_MODEL")
        or current_app.config.get("WEB_ASSISTANT_STT_MODEL")
        or ""
    ).strip()
    return {
        "configured": bool(base_url and model),
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "model": model,
    }


def _saved_provider_config(kind):
    if not current_app.config.get("XIAOAO_WINDOWS_LOCAL"):
        return None
    m = _models()
    provider = m.db.session.get(m.AssistantProviderSettings, kind)
    if provider is None:
        return None
    return {
        "configured": True,
        "base_url": provider.base_url,
        "api_key": m.decrypt_secret(provider.encrypted_api_key),
        "model": provider.model,
        "saved_locally": True,
    }


def _get_or_create_conversation(user_id: int, conversation_id: int | None = None):
    return _core().get_or_create_unified_conversation(
        user_id,
        channel_type="web",
        conversation_id=conversation_id,
    )


def _serialize_message(msg) -> dict:
    return {
        "id": msg.id,
        "role": msg.role,
        "content": msg.content,
        "channel_type": msg.channel_type,
        "tool_name": msg.tool_name,
        "created_at": msg.created_at.isoformat() + "Z",
    }


def _latest_pending_action(user_id: int, conversation_id: int):
    m = _models()
    core = _core()
    now = datetime.utcnow()
    row = (
        m.AssistantActionRequest.query.filter(
            m.AssistantActionRequest.user_id == user_id,
            m.AssistantActionRequest.conversation_id == conversation_id,
            m.AssistantActionRequest.status == "pending",
            m.AssistantActionRequest.expires_at > now,
        )
        .order_by(m.AssistantActionRequest.id.desc())
        .first()
    )
    return core.serialize_action_request(row) if row else None


def _shanghai_time_str(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone(timedelta(hours=8))).strftime("%m-%d %H:%M")
    except Exception:
        return str(iso_str)


def _format_memos_reply(data: dict) -> str:
    memos = [item for item in (data.get("memos") or []) if item.get("status") == "open"]
    if data.get("view") == "focus":
        scope = data.get("focus") or {}
        if not memos:
            return f"今天重点待办（{scope.get('date', '今日')}）：暂无符合条件的未完成重点待办。"
        lines = [f"今天重点待办（{scope.get('date', '今日')}，最多 3 项）："]
        for idx, item in enumerate(memos[:3], 1):
            extra = []
            if item.get("deadline_at"):
                extra.append(f"截止 {_shanghai_time_str(item['deadline_at'])}")
            if item.get("due_at"):
                extra.append(f"提醒 {_shanghai_time_str(item['due_at'])}")
            lines.append(f"{idx}. {item.get('text', '')}" + (f"（{' · '.join(extra)}）" if extra else ""))
        return "\n".join(lines)
    if not memos:
        return "当前没有未完成备忘。"
    lines = ["未完成备忘："]
    for item in memos[:10]:
        tag = "【重要】" if item.get("priority") == "high" else ""
        due = f" · 提醒 {_shanghai_time_str(item['due_at'])}" if item.get("due_at") else ""
        dl = f" · 截止 {_shanghai_time_str(item['deadline_at'])}" if item.get("deadline_at") else ""
        lines.append(f"• #{item.get('id')} {tag}{item.get('text', '')}{due}{dl}")
    if len(memos) > 10 or data.get("has_more"):
        lines.append("还有更多备忘，可在「个人秘书」页面查看。")
    return "\n".join(lines)


def _format_meetings_reply(data: dict) -> str:
    bookings = data.get("bookings") or []
    if not bookings:
        return "未来没有已预约的腾讯会议。"
    lines = ["未来腾讯会议："]
    for b in bookings[:10]:
        code = f" · 会议号 {b['meeting_code']}" if b.get("meeting_code") else ""
        lines.append(f"• #{b.get('id')} {b.get('title', '')}（{_shanghai_time_str(b.get('start_time'))}，{b.get('status', '')}）{code}")
    return "\n".join(lines)


def _fast_path_intent(text: str) -> dict | None:
    cleaned = str(text or "").strip().rstrip("。！!？?").strip()
    lower = cleaned.lower()
    if cleaned in {"确认", "确认执行", "确认预约", "确认修改", "确认取消"}:
        return {"kind": "confirm", "confirmed": True}
    if cleaned in {"放弃", "放弃操作", "撤回草稿", "算了", "不用了"}:
        return {"kind": "confirm", "confirmed": False}
    if cleaned in {"查天气", "天气", "今天天气", "现在天气", "实时天气", "天气怎么样"}:
        return {"kind": "tool", "tool": {"action": "weather_current"}}
    if cleaned in {"今天重点", "今日重点", "重点待办", "今天重点待办"}:
        return {"kind": "tool", "tool": {"action": "memo_list", "view": "focus"}}
    if cleaned in {"今天日程", "今日日程", "今天安排"}:
        return {"kind": "tool", "tool": {"action": "agenda", "view": "today"}}
    if cleaned in {"明天日程", "明日日程"}:
        return {"kind": "tool", "tool": {"action": "agenda", "view": "tomorrow"}}
    if cleaned in {"本周日程", "这周日程"}:
        return {"kind": "tool", "tool": {"action": "agenda", "view": "week"}}
    if cleaned in {"全部日程", "日程", "日程表"}:
        return {"kind": "tool", "tool": {"action": "agenda", "view": "all"}}
    if cleaned in {"未完成备忘", "备忘", "备忘录", "待办", "我的待办", "查备忘"}:
        return {"kind": "tool", "tool": {"action": "memo_list", "status_filter": "open"}}
    if cleaned in {"未来会议", "我的会议", "查会议", "会议列表", "近期会议"}:
        return {"kind": "tool", "tool": {"action": "query", "upcoming": True}}
    if lower in {"帮助", "菜单", "你能做什么", "help"}:
        return {"kind": "help"}
    return None


def _execute_web_tool(user_id: int, conversation_id: int, tool_args: dict, api: dict, *, client_request_id: str | None = None) -> tuple[dict, dict | None]:
    m = _models()
    core = _core()
    SecretaryErrorCls = _secretary_error_cls()
    user = m.db.session.get(m.User, user_id)
    if not user or not user.is_active:
        raise core.AssistantCoreError("ACCOUNT_INACTIVE", "当前账号不可用", status=403)
    action = str((tool_args or {}).get("action") or "").strip().lower()
    if action in _SECRETARY_ACTIONS:
        if not _user_has_permission(user, "secretary.use"):
            raise core.AssistantCoreError("PERMISSION_DENIED", "当前账号未开通个人秘书权限，请联系团队管理员。", status=403)
        try:
            effective = dict(tool_args)
            if (
                action in {"memo_update", "memo_done", "memo_delete", "memo_archive", "memo_restore", "memo_reopen"}
                and not effective.get("memo_id")
                and effective.get("memo_query") in {"这条", "这件事", "刚才那条", "上一条"}
            ):
                ref_id = core.get_shared_conversation_state(user.id).get("last_memo_id")
                if ref_id:
                    effective["memo_id"] = ref_id
            result = core.execute_secretary_action(user, effective)
            if action in {"memo_batch", "agenda"}:
                core.update_shared_conversation_state(
                    user.id,
                    {"last_memo_id": None, "last_memo_source": "web", "last_memo_updated_at": time.time()},
                    channel_type="web",
                )
            elif isinstance(result.get("memo"), dict):
                core.update_shared_conversation_state(
                    user.id,
                    {"last_memo_id": result["memo"]["id"], "last_memo_source": "web", "last_memo_updated_at": time.time()},
                    channel_type="web",
                )
            elif isinstance(result.get("memos"), list):
                single_id = result["memos"][0]["id"] if len(result["memos"]) == 1 else None
                core.update_shared_conversation_state(
                    user.id,
                    {"last_memo_id": single_id, "last_memo_source": "web", "last_memo_updated_at": time.time()},
                    channel_type="web",
                )
            m.db.session.commit()
            if action in {"memo_create", "memo_update", "memo_batch", "memo_reopen", "memo_restore", "secretary_settings"}:
                core.notify_lane("secretary")
            return result, None
        except SecretaryErrorCls as exc:
            m.db.session.rollback()
            raise core.AssistantCoreError(exc.code, exc.message, status=exc.status) from None
    if action == "query":
        if not api["meeting_enabled"]() or not _user_has_permission(user, "meeting.calendar.view"):
            raise core.AssistantCoreError("MEETING_ACCESS_REVOKED", "当前账号暂无查看会议日历权限", status=403)
        return core.query_user_meetings(user, tool_args, api), None
    if action == "resolve_contacts":
        if not api["meeting_enabled"]() or not api["meeting_access_allowed"](user):
            raise core.AssistantCoreError("MEETING_ACCESS_REVOKED", "当前账号未开通腾讯会议预约权限", status=403)
        corrections = []
        contacts = core.resolve_contacts(user, tool_args, corrections=corrections)
        return {
            "contacts": [{"id": c.id, "name": c.name, "email": c.email, "qq_bound": bool(c.qq_openid)} for c in contacts],
            "name_corrections": corrections,
        }, None
    if action == "prepare":
        conv = m.db.session.get(m.AssistantConversation, conversation_id)
        result = core.prepare_web_meeting_action(user, conv, tool_args, api, client_request_id=client_request_id)
        m.db.session.commit()
        pending = {
            "action_id": result["action_id"],
            "operation": result["operation"],
            "status": "pending",
            "expires_at": result["expires_at"],
            "summary": result["summary"],
        }
        return result, pending
    raise core.AssistantCoreError("UNSUPPORTED_ACTION", "网页助手暂不支持该操作")


def _call_llm_completion(cfg: dict, messages: list[dict]) -> dict:
    headers = {"Content-Type": "application/json"}
    if cfg["api_key"]:
        headers["Authorization"] = f"Bearer {cfg['api_key']}"
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "assistant_action",
                    "description": "小奥同学个人秘书与腾讯会议助手。支持查天气、管理备忘提醒、查看日程、查询会议和生成会议操作草稿（prepare）。不得伪造结果或直接确认会议。",
                    "parameters": _TOOL_PARAMETERS,
                },
            }
        ],
        "tool_choice": "auto",
        "temperature": 0.2,
    }
    resp = requests.post(
        f"{cfg['base_url']}/chat/completions",
        headers=headers,
        json=payload,
        timeout=(3, 25),
        **({"allow_redirects": False} if cfg.get("saved_locally") else {}),
    )
    resp.raise_for_status()
    if cfg.get("saved_locally") and resp.is_redirect:
        raise requests.HTTPError("Model endpoint redirected")
    return resp.json()


def _system_prompt(user, shared_state: dict | None = None) -> str:
    now_bj = datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M %A")
    name = user.display_name or user.username
    state_hint = ""
    if isinstance(shared_state, dict):
        parts = []
        if shared_state.get("last_memo_id"):
            parts.append(f"最近操作备忘 ID={shared_state['last_memo_id']}")
        if shared_state.get("last_booking_id"):
            parts.append(f"最近操作会议 ID={shared_state['last_booking_id']}")
        if parts:
            state_hint = "\n跨端最近上下文：" + "，".join(parts) + "。"
    return (
        f"你是「小奥同学」，正在通过小奥工作台网页端为「{name}」提供个人智能助理服务。"
        f"当前北京时间：{now_bj}（时区 Asia/Shanghai，+08:00）。\n"
        "能力范围：腾讯会议查询与预约/修改/取消草稿（prepare）、个人备忘与定时提醒（memo_*）、"
        "统一日程（agenda）、天气查询（weather_current）、早晚报及免打扰设置（secretary_settings）。\n"
        "历史消息中带「[来自QQ]」前缀的记录来自用户绑定的 QQ 端，可自然续接上下文。\n"
        "规则：\n"
        "1. 必须先调用 assistant_action 工具再回答业务结果，禁止猜测天气、会议号或备忘内容。\n"
        "2. 新建/修改/取消腾讯会议时调用 action='prepare' 生成草稿，然后提醒用户在界面确认卡片点击「确认执行」或回复「确认」；提醒参加已有会议请使用 memo_create。\n"
        "3. 不支持邮件验证码对话提取，如用户询问提取验证码请引导前往「邮件获取」页面。\n"
        "4. 回复简洁清晰、必要时分点。"
        + state_hint
    )


def register(app, api: dict):
    """Register Web Assistant blueprint and runtime config defaults."""
    app.config.setdefault("WEB_ASSISTANT_ENABLED", os.environ.get("WEB_ASSISTANT_ENABLED", "true").lower() == "true")
    app.config.setdefault("QQ_SELF_BIND_ENABLED", os.environ.get("QQ_SELF_BIND_ENABLED", "true").lower() == "true")
    app.config.setdefault("WEB_PUSH_ENABLED", os.environ.get("WEB_PUSH_ENABLED", "true").lower() == "true")

    limiter = api["limiter"]
    bp = Blueprint("web_assistant", __name__)

    @bp.errorhandler(429)
    def _rate_limited(_exc):
        try:
            if current_user.is_authenticated:
                _core().record_assistant_usage(current_user.id, "web", rate_limited=True, commit=True)
        except Exception:
            _models().db.session.rollback()
        return jsonify(ok=False, error="RATE_LIMIT", message="请求过于频繁，请稍后再试。"), 429

    @bp.before_request
    def _guard():
        if not current_app.config.get("WEB_ASSISTANT_ENABLED", True):
            abort(404)
        if not current_user.is_authenticated:
            if request.path.startswith("/api/"):
                return jsonify(ok=False, error="AUTH_REQUIRED", message="请先登录工作台账号。"), 401
            return None  # @login_required handles HTML redirect
        if not _user_has_permission(current_user, "assistant.web.use"):
            if request.path.startswith("/api/"):
                return jsonify(ok=False, error="PERMISSION_DENIED", message="当前账号未开通网页小奥同学权限，请联系管理员。"), 403
            abort(403)

    @bp.get("/assistant")
    @login_required
    def page():
        resp = make_response(
            render_template(
                "assistant.html",
                llm_configured=_llm_config()["configured"],
                stt_configured=_stt_config()["configured"],
                qq_binding_status=_core().get_user_binding_status(current_user),
            )
        )
        resp.headers["Cache-Control"] = "private, no-store"
        resp.vary.add("Cookie")
        return resp

    @bp.get("/api/assistant/bootstrap")
    @login_required
    def bootstrap():
        m = _models()
        conv = _get_or_create_conversation(current_user.id)
        m.db.session.commit()
        rows = (
            m.AssistantMessage.query.filter_by(conversation_id=conv.id, user_id=current_user.id)
            .order_by(m.AssistantMessage.id.desc())
            .limit(30)
            .all()
        )
        rows.reverse()
        resp = jsonify(
            ok=True,
            conversation={"id": conv.id, "title": conv.title},
            messages=[_serialize_message(r) for r in rows],
            pending_action=_latest_pending_action(current_user.id, conv.id),
            capabilities={
                "llm_configured": _llm_config()["configured"],
                "stt_configured": _stt_config()["configured"],
                "secretary_allowed": bool(_user_has_permission(current_user, "secretary.use")),
                "meeting_allowed": bool(api["meeting_enabled"]() and api["meeting_access_allowed"](current_user)),
            },
            qq_binding=_core().get_user_binding_status(current_user),
        )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/api/assistant/conversations/reset")
    @login_required
    @limiter.limit("12 per minute")
    def reset_conversation():
        m = _models()
        conv = m.AssistantConversation(user_id=current_user.id, title="小奥同学对话", active_channel="web")
        m.db.session.add(conv)
        m.db.session.commit()
        return jsonify(ok=True, conversation={"id": conv.id, "title": conv.title}, messages=[], pending_action=None)

    @bp.post("/api/assistant/chat")
    @login_required
    @limiter.limit("20 per minute")
    def chat():
        m = _models()
        db = m.db
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请求必须是 JSON 对象。"), 400
        text = str(data.get("message") or "").strip()
        if not text or len(text) > 4000:
            return jsonify(ok=False, error="INVALID_MESSAGE", message="请输入 1 至 4000 字的消息内容。"), 400
        from qq_member_invites import InvitationError, issue_invitation, parse_invite_command
        invite = parse_invite_command(text)
        if invite:
            if not current_user.is_system_admin:
                return jsonify(ok=False, message="只有管理员可以邀请新成员。"), 403
            if not current_app.config.get("QQ_ASSISTANT_ENABLED"):
                return jsonify(ok=False, message="请先启用 QQ 小奥同学。"), 503
            try:
                link = issue_invitation(current_user, *invite)
            except InvitationError as exc:
                db.session.rollback()
                return jsonify(ok=False, message=str(exc)), exc.status
            # An invitation is a bearer link. Keep it out of persisted chat and model history.
            return jsonify(ok=True, invitation_url=link, messages=[
                {"role": "assistant", "content": "专属邀请已生成。请私发给该成员，对方通过链接添加机器人后发送「你好」。"},
            ])
        client_request_id = str(data.get("client_request_id") or "").strip()[:128] or None
        raw_conv_id = data.get("conversation_id")
        conv_id = int(raw_conv_id) if str(raw_conv_id or "").isdigit() else None

        uid = current_user.id
        if client_request_id:
            dup = m.AssistantMessage.query.filter_by(
                user_id=uid, channel_type="web", external_message_id=client_request_id, role="user"
            ).first()
            if dup:
                reply_msg = (
                    m.AssistantMessage.query.filter(
                        m.AssistantMessage.conversation_id == dup.conversation_id,
                        m.AssistantMessage.user_id == uid,
                        m.AssistantMessage.id > dup.id,
                        m.AssistantMessage.role == "assistant",
                    )
                    .order_by(m.AssistantMessage.id.asc())
                    .first()
                )
                return jsonify(
                    ok=True,
                    idempotent=True,
                    conversation_id=dup.conversation_id,
                    reply=reply_msg.content if reply_msg else "这条消息已处理。",
                    messages=[_serialize_message(dup), *([_serialize_message(reply_msg)] if reply_msg else [])],
                    pending_action=_latest_pending_action(uid, dup.conversation_id),
                )

        conv = _get_or_create_conversation(uid, conv_id)
        conv.active_channel = "web"
        conv.last_active_at = datetime.utcnow()
        user_msg = m.AssistantMessage(
            conversation_id=conv.id,
            user_id=uid,
            channel_type="web",
            external_message_id=client_request_id,
            role="user",
            content=text,
        )
        db.session.add(user_msg)
        db.session.commit()
        cid = conv.id
        user_msg_dict = _serialize_message(user_msg)

        started = time.monotonic()
        reply_text = ""
        tool_name_used = None
        tool_payload_used = None
        pending_action = None
        cards = {}
        llm_calls_count = 0
        had_error = False

        fast = _fast_path_intent(text)
        try:
            if fast is not None:
                if fast["kind"] == "help":
                    reply_text = (
                        "我是小奥同学（网页版），可直接帮你处理：\n"
                        "• 查天气：发送“查天气”\n"
                        "• 日程与备忘：发送“今天日程”“今天重点”“未完成备忘”\n"
                        "• 腾讯会议：发送“未来会议”，或直接描述时间/主题/参会人预约会议\n"
                        "• 绑定 QQ：在右侧「QQ 快捷入口绑定」生成一次性绑定码"
                    )
                elif fast["kind"] == "confirm":
                    pending = _latest_pending_action(uid, cid)
                    if not pending:
                        reply_text = "当前没有待确认的会议草稿。"
                    else:
                        actor = db.session.get(m.User, uid)
                        conv_obj = db.session.get(m.AssistantConversation, cid)
                        res = _core().confirm_web_meeting_action(actor, conv_obj, pending["action_id"], fast["confirmed"], api)
                        if isinstance(res.get("booking"), dict):
                            _core().update_shared_conversation_state(
                                uid, {"last_booking_id": res["booking"].get("id")}, channel_type="web", commit=True
                            )
                        tool_name_used = "confirm"
                        tool_payload_used = res
                        reply_text = res.get("message") or ("已撤回本次会议草稿。" if not fast["confirmed"] else "已提交会议操作。")
                elif fast["kind"] == "tool":
                    tool = fast["tool"]
                    tool_name_used = tool["action"]
                    res, pending_action = _execute_web_tool(uid, cid, tool, api, client_request_id=client_request_id)
                    tool_payload_used = res
                    if tool["action"] in {"weather_current", "agenda"}:
                        reply_text = res.get("message") or "已查询完成。"
                        cards[tool["action"]] = res
                    elif tool["action"] == "memo_list":
                        reply_text = _format_memos_reply(res)
                        cards["memos"] = res
                    elif tool["action"] == "query":
                        reply_text = _format_meetings_reply(res)
                        cards["meetings"] = res
            else:
                cfg = _llm_config()
                if not cfg["configured"]:
                    reply_text = (
                        "当前环境尚未配置智能对话大模型密钥，你仍可直接使用快捷指令"
                        "（如「查天气」「今天日程」「今天重点」「未完成备忘」「未来会议」），"
                        "或前往「腾讯会议预约」「个人秘书」页面直接操作。"
                    )
                else:
                    actor = db.session.get(m.User, uid)
                    since_24h = datetime.utcnow() - timedelta(hours=24)
                    history_rows = (
                        m.AssistantMessage.query.filter(
                            m.AssistantMessage.conversation_id == cid,
                            m.AssistantMessage.user_id == uid,
                            m.AssistantMessage.id < user_msg_dict["id"],
                            m.AssistantMessage.created_at >= since_24h,
                        )
                        .order_by(m.AssistantMessage.id.desc())
                        .limit(MAX_HISTORY_FOR_LLM)
                        .all()
                    )
                    history_rows.reverse()
                    shared_state = _core().get_shared_conversation_state(uid)
                    llm_messages = [{"role": "system", "content": _system_prompt(actor, shared_state=shared_state)}]
                    for h in history_rows:
                        if h.role in {"user", "assistant"} and h.content:
                            prefix = "[来自QQ] " if h.channel_type == "qqbot" else ""
                            llm_messages.append({"role": h.role, "content": prefix + h.content})
                    llm_messages.append({"role": "user", "content": text})

                    for _round in range(MAX_TOOL_ROUNDS):
                        # Never hold an active DB transaction while waiting on upstream LLM HTTP.
                        db.session.remove()
                        llm_calls_count += 1
                        completion = _call_llm_completion(cfg, llm_messages)
                        choice = (completion.get("choices") or [{}])[0]
                        msg = choice.get("message") or {}
                        tool_calls = msg.get("tool_calls") or []
                        if not tool_calls:
                            reply_text = str(msg.get("content") or "").strip() or "已完成处理。"
                            break
                        llm_messages.append(
                            {
                                "role": "assistant",
                                "content": msg.get("content") or "",
                                "tool_calls": tool_calls,
                            }
                        )
                        for call in tool_calls:
                            fn = call.get("function") or {}
                            if fn.get("name") != "assistant_action":
                                tool_res = {"ok": False, "error": "UNKNOWN_TOOL"}
                            else:
                                try:
                                    parsed_args = json.loads(fn.get("arguments") or "{}")
                                    tool_name_used = parsed_args.get("action")
                                    tool_res, maybe_pending = _execute_web_tool(
                                        uid, cid, parsed_args, api, client_request_id=client_request_id
                                    )
                                    tool_payload_used = tool_res
                                    if maybe_pending is not None:
                                        pending_action = maybe_pending
                                except _core().AssistantCoreError as exc:
                                    tool_res = {"ok": False, "error": exc.code, "message": exc.message}
                                except Exception:
                                    db.session.rollback()
                                    tool_res = {"ok": False, "error": "TOOL_FAILED", "message": "操作执行失败，请稍后重试。"}
                            llm_messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": call.get("id") or "call_0",
                                    "content": json.dumps(tool_res, ensure_ascii=False),
                                }
                            )
                    if not reply_text:
                        reply_text = "操作已完成，请查看结果。"
        except _core().AssistantCoreError as exc:
            db.session.rollback()
            had_error = True
            reply_text = exc.message
        except requests.RequestException:
            db.session.rollback()
            had_error = True
            reply_text = "大模型服务暂时繁忙，请稍后再试，或使用上方快捷指令。"
        except Exception:
            db.session.rollback()
            had_error = True
            current_app.logger.exception("web_assistant_chat_failed")
            reply_text = "小奥同学暂时无法完成这次请求，请稍后再试。"

        latency_ms = int((time.monotonic() - started) * 1000)
        assistant_msg = m.AssistantMessage(
            conversation_id=cid,
            user_id=uid,
            channel_type="web",
            role="assistant",
            content=reply_text,
            tool_name=tool_name_used,
            tool_payload_json=json.dumps(tool_payload_used, ensure_ascii=False) if tool_payload_used is not None else None,
            latency_ms=latency_ms,
        )
        db.session.add(assistant_msg)
        conv_row = db.session.get(m.AssistantConversation, cid)
        if conv_row:
            conv_row.last_active_at = datetime.utcnow()
            conv_row.updated_at = datetime.utcnow()
        _core().record_assistant_usage(
            uid,
            "web",
            llm_calls=llm_calls_count,
            error=had_error,
            latency_ms=latency_ms,
        )
        db.session.commit()

        if pending_action is None:
            pending_action = _latest_pending_action(uid, cid)

        return jsonify(
            ok=True,
            conversation_id=cid,
            reply=reply_text,
            messages=[user_msg_dict, _serialize_message(assistant_msg)],
            pending_action=pending_action,
            cards=cards,
        )

    @bp.post("/api/assistant/actions/<int:action_id>/confirm")
    @login_required
    @limiter.limit("20 per minute")
    def confirm_action(action_id: int):
        m = _models()
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict) or not isinstance(data.get("confirmed"), bool):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请明确传入 confirmed 布尔值。"), 400
        try:
            actor = m.db.session.get(m.User, current_user.id)
            res = _core().confirm_web_meeting_action(actor, None, action_id, data["confirmed"], api)
            if isinstance(res.get("booking"), dict):
                _core().update_shared_conversation_state(
                    actor.id, {"last_booking_id": res["booking"].get("id")}, channel_type="web"
                )
            row = m.db.session.get(m.AssistantActionRequest, action_id)
            if row:
                msg = m.AssistantMessage(
                    conversation_id=row.conversation_id,
                    user_id=actor.id,
                    channel_type="web",
                    role="assistant",
                    content=res.get("message") or ("已撤回本次会议草稿。" if not data["confirmed"] else "已提交会议操作。"),
                    tool_name="confirm",
                    tool_payload_json=json.dumps(res, ensure_ascii=False),
                )
                m.db.session.add(msg)
                m.db.session.commit()
            return jsonify(ok=True, **res)
        except _core().AssistantCoreError as exc:
            m.db.session.rollback()
            return jsonify(ok=False, error=exc.code, message=exc.message, **exc.details), exc.status

    @bp.post("/api/assistant/transcribe")
    @login_required
    @limiter.limit("10 per minute")
    def transcribe():
        cfg = _stt_config()
        if not cfg["configured"]:
            return jsonify(ok=False, error="STT_NOT_CONFIGURED", message="语音转写服务尚未配置，请使用文字输入。"), 503
        audio = request.files.get("audio")
        if audio is None:
            return jsonify(ok=False, error="AUDIO_REQUIRED", message="未收到音频文件。"), 400
        payload = audio.read(MAX_AUDIO_BYTES + 1)
        if not payload:
            return jsonify(ok=False, error="AUDIO_EMPTY", message="录音内容为空，请重试。"), 400
        if len(payload) > MAX_AUDIO_BYTES:
            return jsonify(ok=False, error="AUDIO_TOO_LARGE", message="单段语音不能超过 5 MB。"), 413
        headers = {}
        if cfg["api_key"]:
            headers["Authorization"] = f"Bearer {cfg['api_key']}"
        filename = (audio.filename or "voice.webm")[:64]
        mimetype = audio.mimetype or "audio/webm"
        uid = current_user.id
        started = time.monotonic()
        try:
            _models().db.session.remove()
            resp = requests.post(
                f"{cfg['base_url']}/audio/transcriptions",
                headers=headers,
                data={"model": cfg["model"]},
                files={"file": (filename, payload, mimetype)},
                timeout=(3, 25),
                **({"allow_redirects": False} if cfg.get("saved_locally") else {}),
            )
            resp.raise_for_status()
            if cfg.get("saved_locally") and resp.is_redirect:
                raise requests.HTTPError("Transcription endpoint redirected")
            parsed = resp.json() if resp.content else {}
            text = str(parsed.get("text") or "").strip()
            try:
                _core().record_assistant_usage(
                    uid,
                    "web",
                    stt_calls=1,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    commit=True,
                )
            except Exception:
                _models().db.session.rollback()
            return jsonify(ok=True, text=text)
        except requests.RequestException:
            try:
                _core().record_assistant_usage(
                    uid,
                    "web",
                    stt_calls=1,
                    error=True,
                    latency_ms=int((time.monotonic() - started) * 1000),
                    commit=True,
                )
            except Exception:
                _models().db.session.rollback()
            return jsonify(ok=False, error="STT_UNAVAILABLE", message="语音转写暂时不可用，请改用文字输入。"), 502

    @bp.get("/api/assistant/qq-binding")
    @login_required
    def qq_binding_status_api():
        resp = jsonify(ok=True, **_core().get_user_binding_status(current_user))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/api/assistant/qq-binding/code")
    @login_required
    @limiter.limit("6 per minute")
    def qq_binding_code_api():
        m = _models()
        core = _core()
        data = request.get_json(silent=True) or {}
        bot_id = str(data.get("bot_id") or "default").strip()[:80] or "default"
        try:
            actor = m.db.session.get(m.User, current_user.id)
            issued = core.issue_qq_binding_code(actor, bot_id=bot_id)
            return jsonify(ok=True, **issued)
        except core.AssistantCoreError as exc:
            m.db.session.rollback()
            return jsonify(ok=False, error=exc.code, message=exc.message), exc.status

    @bp.post("/api/assistant/qq-binding/unbind")
    @login_required
    @limiter.limit("6 per minute")
    def qq_binding_unbind_api():
        m = _models()
        core = _core()
        try:
            actor = m.db.session.get(m.User, current_user.id)
            res = core.unbind_qq_channel(actor)
            return jsonify(ok=True, **res)
        except core.AssistantCoreError as exc:
            m.db.session.rollback()
            return jsonify(ok=False, error=exc.code, message=exc.message), exc.status

    @bp.get("/api/assistant/push/config")
    @login_required
    def push_config_api():
        router = _notification_router()
        if router is None or not current_app.config.get("WEB_PUSH_ENABLED", True):
            resp = jsonify(ok=True, enabled=False, public_key="", configured=False)
        else:
            cfg = router.vapid_public_config() or {}
            enabled = bool(cfg.get("enabled")) and bool(current_app.config.get("WEB_PUSH_ENABLED", True))
            resp = jsonify(
                ok=True,
                enabled=enabled,
                public_key=str(cfg.get("public_key") or ""),
                configured=bool(cfg.get("configured", bool(cfg.get("public_key")))),
            )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/api/assistant/push/subscribe")
    @login_required
    @limiter.limit("12 per minute")
    def push_subscribe_api():
        router = _notification_router()
        if router is None or not current_app.config.get("WEB_PUSH_ENABLED", True):
            return jsonify(ok=False, error="WEB_PUSH_DISABLED", message="浏览器推送通知暂未启用。"), 503
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="订阅参数必须是 JSON 对象。"), 400
        m = _models()
        try:
            actor = m.db.session.get(m.User, current_user.id)
            sub_payload = dict(data)
            if not sub_payload.get("user_agent") and request.headers.get("User-Agent"):
                sub_payload["user_agent"] = request.headers.get("User-Agent")
            res = router.save_push_subscription(actor, sub_payload)
            payload = res if isinstance(res, dict) else {"subscribed": True}
            return jsonify(ok=True, **payload)
        except PermissionError as exc:
            m.db.session.rollback()
            return jsonify(ok=False, error="FORBIDDEN", message=str(exc) or "无权操作该推送订阅。"), 403
        except Exception as exc:
            m.db.session.rollback()
            code = getattr(exc, "code", None)
            status = getattr(exc, "status", None)
            msg = getattr(exc, "message", None)
            if code and status:
                return jsonify(ok=False, error=code, message=msg or str(exc)), int(status)
            if isinstance(exc, ValueError):
                return jsonify(ok=False, error="INVALID_SUBSCRIPTION", message=str(exc) or "推送订阅参数无效。"), 400
            current_app.logger.exception("web_push_subscribe_failed")
            return jsonify(ok=False, error="PUSH_SUBSCRIBE_FAILED", message="保存推送订阅失败，请稍后重试。"), 500

    @bp.post("/api/assistant/push/unsubscribe")
    @login_required
    @limiter.limit("12 per minute")
    def push_unsubscribe_api():
        router = _notification_router()
        if router is None:
            return jsonify(ok=False, error="WEB_PUSH_DISABLED", message="浏览器推送通知暂未启用。"), 503
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(ok=False, error="INVALID_REQUEST", message="请求必须是 JSON 对象。"), 400
        m = _models()
        try:
            actor = m.db.session.get(m.User, current_user.id)
            res = router.remove_push_subscription(actor, data.get("endpoint"))
            payload = res if isinstance(res, dict) else {"removed": bool(res)}
            return jsonify(ok=True, **payload)
        except PermissionError as exc:
            m.db.session.rollback()
            return jsonify(ok=False, error="FORBIDDEN", message=str(exc) or "无权取消该推送订阅。"), 403
        except Exception as exc:
            m.db.session.rollback()
            code = getattr(exc, "code", None)
            status = getattr(exc, "status", None)
            msg = getattr(exc, "message", None)
            if code and status:
                return jsonify(ok=False, error=code, message=msg or str(exc)), int(status)
            if isinstance(exc, ValueError):
                return jsonify(ok=False, error="INVALID_ENDPOINT", message=str(exc) or "缺少有效的订阅 endpoint。"), 400
            current_app.logger.exception("web_push_unsubscribe_failed")
            return jsonify(ok=False, error="PUSH_UNSUBSCRIBE_FAILED", message="取消推送订阅失败。"), 500

    @bp.get("/api/assistant/notifications")
    @login_required
    def list_notifications_api():
        router = _notification_router()
        raw_limit = request.args.get("limit", "30")
        try:
            limit = max(1, min(int(raw_limit), 100))
        except (TypeError, ValueError):
            limit = 30
        if router is None:
            resp = jsonify(ok=True, notifications=[], unread_count=0)
        else:
            res = router.list_in_app_notifications(current_user.id, limit=limit) or {}
            resp = jsonify(
                ok=True,
                notifications=res.get("notifications", []),
                unread_count=int(res.get("unread_count", 0)),
            )
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @bp.post("/api/assistant/notifications/<int:nid>/read")
    @login_required
    @limiter.limit("30 per minute")
    def mark_notification_read_api(nid: int):
        router = _notification_router()
        if router is None:
            return jsonify(ok=False, error="NOT_AVAILABLE", message="站内通知模块暂不可用。"), 503
        res = router.mark_in_app_read(current_user.id, nid)
        if res is False:
            return jsonify(ok=False, error="NOT_FOUND", message="通知不存在或无权访问。"), 404
        if isinstance(res, dict):
            if res.get("found") is False:
                return jsonify(ok=False, error="NOT_FOUND", message="通知不存在或无权访问。"), 404
            return jsonify(ok=True, **res)
        return jsonify(ok=True, updated=True, id=nid)

    @bp.post("/api/assistant/notifications/read-all")
    @login_required
    @limiter.limit("12 per minute")
    def mark_all_notifications_read_api():
        router = _notification_router()
        if router is None:
            return jsonify(ok=False, error="NOT_AVAILABLE", message="站内通知模块暂不可用。"), 503
        res = router.mark_all_in_app_read(current_user.id)
        if isinstance(res, dict):
            return jsonify(ok=True, **res)
        return jsonify(ok=True, updated_count=int(res or 0))

    app.register_blueprint(bp)
    return bp
