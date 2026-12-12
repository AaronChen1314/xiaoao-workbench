"""Fine-grained permission catalog, presets, normalization, and dual-write helpers."""
from __future__ import annotations

import json
from datetime import datetime
from typing import Iterable

from flask import has_request_context, request, session

PERMISSION_GROUPS: tuple[dict, ...] = (
    {
        "id": "mail",
        "title": "邮件获取",
        "description": "控制查看团队邮箱状态与提取验证码的权限。",
        "high_privilege": False,
        "system_admin_only": False,
        "items": (
            {
                "key": "mail.mailbox.view",
                "label": "查看可用邮箱与状态",
                "dimension": "查看",
                "description": "进入「邮件获取」页，查看已分配邮箱列表与配额状态，不可提取验证码。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "mail.code.use",
                "label": "提取邮箱验证码",
                "dimension": "使用",
                "description": "对已授权的团队邮箱执行验证码提取（需同时选中邮箱）。",
                "requires": ("mail.mailbox.view",),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "meeting",
        "title": "腾讯会议预约",
        "description": "控制会议日历查看、个人预约与周期会议权限。",
        "high_privilege": False,
        "system_admin_only": False,
        "items": (
            {
                "key": "meeting.calendar.view",
                "label": "查看会议日历与记录",
                "dimension": "查看",
                "description": "浏览空闲/占用时段与个人历史会议，不可新建或修改会议。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "meeting.book.use",
                "label": "预约与管理个人会议",
                "dimension": "使用",
                "description": "发起单场或立即会议预约，并修改或取消本人创建的会议。",
                "requires": ("meeting.calendar.view",),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "meeting.series.use",
                "label": "创建周期会议",
                "dimension": "使用",
                "description": "使用「周期会议」批量预约并调整周期排期。",
                "requires": ("meeting.book.use", "meeting.calendar.view"),
                "default_granted": False,
                "system_admin_only": False,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "ai_hub",
        "title": "AI 情报",
        "description": "精选 AI 动态、热点综述、模型榜单与额度重置监控。",
        "high_privilege": False,
        "system_admin_only": True,
        "items": (
            {
                "key": "ai_hub.view",
                "label": "浏览 AI 情报与额度监控",
                "dimension": "查看",
                "description": "在登录态下访问 AI 情报栏目与资讯/榜单接口。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": True,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "formula",
        "title": "AI 公式识别",
        "description": "控制站内免费识别额度与云端历史同步功能。",
        "high_privilege": False,
        "system_admin_only": False,
        "items": (
            {
                "key": "formula.recognize.use",
                "label": "使用站内免费公式识别",
                "dimension": "使用",
                "description": "使用站内免费额度识别公式图片（可设定每日上限，关闭后仅可用自带 Key）。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "formula.history.use",
                "label": "保存与查看云端识别历史",
                "dimension": "使用",
                "description": "同步、查看与管理云端公式识别历史记录。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "secretary",
        "title": "个人秘书与 QQ 助手",
        "description": "控制网页个人秘书与 QQ「小奥同学」机器人联动资格。",
        "high_privilege": False,
        "system_admin_only": False,
        "items": (
            {
                "key": "secretary.use",
                "label": "使用网页个人秘书",
                "dimension": "使用",
                "description": "使用备忘、待办、重复任务、统一日程与天气提醒。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "assistant.web.use",
                "label": "使用网页小奥同学助手",
                "dimension": "使用",
                "description": "在网页端与「小奥同学」对话，语音/文字安排会议、管理备忘与查询天气（无需绑定 QQ）。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
            {
                "key": "qq.assistant.use",
                "label": "允许绑定 QQ 小奥同学",
                "dimension": "使用",
                "description": "具备绑定与通过 QQ「小奥同学」同步会议/备忘的资格。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": False,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "research",
        "title": "科研辅助工具",
        "description": "论文投稿检查、内置光谱与鉴权科研导出（纯前端工具默认公开）。",
        "high_privilege": False,
        "system_admin_only": True,
        "items": (
            {
                "key": "research.auth_tools.use",
                "label": "使用需登录科研功能",
                "dimension": "使用",
                "description": "使用论文投稿检查、内置 NREL 光谱数据与鉴权导出能力。",
                "requires": (),
                "default_granted": True,
                "system_admin_only": True,
                "high_privilege": False,
            },
        ),
    },
    {
        "id": "team",
        "title": "团队协作与资源",
        "description": "高权限管理能力，仅限本团队内部协管使用，默认不勾选。",
        "high_privilege": True,
        "system_admin_only": False,
        "items": (
            {
                "key": "team.overview.view",
                "label": "查看团队成员与使用统计",
                "dimension": "查看",
                "description": "只读查看本团队成员名单、邮箱使用统计与会议总览。",
                "requires": (),
                "default_granted": False,
                "system_admin_only": False,
                "high_privilege": True,
            },
            {
                "key": "team.invites.manage",
                "label": "管理成员入队与邀请码",
                "dimension": "管理",
                "description": "创建/修改/停用本团队邀请码，并审核通过或驳回入队申请。",
                "requires": (),
                "default_granted": False,
                "system_admin_only": False,
                "high_privilege": True,
            },
            {
                "key": "team.resources.manage",
                "label": "配置团队邮箱与会议资源",
                "dimension": "管理",
                "description": "平台共享资源统一由系统管理员配置和管理。",
                "requires": (),
                "default_granted": False,
                "system_admin_only": True,
                "high_privilege": True,
            },
        ),
    },
)

PERMISSION_ITEMS: dict[str, dict] = {
    item["key"]: item
    for group in PERMISSION_GROUPS
    for item in group["items"]
}

ALL_PERMISSION_KEYS: tuple[str, ...] = tuple(PERMISSION_ITEMS.keys())
SYSTEM_ADMIN_ONLY_KEYS: frozenset[str] = frozenset(
    key for key, item in PERMISSION_ITEMS.items() if item.get("system_admin_only")
)
TEAM_ADMIN_DELEGATION_KEYS: frozenset[str] = frozenset(
    key for key, item in PERMISSION_ITEMS.items() if item.get("high_privilege")
)

PERMISSION_PRESETS: dict[str, dict] = {
    "full": {
        "key": "full",
        "label": "全权成员",
        "description": "业务功能全开（含周期会议与 QQ 联动），不含团队管理权。",
        "permissions": [
            "mail.mailbox.view",
            "mail.code.use",
            "meeting.calendar.view",
            "meeting.book.use",
            "meeting.series.use",
            "ai_hub.view",
            "formula.recognize.use",
            "formula.history.use",
            "secretary.use",
            "assistant.web.use",
            "qq.assistant.use",
            "research.auth_tools.use",
        ],
        "formula_daily_limit": 30,
        "select_all_emails": True,
    },
    "basic": {
        "key": "basic",
        "label": "基础成员",
        "description": "日常邮件提取、单场会议预约、公式识别与个人秘书。",
        "permissions": [
            "mail.mailbox.view",
            "mail.code.use",
            "meeting.calendar.view",
            "meeting.book.use",
            "ai_hub.view",
            "formula.recognize.use",
            "formula.history.use",
            "secretary.use",
            "assistant.web.use",
            "research.auth_tools.use",
        ],
        "formula_daily_limit": 30,
        "select_all_emails": False,
    },
    "readonly": {
        "key": "readonly",
        "label": "仅查看",
        "description": "仅查看邮箱与会议日历，关闭验证码提取、会议预约及免费公式额度。",
        "permissions": [
            "mail.mailbox.view",
            "meeting.calendar.view",
            "ai_hub.view",
            "research.auth_tools.use",
        ],
        "formula_daily_limit": 0,
        "select_all_emails": False,
    },
}


def serialize_catalog_for_client() -> dict:
    """Return JSON-serializable permission groups and presets for templates/JS."""
    return {
        "groups": [
            {
                "id": g["id"],
                "title": g["title"],
                "description": g["description"],
                "high_privilege": g["high_privilege"],
                "system_admin_only": g["system_admin_only"],
                "items": [
                    {
                        "key": it["key"],
                        "label": it["label"],
                        "dimension": it["dimension"],
                        "description": it["description"],
                        "requires": list(it["requires"]),
                        "default_granted": it["default_granted"],
                        "system_admin_only": it["system_admin_only"],
                        "high_privilege": it["high_privilege"],
                    }
                    for it in g["items"]
                ],
            }
            for g in PERMISSION_GROUPS
        ],
        "presets": PERMISSION_PRESETS,
    }


def _expand_dependencies(keys: set[str]) -> set[str]:
    expanded = set(keys)
    changed = True
    while changed:
        changed = False
        for key in list(expanded):
            item = PERMISSION_ITEMS.get(key)
            if not item:
                continue
            for req in item.get("requires", ()):
                if req not in expanded:
                    expanded.add(req)
                    changed = True
    return expanded


def normalize_permission_payload(
    raw_permissions: Iterable[str] | None,
    *,
    email_ids: Iterable[int | str] | None = None,
    formula_daily_limit: int | str | None = 30,
    preset_key: str | None = None,
    actor_is_system_admin: bool = False,
    existing_permissions: dict[str, bool] | None = None,
    allowed_email_ids: set[int] | None = None,
) -> dict:
    """Validate and normalize a fine-grained permission payload."""
    if raw_permissions is None:
        raw_set: set[str] = set()
    else:
        raw_set = {str(k).strip() for k in raw_permissions if str(k).strip()}
    unknown = raw_set - set(ALL_PERMISSION_KEYS)
    if unknown:
        raise ValueError(f"包含未知权限标识：{', '.join(sorted(unknown))}")

    granted = _expand_dependencies(raw_set)

    # Enforce system-admin-only lock for ai_hub.view, research.auth_tools.use, and team.resources.manage.
    if not actor_is_system_admin:
        for locked_key in SYSTEM_ADMIN_ONLY_KEYS:
            if locked_key == "team.resources.manage":
                granted.discard(locked_key)
                continue
            should_keep = True if existing_permissions is None else bool(existing_permissions.get(locked_key, True))
            if should_keep:
                granted.add(locked_key)
            else:
                granted.discard(locked_key)

    parsed_emails: list[int] = []
    if email_ids is not None:
        seen: set[int] = set()
        for raw_id in email_ids:
            text_id = str(raw_id).strip()
            if not text_id:
                continue
            if not text_id.isdigit():
                raise ValueError("邮箱编号无效。")
            eid = int(text_id)
            if allowed_email_ids is not None and eid not in allowed_email_ids:
                raise ValueError("所选邮箱超出当前团队可管理范围。")
            if eid not in seen:
                seen.add(eid)
                parsed_emails.append(eid)
    if "mail.mailbox.view" not in granted and "mail.code.use" not in granted:
        parsed_emails = []
    else:
        parsed_emails.sort()

    max_formula = 200 if actor_is_system_admin else 30
    if "formula.recognize.use" not in granted:
        normalized_limit = 0
    else:
        if formula_daily_limit in (None, ""):
            normalized_limit = 30
        else:
            try:
                normalized_limit = int(formula_daily_limit)
            except (TypeError, ValueError):
                raise ValueError("公式每日免费额度必须是整数。")
            if not 0 <= normalized_limit <= max_formula:
                raise ValueError(f"公式每日免费额度需在 0 至 {max_formula} 张之间。")

    normalized_preset = (preset_key or "custom").strip()
    if normalized_preset not in {"full", "basic", "readonly", "custom"}:
        normalized_preset = "custom"

    ordered_permissions = [key for key in ALL_PERMISSION_KEYS if key in granted]
    return {
        "permissions": ordered_permissions,
        "email_ids": parsed_emails,
        "formula_daily_limit": normalized_limit,
        "preset_key": normalized_preset,
    }


def _legacy_fallback_map(user) -> dict[str, bool]:
    """Compute effective permissions for legacy members without UserPermission rows."""
    result: dict[str, bool] = {}
    meeting_enabled = bool(getattr(user, "meeting_access", None) and user.meeting_access.enabled)
    for key, item in PERMISSION_ITEMS.items():
        if key in TEAM_ADMIN_DELEGATION_KEYS:
            result[key] = False
        elif key in {"meeting.calendar.view", "meeting.book.use", "meeting.series.use"}:
            result[key] = meeting_enabled
        elif key == "formula.recognize.use":
            limit = getattr(user, "formula_daily_limit", None)
            result[key] = limit is None or int(limit) > 0
        else:
            result[key] = True
    return result


def clear_request_permission_cache(user_id: int | None = None) -> None:
    """Clear per-request permission and meeting-scope caches stored on flask.request."""
    if not has_request_context():
        return
    perm_cache = getattr(request, "_perm_map_cache", None)
    if isinstance(perm_cache, dict):
        if user_id is None:
            perm_cache.clear()
        else:
            for key in [k for k in perm_cache if k[0] == user_id]:
                perm_cache.pop(key, None)
    for attr in ("_meeting_perm_cache", "_meeting_cred_cache", "_meeting_team_cache"):
        extra = getattr(request, attr, None)
        if isinstance(extra, dict):
            if user_id is None:
                extra.clear()
            else:
                for key in [k for k in extra if (k[0] if isinstance(k, tuple) else k) == user_id]:
                    extra.pop(key, None)


def _perm_cache_key(user, primary_only: bool, include_inactive: bool) -> tuple:
    selected_team = (
        session.get("meeting_team_id")
        if (not primary_only and has_request_context() and session.get("meeting_team_user_id") == user.id)
        else None
    )
    effective_primary = bool(primary_only or selected_team is None)
    return (
        user.id,
        effective_primary,
        bool(include_inactive),
        bool(getattr(user, "is_active", True)),
        bool(getattr(user, "is_admin", False)),
        bool(getattr(user, "is_system_admin", False)),
        getattr(user, "team_id", None),
        getattr(user, "parent_admin_id", None),
        getattr(user, "formula_daily_limit", None),
        selected_team,
    )


def user_permission_map(
    user,
    *,
    primary_only=False,
    include_inactive=False,
    prefetched_rows: list | None = None,
) -> dict[str, bool]:
    """Resolve the permission map, including saved grants for inactive accounts when requested."""
    if not user or (include_inactive and getattr(user, "id", None) is None):
        return {key: False for key in ALL_PERMISSION_KEYS}
    if not include_inactive and (not getattr(user, "is_authenticated", False)
                                 or not getattr(user, "is_active", True)):
        return {key: False for key in ALL_PERMISSION_KEYS}
    if getattr(user, "is_admin", False) or getattr(user, "is_system_admin", False):
        return {key: True for key in ALL_PERMISSION_KEYS}

    cache_key = None
    cache = None
    if has_request_context():
        cache = getattr(request, "_perm_map_cache", None)
        if cache is None:
            cache = {}
            request._perm_map_cache = cache
        cache_key = _perm_cache_key(user, primary_only, include_inactive)
        if prefetched_rows is None and cache_key in cache:
            return dict(cache[cache_key])

    if not primary_only:
        from meeting_scope import selected_membership
        membership = selected_membership(user)
        if membership:
            keys = set(parse_invite_permissions_json(membership.permissions_json)["permissions"])
            result = {key: key in keys for key in ALL_PERMISSION_KEYS}
            if cache is not None and cache_key is not None:
                cache[cache_key] = dict(result)
            return result

    if prefetched_rows is None:
        from models import UserPermission
        rows = UserPermission.query.filter_by(user_id=user.id).all()
    else:
        rows = prefetched_rows
    explicit = {row.permission_key: bool(row.granted) for row in rows}

    if getattr(user, "is_independent_user", False):
        result: dict[str, bool] = {}
        for key in ALL_PERMISSION_KEYS:
            if key in TEAM_ADMIN_DELEGATION_KEYS:
                result[key] = False
            elif key in explicit:
                result[key] = explicit[key]
            elif key == "formula.recognize.use":
                limit = getattr(user, "formula_daily_limit", None)
                result[key] = limit is None or int(limit) > 0
            else:
                result[key] = True
        if cache is not None and cache_key is not None:
            cache[cache_key] = dict(result)
        return result

    if not explicit:
        result = _legacy_fallback_map(user)
        if cache is not None and cache_key is not None:
            cache[cache_key] = dict(result)
        return result

    base = _legacy_fallback_map(user)
    base.update({k: v for k, v in explicit.items() if k in PERMISSION_ITEMS})
    # An explicit booking revocation must also block a previously inherited
    # series grant, which depends on booking.
    if explicit.get("meeting.book.use") is False:
        base["meeting.series.use"] = False
    # Keep parent consistency on read.
    if base.get("mail.code.use"):
        base["mail.mailbox.view"] = True
    if base.get("meeting.series.use"):
        base["meeting.book.use"] = True
        base["meeting.calendar.view"] = True
    elif base.get("meeting.book.use"):
        base["meeting.calendar.view"] = True
    base["team.resources.manage"] = False
    if cache is not None and cache_key is not None:
        cache[cache_key] = dict(base)
    return base


def batch_user_permission_maps(
    users: Iterable,
    *,
    primary_only=False,
    include_inactive=False,
) -> dict[int, dict[str, bool]]:
    """Batch-resolve permission maps for multiple users in at most one UserPermission query."""
    user_list = [u for u in users if u is not None and getattr(u, "id", None) is not None]
    results: dict[int, dict[str, bool]] = {}
    if not user_list:
        return results

    need_query: list = []
    cache = getattr(request, "_perm_map_cache", None) if has_request_context() else None
    for user in user_list:
        if not include_inactive and (not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", True)):
            results[user.id] = {key: False for key in ALL_PERMISSION_KEYS}
        elif getattr(user, "is_admin", False) or getattr(user, "is_system_admin", False):
            results[user.id] = {key: True for key in ALL_PERMISSION_KEYS}
        elif cache is not None and _perm_cache_key(user, primary_only, include_inactive) in cache:
            results[user.id] = dict(cache[_perm_cache_key(user, primary_only, include_inactive)])
        else:
            need_query.append(user)

    if need_query:
        from models import UserPermission
        rows_by_uid: dict[int, list] = {}
        target_ids = [u.id for u in need_query]
        for row in UserPermission.query.filter(UserPermission.user_id.in_(target_ids)).all():
            rows_by_uid.setdefault(row.user_id, []).append(row)
        for user in need_query:
            results[user.id] = user_permission_map(
                user,
                primary_only=primary_only,
                include_inactive=include_inactive,
                prefetched_rows=rows_by_uid.get(user.id, []),
            )
    return results


def user_has_permission(user, key: str) -> bool:
    """Check whether a user holds a specific fine-grained permission."""
    if key not in PERMISSION_ITEMS:
        return False
    return bool(user_permission_map(user).get(key, False))


def update_booking_permission(target, enabled, actor_id, *, source="manual"):
    """Keep the functional booking grant and the legacy mapping consistent."""
    from models import MeetingAccess, UserPermission, db
    access = MeetingAccess.query.filter_by(user_id=target.id).first()
    if not access:
        access = MeetingAccess(user_id=target.id)
        db.session.add(access)
    now = datetime.utcnow()
    access.enabled = enabled
    access.granted_by_id = actor_id
    access.updated_at = now
    changes = {"meeting.book.use": enabled}
    if not enabled:
        changes["meeting.series.use"] = False
    for key, granted in changes.items():
        row = UserPermission.query.filter_by(user_id=target.id, permission_key=key).first()
        if not row:
            row = UserPermission(user_id=target.id, permission_key=key)
            db.session.add(row)
        row.granted = granted
        row.granted_by_id = actor_id
        row.source = source
        row.updated_at = now
    clear_request_permission_cache(target.id)


def apply_member_permissions(
    target_user,
    payload: dict,
    *,
    actor_id: int | None = None,
    source: str = "manual",
    sync_emails: bool = True,
    accessible_email_map: dict[int, object] | None = None,
) -> None:
    """Persist all 14 UserPermission rows and dual-write MeetingAccess, emails, and formula quota."""
    from models import MeetingAccess, UserPermission, db

    granted_set = set(payload.get("permissions") or [])
    now = datetime.utcnow()
    existing_rows = {
        row.permission_key: row
        for row in UserPermission.query.filter_by(user_id=target_user.id).all()
    }
    for key in ALL_PERMISSION_KEYS:
        granted = key in granted_set
        row = existing_rows.get(key)
        if row is None:
            row = UserPermission(
                user_id=target_user.id,
                permission_key=key,
                granted=granted,
                source=source,
                granted_by_id=actor_id,
                created_at=now,
                updated_at=now,
            )
            db.session.add(row)
        else:
            row.granted = granted
            row.source = source
            row.granted_by_id = actor_id
            row.updated_at = now

    # Dual-write MeetingAccess for full compatibility with QQ assistant and legacy views.
    booking_enabled = "meeting.book.use" in granted_set
    access = MeetingAccess.query.filter_by(user_id=target_user.id).first()
    if access is None:
        access = MeetingAccess(user_id=target_user.id, enabled=booking_enabled, granted_by_id=actor_id)
        db.session.add(access)
    else:
        access.enabled = booking_enabled
        access.granted_by_id = actor_id
        access.updated_at = now

    # Sync formula_daily_limit.
    if "formula.recognize.use" not in granted_set:
        target_user.formula_daily_limit = 0
    else:
        limit_val = payload.get("formula_daily_limit")
        if limit_val is None or limit_val == 30:
            target_user.formula_daily_limit = None
        else:
            target_user.formula_daily_limit = int(limit_val)

    # Sync allowed_emails (preserving any out-of-scope mailboxes already held by the member).
    if sync_emails and accessible_email_map is not None:
        preserved = [
            email
            for email in list(target_user.allowed_emails)
            if email.id not in accessible_email_map
        ]
        if "mail.mailbox.view" in granted_set or "mail.code.use" in granted_set:
            selected = [
                accessible_email_map[eid]
                for eid in (payload.get("email_ids") or [])
                if eid in accessible_email_map
            ]
        else:
            selected = []
        target_user.allowed_emails = preserved + selected
    clear_request_permission_cache(target_user.id)


def parse_invite_permissions_json(raw_json: str | None) -> dict:
    """Safely parse TeamInviteCode/TeamJoinRequest permissions_json into canonical structure."""
    if not raw_json:
        return normalize_permission_payload(PERMISSION_PRESETS["basic"]["permissions"], formula_daily_limit=30, preset_key="basic", actor_is_system_admin=True)
    try:
        data = json.loads(raw_json)
    except (TypeError, ValueError):
        data = {}
    if not isinstance(data, dict) or not data.get("permissions"):
        return normalize_permission_payload(PERMISSION_PRESETS["basic"]["permissions"], formula_daily_limit=30, preset_key="basic", actor_is_system_admin=True)
    return {
        "permissions": [k for k in ALL_PERMISSION_KEYS if k in set(data.get("permissions") or [])],
        "email_ids": [int(eid) for eid in (data.get("email_ids") or []) if str(eid).isdigit()],
        "formula_daily_limit": data.get("formula_daily_limit", 30),
        "preset_key": data.get("preset_key") or "custom",
    }


def summarize_permissions(payload: dict, email_map: dict[int, object] | None = None) -> dict:
    """Build concise Chinese badge tags and detailed item list for UI display."""
    keys = set(payload.get("permissions") or [])
    email_ids = [int(eid) for eid in (payload.get("email_ids") or []) if str(eid).isdigit()]
    formula_limit = payload.get("formula_daily_limit")
    if formula_limit is None:
        formula_limit = 30

    tags: list[str] = []
    if "mail.code.use" in keys:
        tags.append(f"邮件提取({len(email_ids)}邮箱)" if email_ids else "邮件提取(未选邮箱)")
    elif "mail.mailbox.view" in keys:
        tags.append(f"仅看邮箱({len(email_ids)})" if email_ids else "仅看邮箱")

    if "meeting.series.use" in keys:
        tags.append("会议(含周期)")
    elif "meeting.book.use" in keys:
        tags.append("会议预约")
    elif "meeting.calendar.view" in keys:
        tags.append("仅看会议日历")

    if "ai_hub.view" in keys:
        tags.append("AI 情报")

    if "formula.recognize.use" in keys:
        tags.append(f"公式识别({formula_limit}张/天)")
    elif "formula.history.use" in keys:
        tags.append("公式历史只读")

    if "secretary.use" in keys and "qq.assistant.use" in keys:
        tags.append("秘书+QQ联动")
    elif "secretary.use" in keys:
        tags.append("网页秘书")
    elif "qq.assistant.use" in keys:
        tags.append("QQ联动")

    if "research.auth_tools.use" in keys:
        tags.append("科研鉴权工具")

    team_labels = []
    if "team.overview.view" in keys:
        team_labels.append("查看统计")
    if "team.invites.manage" in keys:
        team_labels.append("管理邀请码")
    if "team.resources.manage" in keys:
        team_labels.append("配置团队资源")
    if team_labels:
        tags.append("团队管理(" + "/".join(team_labels) + ")")

    mail_names: list[str] = []
    if email_map:
        for eid in email_ids:
            m = email_map.get(eid)
            if m is not None:
                mail_names.append(getattr(m, "display_name", None) or getattr(m, "email_address", f"#{eid}"))

    details = [
        {
            "key": k,
            "label": PERMISSION_ITEMS[k]["label"],
            "dimension": PERMISSION_ITEMS[k]["dimension"],
            "high_privilege": PERMISSION_ITEMS[k]["high_privilege"],
        }
        for k in ALL_PERMISSION_KEYS
        if k in keys
    ]
    return {
        "tags": tags,
        "summary_text": " · ".join(tags) if tags else "暂无业务权限",
        "details": details,
        "mail_names": mail_names,
        "count": len(details),
    }
