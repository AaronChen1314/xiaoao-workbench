"""Server-side aggregation, caching, SWR, ETag validation, and white-label sanitization for AI Hub."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import hashlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any
from urllib.parse import urlencode, urlparse
from uuid import uuid4

import requests

logger = logging.getLogger(__name__)

_UPSTREAM_HOST = "aihot.news"
_UPSTREAM_BASE = f"https://{_UPSTREAM_HOST}"
_FORBIDDEN_HOST_TOKENS = ("aihot", "virxact")

_SHANGHAI_TZ = timezone(timedelta(hours=8))

_ALLOWED_TABS = ("selected", "all", "hot", "leaderboard", "resets")
_ALLOWED_RESET_PRODUCTS = {
    "antigravity": "Antigravity",
    "codex": "Codex",
}
_ALLOWED_WINDOWS = ("24h", "7d")
_ALLOWED_CATEGORIES = {
    "ai-models": "模型发布",
    "ai-products": "产品更新",
    "industry": "行业动态",
    "paper": "论文研究",
    "tip": "教程实践",
    "opinion": "专家观点",
}
_LEADERBOARD_BOARDS = {
    "overall": ("综合榜", "/leaderboard.md"),
    "coding": ("编程榜", "/leaderboard/category/coding.md"),
    "reasoning": ("科研榜", "/leaderboard/category/reasoning.md"),
    "professional": ("专业办公", "/leaderboard/category/professional.md"),
    "knowledge": ("知识问答", "/leaderboard/category/knowledge.md"),
    "prices": ("API 价格对比", "/leaderboard/prices.md"),
}

_CURSOR_RE = re.compile(r"^[A-Za-z0-9._-]{4,256}$")
_STORY_ID_RE = re.compile(r"^[a-f0-9-]{8,64}$")
_MODEL_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,95}$")
_MD_LINK_RE = re.compile(r"^\[([^\]]+)\]\((https?://[^)\s]+)\)$")
_INLINE_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_API_PRICE_PAIR_RE = re.compile(
    r"¥\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*¥\s*([0-9]+(?:\.[0-9]+)?)"
    r"(?:（\$\s*([0-9]+(?:\.[0-9]+)?)\s*/\s*\$\s*([0-9]+(?:\.[0-9]+)?)）)?"
)

_TTL_ITEMS = 240.0
_TTL_HOT = 240.0
_TTL_STORY = 900.0
_TTL_RESETS_RECENT = 600.0
_TTL_RESETS_ALL = 1800.0
_TTL_LEADERBOARD = 7200.0
_TTL_MODEL_DETAIL = 21600.0

_SWR_MAX_MULTIPLIER = 6.0
_HOURLY_BUDGET = 120
_BLOCK_566_SECONDS = 3900.0
_ERROR_COOLDOWN_SECONDS = 60.0
_MAX_DISK_CACHE_FILES = 200


class AiHubValidationError(ValueError):
    """Raised when client query or path parameters are invalid."""


def _default_cache_dir() -> Path:
    configured = os.environ.get("AI_HUB_CACHE_DIR", "").strip()
    if configured:
        return Path(configured)
    cloud_root = Path("/var/lib/meeting-site")
    if cloud_root.is_dir() and os.access(cloud_root, os.W_OK):
        return cloud_root / "ai-hub-cache"
    return Path(__file__).resolve().parent / "instance" / "ai-hub-cache"


def _has_brotli_decoder() -> bool:
    return bool(importlib.util.find_spec("brotli") or importlib.util.find_spec("brotlicffi"))


def _accept_encoding_header() -> str:
    return "gzip, br" if _has_brotli_decoder() else "gzip"


def _sanitize_url(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > 2048:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    host = (parsed.hostname or "").lower()
    if not host or any(token in host for token in _FORBIDDEN_HOST_TOKENS):
        return None
    return candidate


def _sanitize_text(raw: Any) -> str:
    if not isinstance(raw, str):
        return ""
    text = raw
    text = re.sub(r"https?://[^\s)\]>\"']*(?:aihot|virxact)[^\s)\]>\"']*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*评分", "综合评分", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*模型榜", "模型榜", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*精选", "精选", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*热点", "热点", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*推算", "系统推算", text, flags=re.IGNORECASE)
    text = re.sub(r"AIHOT\s*编辑部", "编辑部", text, flags=re.IGNORECASE)
    text = re.sub(r"(?:aihot\.news|aihot\.virxact\.com|virxact\.com|aihot|virxact)", "", text, flags=re.IGNORECASE)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text.strip()


def _sanitize_deep(value: Any) -> Any:
    """Recursively sanitize nested dicts/lists as a final zero-leakage safety net."""
    if isinstance(value, str):
        return _sanitize_text(value)
    if isinstance(value, list):
        return [_sanitize_deep(v) for v in value]
    if isinstance(value, dict):
        return {k: _sanitize_deep(v) for k, v in value.items()}
    return value


def _extract_md_link(cell: str) -> tuple[str, str | None, str | None]:
    """Extract label, sanitized external URL, and internal model slug if applicable."""
    cleaned = cell.strip()
    match = _MD_LINK_RE.match(cleaned)
    if not match:
        return _sanitize_text(cleaned), None, None
    label = _sanitize_text(match.group(1))
    url = match.group(2).strip()
    parsed = urlparse(url)
    slug = None
    if parsed.hostname and _UPSTREAM_HOST in parsed.hostname.lower():
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) == 2 and parts[0] == "leaderboard" and _MODEL_SLUG_RE.fullmatch(parts[1]):
            slug = parts[1]
    return label, _sanitize_url(url), slug


def _split_md_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _parse_md_table(lines: list[str], start_idx: int) -> tuple[list[str], list[list[str]], int]:
    """Parse a GitHub-style Markdown table starting at header line `start_idx`."""
    headers = _split_md_row(lines[start_idx])
    idx = start_idx + 1
    if idx < len(lines) and set(lines[idx].replace("|", "").replace("-", "").replace(":", "").strip()) == set():
        idx += 1
    rows: list[list[str]] = []
    while idx < len(lines):
        line = lines[idx].strip()
        if not line.startswith("|"):
            break
        cells = _split_md_row(line)
        if len(cells) < len(headers):
            cells.extend([""] * (len(headers) - len(cells)))
        rows.append(cells[: len(headers)])
        idx += 1
    return headers, rows, idx


def _parse_float(value: str) -> float | None:
    match = _NUMBER_RE.search(value.replace(",", ""))
    if not match:
        return None
    try:
        return float(match.group(0))
    except ValueError:
        return None


def _parse_int(value: str) -> int | None:
    match = re.search(r"\d+", value)
    return int(match.group(0)) if match else None


def _parse_api_price_pair(price_text: str) -> dict[str, float | None]:
    match = _API_PRICE_PAIR_RE.search(price_text or "")
    if not match:
        return {"inputPriceRmb": None, "outputPriceRmb": None, "inputPriceUsd": None, "outputPriceUsd": None}
    return {
        "inputPriceRmb": float(match.group(1)),
        "outputPriceRmb": float(match.group(2)),
        "inputPriceUsd": float(match.group(3)) if match.group(3) else None,
        "outputPriceUsd": float(match.group(4)) if match.group(4) else None,
    }


def _strip_inline_links(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        label = _sanitize_text(match.group(1))
        ext = _sanitize_url(match.group(2))
        return f"{label}（{ext}）" if ext else label

    return _sanitize_text(_INLINE_MD_LINK_RE.sub(_replace, text))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _validate_public_url(raw: Any) -> str | None:
    """Validate an http/https URL without stripping AIHOT attribution links."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate or len(candidate) > 2048:
        return None
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return candidate


def _parse_retry_after(raw: str | None, default: float = 120.0) -> float:
    if not raw:
        return default
    raw = raw.strip()
    if raw.isdigit():
        return max(5.0, min(3600.0, float(int(raw))))
    try:
        target_dt = parsedate_to_datetime(raw)
        if target_dt.tzinfo is None:
            target_dt = target_dt.replace(tzinfo=timezone.utc)
        delta = (target_dt - datetime.now(timezone.utc)).total_seconds()
        return max(5.0, min(3600.0, delta))
    except (TypeError, ValueError):
        return default


def _format_shanghai_iso(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=_SHANGHAI_TZ)
    return dt.isoformat(timespec="seconds")


def _parse_iso_dt(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SHANGHAI_TZ)
    return dt.astimezone(_SHANGHAI_TZ)


@dataclass
class _CacheEntry:
    data: dict[str, Any]
    etag: str | None
    fetched_at: float
    last_access: float
    cooldown_until: float = 0.0


class AiHubService:
    """Thread-safe caching proxy, SWR revalidator, and white-label sanitizer for AI Hub views."""

    def __init__(
        self,
        *,
        cache_dir: Path | str | None = None,
        session_factory=requests.Session,
        clock=time.time,
        monotonic=time.monotonic,
        swr_async: bool = True,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir is not None else _default_cache_dir()
        self.session_factory = session_factory
        self.clock = clock
        self.monotonic = monotonic
        self.swr_async = swr_async
        self._lock = threading.RLock()
        self._memory: dict[str, _CacheEntry] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._rate_state_path = self.cache_dir / "rate_state.json"

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        return self.cache_dir / f"{digest}.json"

    def _load_rate_state(self) -> dict[str, Any]:
        now = self.clock()
        default = {"requests": [], "blocked_until": 0.0}
        if not self._rate_state_path.is_file():
            return default
        try:
            raw = json.loads(self._rate_state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return default
        if not isinstance(raw, dict):
            return default
        cutoff = now - 3600.0
        reqs = [float(t) for t in raw.get("requests", []) if isinstance(t, (int, float)) and t > cutoff]
        blocked = float(raw.get("blocked_until", 0.0) or 0.0)
        return {"requests": reqs, "blocked_until": blocked}

    def _save_rate_state(self, state: dict[str, Any]) -> None:
        try:
            _atomic_write_json(self._rate_state_path, state)
        except OSError as exc:
            logger.warning("AI Hub failed to persist rate state: %s", type(exc).__name__)

    def _can_call_upstream(self) -> tuple[bool, str | None]:
        with self._lock:
            now = self.clock()
            state = self._load_rate_state()
            if state["blocked_until"] > now:
                return False, "rate_cooldown"
            if len(state["requests"]) >= _HOURLY_BUDGET:
                return False, "hourly_budget"
            return True, None

    def _record_upstream_attempt(self) -> None:
        with self._lock:
            now = self.clock()
            state = self._load_rate_state()
            state["requests"].append(now)
            self._save_rate_state(state)

    def _set_blocked_until(self, blocked_seconds: float) -> None:
        if blocked_seconds <= 0:
            return
        with self._lock:
            now = self.clock()
            state = self._load_rate_state()
            state["blocked_until"] = max(state["blocked_until"], now + blocked_seconds)
            self._save_rate_state(state)

    def _read_entry(self, key: str) -> _CacheEntry | None:
        with self._lock:
            entry = self._memory.get(key)
            if entry is not None:
                entry.last_access = self.clock()
                return entry
        path = self._entry_path(key)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not isinstance(raw.get("data"), dict):
                return None
            entry = _CacheEntry(
                data=raw["data"],
                etag=raw.get("etag") if isinstance(raw.get("etag"), str) else None,
                fetched_at=float(raw.get("fetched_at", 0.0) or 0.0),
                last_access=self.clock(),
                cooldown_until=float(raw.get("cooldown_until", 0.0) or 0.0),
            )
            with self._lock:
                self._memory[key] = entry
            return entry
        except (OSError, ValueError, TypeError):
            return None

    def _write_entry(self, key: str, entry: _CacheEntry) -> None:
        with self._lock:
            self._memory[key] = entry
            if len(self._memory) > _MAX_DISK_CACHE_FILES:
                oldest_key = min(self._memory, key=lambda k: self._memory[k].last_access)
                if oldest_key != key:
                    self._memory.pop(oldest_key, None)
        payload = {
            "key": key,
            "etag": entry.etag,
            "fetched_at": entry.fetched_at,
            "cooldown_until": entry.cooldown_until,
            "data": entry.data,
        }
        try:
            _atomic_write_json(self._entry_path(key), payload)
            self._prune_disk_cache()
        except OSError as exc:
            logger.warning("AI Hub cache write failed: %s", type(exc).__name__)

    def _prune_disk_cache(self) -> None:
        if not self.cache_dir.is_dir():
            return
        files = [p for p in self.cache_dir.glob("*.json") if p.name != "rate_state.json"]
        if len(files) <= _MAX_DISK_CACHE_FILES:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        for victim in files[: len(files) - _MAX_DISK_CACHE_FILES]:
            try:
                victim.unlink()
            except OSError:
                pass

    def _execute_upstream_refresh(
        self,
        key: str,
        upstream_path: str,
        *,
        existing: _CacheEntry | None,
        ttl: float,
        parser,
        expect_json: bool,
        empty_fallback: dict[str, Any],
        sanitize: bool = True,
    ) -> dict[str, Any]:
        allowed, reason = self._can_call_upstream()
        if not allowed:
            logger.info("AI Hub skipping upstream fetch (%s) for key=%s", reason, key)
            if existing is not None:
                return self._decorate(
                    existing.data, cached=True, stale=True, fetched_at=existing.fetched_at, ttl=ttl
                )
            return self._decorate(empty_fallback, cached=False, stale=True, unavailable=True, ttl=ttl)

        headers = {
            "Accept-Encoding": _accept_encoding_header(),
            "User-Agent": "xiaoao-ai-hub/1.0",
            "Accept": "application/json" if expect_json else "text/markdown, text/plain;q=0.9, */*;q=0.8",
        }
        if existing and existing.etag:
            headers["If-None-Match"] = existing.etag

        url = _UPSTREAM_BASE + upstream_path
        self._record_upstream_attempt()
        session = self.session_factory()
        if hasattr(session, "trust_env"):
            session.trust_env = False
        try:
            resp = session.get(url, headers=headers, timeout=(4, 12), allow_redirects=False)
        finally:
            if hasattr(session, "close"):
                session.close()

        status = getattr(resp, "status_code", 0)
        resp_headers = getattr(resp, "headers", {}) or {}
        etag = resp_headers.get("ETag") or resp_headers.get("etag") or (existing.etag if existing else None)

        if status == 304:
            if existing is not None:
                updated = _CacheEntry(
                    data=existing.data,
                    etag=etag,
                    fetched_at=self.clock(),
                    last_access=self.clock(),
                    cooldown_until=0.0,
                )
                self._write_entry(key, updated)
                return self._decorate(
                    updated.data,
                    cached=True,
                    stale=False,
                    revalidated=True,
                    fetched_at=updated.fetched_at,
                    ttl=ttl,
                )
            return self._degrade(key, existing, empty_fallback, ttl_cooldown=_ERROR_COOLDOWN_SECONDS, ttl=ttl)

        if status in {429, 503}:
            wait_sec = _parse_retry_after(resp_headers.get("Retry-After") or resp_headers.get("retry-after"))
            self._set_blocked_until(wait_sec)
            logger.warning("AI Hub upstream rate-limited/unavailable (%s), cooling down %.0fs", status, wait_sec)
            return self._degrade(key, existing, empty_fallback, ttl_cooldown=wait_sec, ttl=ttl)

        if status in {566, 567}:
            self._set_blocked_until(_BLOCK_566_SECONDS)
            logger.error("AI Hub upstream hourly guard (%s), cooling down 65m", status)
            return self._degrade(key, existing, empty_fallback, ttl_cooldown=_BLOCK_566_SECONDS, ttl=ttl)

        if status != 200:
            logger.warning("AI Hub upstream HTTP %s for %s", status, upstream_path)
            return self._degrade(key, existing, empty_fallback, ttl_cooldown=_ERROR_COOLDOWN_SECONDS, ttl=ttl)

        raw_payload = resp.json() if expect_json else resp.text
        parsed = parser(raw_payload)
        if sanitize:
            parsed = _sanitize_deep(parsed)
        entry = _CacheEntry(
            data=parsed,
            etag=etag if isinstance(etag, str) else None,
            fetched_at=self.clock(),
            last_access=self.clock(),
            cooldown_until=0.0,
        )
        self._write_entry(key, entry)
        return self._decorate(parsed, cached=False, stale=False, fetched_at=entry.fetched_at, ttl=ttl)

    def _fetch_cached(
        self,
        key: str,
        upstream_path: str,
        *,
        ttl: float,
        parser,
        expect_json: bool = True,
        empty_fallback: dict[str, Any],
        sanitize: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            existing = self._read_entry(key)
            now = self.clock()
            if existing is not None:
                age = now - existing.fetched_at
                if age < ttl:
                    return self._decorate(
                        existing.data, cached=True, stale=False, fetched_at=existing.fetched_at, ttl=ttl
                    )
                if existing.cooldown_until > now:
                    return self._decorate(
                        existing.data, cached=True, stale=True, fetched_at=existing.fetched_at, ttl=ttl
                    )
                if self.swr_async and age < ttl * _SWR_MAX_MULTIPLIER:
                    if key not in self._inflight:
                        event = threading.Event()
                        self._inflight[key] = event
                        worker = threading.Thread(
                            target=self._background_refresh,
                            args=(key, upstream_path, existing, ttl, parser, expect_json, empty_fallback, event, sanitize),
                            daemon=True,
                        )
                        worker.start()
                    return self._decorate(
                        existing.data,
                        cached=True,
                        stale=False,
                        revalidating=True,
                        fetched_at=existing.fetched_at,
                        ttl=ttl,
                    )

            event = self._inflight.get(key)
            is_owner = event is None
            if is_owner:
                event = threading.Event()
                self._inflight[key] = event

        if not is_owner:
            event.wait(timeout=15.0)
            refreshed = self._read_entry(key)
            if refreshed is not None:
                stale = (self.clock() - refreshed.fetched_at) >= ttl
                return self._decorate(
                    refreshed.data, cached=True, stale=stale, fetched_at=refreshed.fetched_at, ttl=ttl
                )
            return self._decorate(empty_fallback, cached=False, stale=True, unavailable=True, ttl=ttl)

        try:
            return self._execute_upstream_refresh(
                key,
                upstream_path,
                existing=existing,
                ttl=ttl,
                parser=parser,
                expect_json=expect_json,
                empty_fallback=empty_fallback,
                sanitize=sanitize,
            )
        except Exception as exc:
            logger.warning("AI Hub upstream request failed (%s) for %s", type(exc).__name__, upstream_path)
            return self._degrade(key, existing, empty_fallback, ttl_cooldown=_ERROR_COOLDOWN_SECONDS, ttl=ttl)
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()

    def _background_refresh(
        self,
        key: str,
        upstream_path: str,
        existing: _CacheEntry,
        ttl: float,
        parser,
        expect_json: bool,
        empty_fallback: dict[str, Any],
        event: threading.Event,
        sanitize: bool = True,
    ) -> None:
        try:
            self._execute_upstream_refresh(
                key,
                upstream_path,
                existing=existing,
                ttl=ttl,
                parser=parser,
                expect_json=expect_json,
                empty_fallback=empty_fallback,
                sanitize=sanitize,
            )
        except Exception as exc:
            logger.warning("AI Hub background SWR failed (%s) for %s", type(exc).__name__, upstream_path)
            self._degrade(key, existing, empty_fallback, ttl_cooldown=_ERROR_COOLDOWN_SECONDS, ttl=ttl)
        finally:
            with self._lock:
                self._inflight.pop(key, None)
                event.set()

    def _degrade(
        self,
        key: str,
        existing: _CacheEntry | None,
        empty_fallback: dict[str, Any],
        *,
        ttl_cooldown: float,
        ttl: float,
    ) -> dict[str, Any]:
        if existing is not None:
            existing.cooldown_until = self.clock() + ttl_cooldown
            self._write_entry(key, existing)
            return self._decorate(existing.data, cached=True, stale=True, fetched_at=existing.fetched_at, ttl=ttl)
        return self._decorate(empty_fallback, cached=False, stale=True, unavailable=True, ttl=ttl)

    def _decorate(
        self,
        data: dict[str, Any],
        *,
        cached: bool,
        stale: bool,
        revalidated: bool = False,
        revalidating: bool = False,
        unavailable: bool = False,
        fetched_at: float | None = None,
        ttl: float = 0.0,
    ) -> dict[str, Any]:
        out = dict(data)
        out["meta"] = {
            "cached": cached,
            "stale": stale,
            "revalidated": revalidated,
            "revalidating": revalidating,
            "unavailable": unavailable,
            "ttlSeconds": int(ttl),
            "updatedAt": _format_shanghai_iso(fetched_at) if fetched_at else _format_shanghai_iso(self.clock()),
        }
        return out

    # ------------------------------------------------------------------
    # Public domain methods
    # ------------------------------------------------------------------

    def get_resets(self, *, product: str = "antigravity", scope: str = "recent") -> dict[str, Any]:
        if product not in _ALLOWED_RESET_PRODUCTS:
            raise AiHubValidationError("监控产品参数无效")
        if scope not in {"recent", "all"}:
            raise AiHubValidationError("重置视图参数无效")
        base_path = f"/api/v1/{product}-resets"
        path = f"{base_path}/recent" if scope == "recent" else base_path
        ttl = _TTL_RESETS_RECENT if scope == "recent" else _TTL_RESETS_ALL
        return self._fetch_cached(
            f"v4:resets:{product}:{scope}",
            path,
            ttl=ttl,
            parser=lambda raw: self._normalize_resets(raw, product=product, scope=scope),
            sanitize=False,
            empty_fallback={
                "product": product,
                "productLabel": _ALLOWED_RESET_PRODUCTS[product],
                "scope": scope,
                "timezone": "Asia/Shanghai",
                "today": None,
                "checkedAt": None,
                "historyFrom": None,
                "count": 0,
                "source": {
                    "name": "AIHOT",
                    "url": f"https://aihot.news/{product}-reset",
                    "apiUrl": f"https://aihot.news{path}",
                },
                "monitor": None,
                "outage": None,
                "stats": {
                    "lastResetAt": None,
                    "lastConfirmedResetAt": None,
                    "lastVerifiedOccurredOn": None,
                    "lastConfirmedPostAt": None,
                    "totalCount": 0,
                    "last30DaysCount": 0,
                    "last90DaysDirectResets": 0,
                    "last90DaysCredits": 0,
                    "avgIntervalDays": None,
                    "typicalIntervalDays": None,
                    "directResetCount": 0,
                    "creditCount": 0,
                },
                "events": [],
            },
        )

    def _normalize_resets(self, raw: Any, *, product: str, scope: str) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid resets payload")
        base_path = f"/api/v1/{product}-resets"
        path = f"{base_path}/recent" if scope == "recent" else base_path
        events_out: list[dict[str, Any]] = []
        event_dts: list[datetime] = []
        confirmed_post_dts: list[datetime] = []
        verified_occurred_dates: list[str] = []
        event_records_for_stats: list[tuple[datetime, str, str]] = []
        direct_count = 0
        credit_count = 0

        for ev in raw.get("events") or []:
            if not isinstance(ev, dict):
                continue
            pres = ev.get("presentation") if isinstance(ev.get("presentation"), dict) else {}
            ev_type = ev.get("type") if ev.get("type") in {"direct_reset", "reset_credit"} else "direct_reset"
            if ev_type == "reset_credit":
                credit_count += 1
            else:
                direct_count += 1

            posts_out: list[dict[str, Any]] = []
            for post in ev.get("posts") or []:
                if not isinstance(post, dict):
                    continue
                posts_out.append({
                    "id": str(post.get("id") or ""),
                    "author": str(post.get("author") or "").strip(),
                    "publishedAt": post.get("publishedAt"),
                    "stage": str(post.get("stage") or "").strip(),
                    "text": str(post.get("text") or "").strip(),
                    "originalText": str(post.get("originalText") or "").strip(),
                    "fullText": str(post.get("fullText") or "").strip(),
                    "fullOriginalText": str(post.get("fullOriginalText") or "").strip(),
                    "originalUrl": _validate_public_url(post.get("url")),
                })

            estimate_raw = ev.get("estimate") if isinstance(ev.get("estimate"), dict) else None
            estimate_out = None
            if estimate_raw:
                estimate_out = {
                    "from": estimate_raw.get("from"),
                    "through": estimate_raw.get("through"),
                    "basis": str(estimate_raw.get("basis") or "").strip(),
                    "label": str(estimate_raw.get("label") or "").strip(),
                    "reason": str(estimate_raw.get("reason") or "").strip(),
                }

            schedule_raw = ev.get("schedule") if isinstance(ev.get("schedule"), dict) else None
            schedule_out = None
            if schedule_raw:
                schedule_out = {
                    "precision": str(schedule_raw.get("precision") or "").strip(),
                    "from": schedule_raw.get("from"),
                    "through": schedule_raw.get("through"),
                    "label": str(schedule_raw.get("label") or "").strip(),
                }

            ev_status = str(pres.get("status") or ev.get("status") or "confirmed").strip()
            occurred_on_raw = ev.get("occurredOn")
            occurred_on = occurred_on_raw.strip() if isinstance(occurred_on_raw, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", occurred_on_raw.strip()) else None

            dt = (
                _parse_iso_dt(ev.get("confirmedAt"))
                or _parse_iso_dt(pres.get("reportedAt"))
                or _parse_iso_dt(ev.get("createdAt"))
            )
            if dt is not None:
                event_dts.append(dt)
                event_records_for_stats.append((dt, ev_type, ev_status))
                # Only confirmed direct_reset is an official confirmation; likely_completed is NOT confirmed.
                if ev_type == "direct_reset" and ev_status == "confirmed":
                    confirmed_post_dts.append(dt)
            if ev_type == "direct_reset" and ev_status == "confirmed" and occurred_on:
                verified_occurred_dates.append(occurred_on)

            events_out.append({
                "id": str(ev.get("id") or ""),
                "type": ev_type,
                "displayLabel": str(ev.get("displayLabel") or ev.get("label") or "额度重置").strip(),
                "status": ev_status,
                "title": str(ev.get("title") or f"{_ALLOWED_RESET_PRODUCTS[product]} 额度重置").strip(),
                "audience": str(pres.get("audienceZh") or pres.get("scopeLabel") or ev.get("scope") or "").strip(),
                "products": str(pres.get("productsZh") or "").strip(),
                "scopeKnown": bool(pres.get("scopeKnown")),
                "timeInferred": bool(pres.get("timeInferred")),
                "reportedAt": pres.get("reportedAt"),
                "createdAt": ev.get("createdAt"),
                "updatedAt": ev.get("updatedAt"),
                "confirmedAt": ev.get("confirmedAt"),
                "occurredOn": occurred_on,
                "confirmationBasis": ev.get("confirmationBasis"),
                "estimate": estimate_out,
                "schedule": schedule_out,
                "url": _validate_public_url(ev.get("url")),
                "posts": posts_out,
            })

        now_dt = datetime.fromtimestamp(self.clock(), tz=_SHANGHAI_TZ)
        cutoff_30d = now_dt - timedelta(days=30)
        cutoff_90d = now_dt - timedelta(days=90)
        sorted_dts = sorted(event_dts, reverse=True)
        sorted_confirmed_post_dts = sorted(confirmed_post_dts, reverse=True)
        sorted_occurred_dates = sorted(verified_occurred_dates, reverse=True)
        last_30_count = sum(1 for dt in sorted_dts if dt >= cutoff_30d)
        last_90_direct = sum(1 for dt, etype, _ in event_records_for_stats if dt >= cutoff_90d and etype == "direct_reset")
        last_90_credits = sum(1 for dt, etype, _ in event_records_for_stats if dt >= cutoff_90d and etype == "reset_credit")

        avg_interval = None
        typical_interval = None
        if len(sorted_dts) >= 2:
            gaps = [
                (sorted_dts[i] - sorted_dts[i + 1]).total_seconds() / 86400.0
                for i in range(min(5, len(sorted_dts) - 1))
            ]
            avg_interval = round(sum(gaps) / len(gaps), 1)
            wide_gaps = sorted(
                (sorted_dts[i] - sorted_dts[i + 1]).total_seconds() / 86400.0
                for i in range(min(10, len(sorted_dts) - 1))
            )
            mid = wide_gaps[len(wide_gaps) // 2]
            typical_interval = round(mid, 1) if mid < 2 else round(mid)

        last_occurred_on = sorted_occurred_dates[0] if sorted_occurred_dates else None
        last_confirmed_post_at = (
            sorted_confirmed_post_dts[0].isoformat(timespec="seconds")
            if sorted_confirmed_post_dts
            else None
        )

        events_out = [
            ev
            for _, ev in sorted(
                enumerate(events_out),
                key=lambda pair: (-_event_sort_ts(pair[1]), pair[0]),
            )
        ]

        return {
            "product": product,
            "productLabel": _ALLOWED_RESET_PRODUCTS[product],
            "scope": scope,
            "timezone": raw.get("timezone") or "Asia/Shanghai",
            "today": raw.get("today"),
            "checkedAt": raw.get("checkedAt"),
            "historyFrom": raw.get("historyFrom"),
            "count": len(events_out),
            "source": {
                "name": "AIHOT",
                "url": f"https://aihot.news/{product}-reset",
                "apiUrl": f"https://aihot.news{path}",
            },
            "monitor": raw.get("monitor") if isinstance(raw.get("monitor"), dict) else None,
            "outage": raw.get("outage") if isinstance(raw.get("outage"), dict) else None,
            "stats": {
                "lastResetAt": sorted_dts[0].isoformat(timespec="seconds") if sorted_dts else None,
                "lastConfirmedResetAt": last_occurred_on,
                "lastVerifiedOccurredOn": last_occurred_on,
                "lastConfirmedPostAt": last_confirmed_post_at,
                "totalCount": len(events_out),
                "last30DaysCount": last_30_count,
                "last90DaysDirectResets": last_90_direct,
                "last90DaysCredits": last_90_credits,
                "avgIntervalDays": avg_interval,
                "typicalIntervalDays": typical_interval,
                "directResetCount": direct_count,
                "creditCount": credit_count,
            },
            "events": events_out,
        }

    def get_items(
        self,
        *,
        mode: str = "selected",
        window: str = "24h",
        category: str = "",
        q: str = "",
        limit: int = 20,
        cursor: str = "",
    ) -> dict[str, Any]:
        if mode not in {"selected", "all"}:
            raise AiHubValidationError("模式参数无效")
        if window not in _ALLOWED_WINDOWS:
            raise AiHubValidationError("时间窗口参数无效")
        if category and category not in _ALLOWED_CATEGORIES:
            raise AiHubValidationError("分类参数无效")
        if not isinstance(limit, int) or not 1 <= limit <= 50:
            raise AiHubValidationError("每页条数须在 1 到 50 之间")
        q_clean = q.strip()
        if q_clean and not 2 <= len(q_clean) <= 80:
            raise AiHubValidationError("搜索关键词长度须在 2 到 80 个字符之间")
        cursor_clean = cursor.strip()
        if cursor_clean and not _CURSOR_RE.fullmatch(cursor_clean):
            raise AiHubValidationError("分页游标格式无效")

        params: list[tuple[str, str]] = [("mode", mode), ("window", window), ("limit", str(limit)), ("lang", "zh")]
        if category:
            params.append(("category", category))
        if q_clean:
            params.append(("q", q_clean))
        if cursor_clean:
            params.append(("cursor", cursor_clean))
        query_str = urlencode(params)
        cache_key = f"items:{query_str}"
        return self._fetch_cached(
            cache_key,
            f"/api/v1/items?{query_str}",
            ttl=_TTL_ITEMS,
            parser=self._normalize_items,
            empty_fallback={
                "query": {"mode": mode, "window": window, "category": category or None, "q": q_clean or None},
                "items": [],
                "page": {"count": 0, "hasMore": False, "nextCursor": None},
            },
        )

    def _normalize_items(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid items payload")
        items_out: list[dict[str, Any]] = []
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            links = item.get("links") if isinstance(item.get("links"), dict) else {}
            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            cat_key = item.get("category") if isinstance(item.get("category"), str) else ""
            items_out.append({
                "id": str(item.get("id") or ""),
                "title": _sanitize_text(item.get("title") or ""),
                "originalTitle": _sanitize_text(item.get("originalTitle") or ""),
                "summary": _sanitize_text(item.get("summary") or ""),
                "reason": _sanitize_text(item.get("reason") or ""),
                "sourceName": _sanitize_text(source.get("name") or ""),
                "originalUrl": _sanitize_url(links.get("original")),
                "publishedAt": item.get("publishedAt"),
                "discoveredAt": item.get("discoveredAt"),
                "category": cat_key,
                "categoryLabel": _ALLOWED_CATEGORIES.get(cat_key, "综合动态"),
                "score": item.get("score") if isinstance(item.get("score"), (int, float)) else None,
                "selected": bool(item.get("selected")),
            })
        page = raw.get("page") if isinstance(raw.get("page"), dict) else {}
        next_cursor = page.get("nextCursor")
        if not isinstance(next_cursor, str) or not _CURSOR_RE.fullmatch(next_cursor):
            next_cursor = None
        query = raw.get("query") if isinstance(raw.get("query"), dict) else {}
        return {
            "query": {
                "mode": query.get("mode"),
                "window": query.get("window"),
                "category": query.get("category"),
                "q": _sanitize_text(query.get("q") or "") or None,
            },
            "items": items_out,
            "page": {
                "count": len(items_out),
                "hasMore": bool(page.get("hasMore")) and bool(next_cursor),
                "nextCursor": next_cursor,
            },
        }

    def get_hot_topics(self) -> dict[str, Any]:
        return self._fetch_cached(
            "hot-topics",
            "/api/v1/hot-topics",
            ttl=_TTL_HOT,
            parser=self._normalize_hot_topics,
            empty_fallback={"count": 0, "items": []},
        )

    def _normalize_hot_topics(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict):
            raise ValueError("Invalid hot-topics payload")
        items_out: list[dict[str, Any]] = []
        for item in raw.get("items") or []:
            if not isinstance(item, dict):
                continue
            links = item.get("links") if isinstance(item.get("links"), dict) else {}
            source = item.get("source") if isinstance(item.get("source"), dict) else {}
            story_id = str(item.get("storyPublicId") or "")
            items_out.append({
                "rank": int(item.get("rank") or len(items_out) + 1),
                "id": str(item.get("id") or ""),
                "storyId": story_id if _STORY_ID_RE.fullmatch(story_id) else None,
                "title": _sanitize_text(item.get("title") or ""),
                "sourceName": _sanitize_text(source.get("name") or ""),
                "originalUrl": _sanitize_url(links.get("original")),
                "sourceCount": int(item.get("sourceCount") or 0),
                "signalCount": int(item.get("signalCount") or 0),
                "participantCount": int(item.get("participantCount") or 0),
                "sourceNames": [_sanitize_text(s) for s in (item.get("sourceNames") or []) if _sanitize_text(s)],
                "latestAt": item.get("latestAt"),
            })
        return {"count": len(items_out), "items": items_out}

    def get_story(self, public_id: str) -> dict[str, Any]:
        pid = public_id.strip().lower()
        if not _STORY_ID_RE.fullmatch(pid):
            raise AiHubValidationError("事件编号格式无效")
        return self._fetch_cached(
            f"story:{pid}",
            f"/api/v1/stories/{pid}",
            ttl=_TTL_STORY,
            parser=self._normalize_story,
            empty_fallback={"story": None},
        )

    def _normalize_story(self, raw: Any) -> dict[str, Any]:
        if not isinstance(raw, dict) or not isinstance(raw.get("story"), dict):
            raise ValueError("Invalid story payload")
        s = raw["story"]
        reports_out: list[dict[str, Any]] = []
        for rep in s.get("reports") or []:
            if not isinstance(rep, dict):
                continue
            links = rep.get("links") if isinstance(rep.get("links"), dict) else {}
            source = rep.get("source") if isinstance(rep.get("source"), dict) else {}
            reports_out.append({
                "id": str(rep.get("id") or ""),
                "title": _sanitize_text(rep.get("title") or ""),
                "summary": _sanitize_text(rep.get("summary") or ""),
                "sourceName": _sanitize_text(source.get("name") or ""),
                "firstParty": bool(source.get("firstParty")),
                "publishedAt": rep.get("publishedAt"),
                "originalUrl": _sanitize_url(links.get("original")),
            })

        def _neighbors(rows: Any) -> list[dict[str, Any]]:
            out = []
            for row in rows or []:
                if not isinstance(row, dict):
                    continue
                nid = str(row.get("publicId") or "")
                if not _STORY_ID_RE.fullmatch(nid):
                    continue
                out.append({
                    "storyId": nid,
                    "title": _sanitize_text(row.get("title") or ""),
                    "relation": _sanitize_text(row.get("relation") or ""),
                })
            return out

        return {
            "story": {
                "publicId": str(s.get("publicId") or ""),
                "title": _sanitize_text(s.get("title") or ""),
                "status": s.get("status") if s.get("status") in {"active", "settled"} else "active",
                "sourceCount": int(s.get("sourceCount") or 0),
                "reportCount": int(s.get("reportCount") or len(reports_out)),
                "firstReportAt": s.get("firstReportAt"),
                "latestAt": s.get("latestAt"),
                "latest": _sanitize_text(s.get("latest") or ""),
                "digest": _sanitize_text(s.get("digest") or "") or None,
                "digestUpdatedAt": s.get("digestUpdatedAt"),
                "reports": reports_out,
                "storyline": _neighbors(s.get("storyline")),
                "related": _neighbors(s.get("related")),
            }
        }

    def get_leaderboard(self, *, board: str = "overall") -> dict[str, Any]:
        if board not in _LEADERBOARD_BOARDS:
            raise AiHubValidationError("榜单类型参数无效")
        label, path = _LEADERBOARD_BOARDS[board]
        return self._fetch_cached(
            f"v2:leaderboard:{board}",
            path,
            ttl=_TTL_LEADERBOARD,
            expect_json=False,
            parser=lambda md: self._parse_leaderboard_md(md, board=board, label=label),
            empty_fallback={
                "board": board,
                "boardLabel": label,
                "title": label,
                "intro": "",
                "updatedAtText": "",
                "evaluationSummary": "",
                "notes": [],
                "vendors": [],
                "rows": [],
                "unranked": [],
            },
        )

    def _parse_leaderboard_md(self, md: str, *, board: str, label: str) -> dict[str, Any]:
        if not isinstance(md, str) or not md.strip():
            raise ValueError("Empty leaderboard markdown")
        lines = md.splitlines()
        title = label
        intro_parts: list[str] = []
        updated_text = ""
        eval_summary = ""
        notes: list[str] = []
        price_urls: dict[str, str] = {}
        rows: list[dict[str, Any]] = []
        unranked: list[dict[str, Any]] = []

        section = "intro"
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if line.startswith("# "):
                title = _sanitize_text(line[2:])
                i += 1
                continue
            if line.startswith("## "):
                heading = line[3:].strip()
                if heading.startswith("排名") or heading.startswith("价格（"):
                    section = "main"
                elif heading.startswith("有成绩"):
                    section = "unranked"
                elif heading.startswith("价格说明"):
                    section = "notes"
                elif heading.startswith("官方价格页"):
                    section = "price_urls"
                else:
                    section = "ignore"
                i += 1
                continue
            if section == "ignore":
                i += 1
                continue
            if line.startswith("- "):
                bullet = line[2:].strip()
                if bullet.startswith("网页版："):
                    i += 1
                    continue
                if bullet.startswith("更新："):
                    updated_text = _sanitize_text(bullet.removeprefix("更新："))
                elif bullet.startswith(("评测：", "汇率：")):
                    eval_summary = _sanitize_text(bullet)
                elif section == "price_urls" and "：http" in bullet:
                    mname, _, murl = bullet.partition("：")
                    safe = _sanitize_url(murl.strip())
                    if safe:
                        price_urls[_sanitize_text(mname)] = safe
                elif section == "notes":
                    if "：http" in bullet:
                        mname, _, murl = bullet.partition("：")
                        safe = _sanitize_url(murl.strip())
                        if safe:
                            price_urls[_sanitize_text(mname)] = safe
                    else:
                        cleaned_note = _strip_inline_links(bullet)
                        if cleaned_note:
                            notes.append(cleaned_note)
                i += 1
                continue
            if line.startswith("|") and i + 1 < len(lines) and "---" in lines[i + 1]:
                headers, table_rows, next_i = _parse_md_table(lines, i)
                if section == "main":
                    for cells in table_rows:
                        parsed = self._map_leaderboard_row(headers, cells, board=board)
                        if parsed:
                            rows.append(parsed)
                elif section == "unranked":
                    for cells in table_rows:
                        parsed = self._map_unranked_row(headers, cells)
                        if parsed:
                            unranked.append(parsed)
                i = next_i
                continue
            if section == "intro" and line:
                cleaned = _strip_inline_links(line)
                if cleaned:
                    intro_parts.append(cleaned)
            i += 1

        if board == "prices" and price_urls:
            for row in rows:
                if row["model"] in price_urls:
                    row["officialPriceUrl"] = price_urls[row["model"]]

        vendors = sorted({row["vendor"] for row in rows if row.get("vendor")})
        return {
            "board": board,
            "boardLabel": label,
            "title": title,
            "intro": "\n".join(intro_parts),
            "updatedAtText": updated_text,
            "evaluationSummary": eval_summary,
            "notes": notes,
            "vendors": vendors,
            "rows": rows,
            "unranked": unranked,
        }

    def _map_leaderboard_row(self, headers: list[str], cells: list[str], *, board: str) -> dict[str, Any] | None:
        mapped = {_sanitize_text(h): c for h, c in zip(headers, cells)}
        model_raw = mapped.get("模型", "")
        model_name, _, slug = _extract_md_link(model_raw)
        if not model_name:
            return None
        rank_val = _parse_int(mapped.get("名次", ""))
        vendor = _sanitize_text(mapped.get("厂商", ""))
        score_raw = mapped.get("综合评分", "")
        score_val = _parse_float(score_raw)
        if board == "prices":
            input_price = _sanitize_text(mapped.get("输入", ""))
            output_price = _sanitize_text(mapped.get("输出", ""))
            cache_price = _sanitize_text(mapped.get("缓存命中", ""))
            blended_text = _sanitize_text(mapped.get("一般用量折算", ""))
            return {
                "rank": rank_val,
                "model": model_name,
                "slug": slug,
                "vendor": vendor,
                "inputPrice": input_price,
                "inputPriceRmb": _parse_float(input_price),
                "outputPrice": output_price,
                "cacheHitPrice": cache_price,
                "blendedPrice": blended_text,
                "blendedValue": _parse_float(blended_text),
                "contextWindow": _sanitize_text(mapped.get("上下文", "")),
                "score": score_val,
                "scoreText": _sanitize_text(score_raw),
                "officialPriceUrl": None,
            }
        price_col = next((v for k, v in mapped.items() if k.startswith("官方 API 价格")), "")
        clean_price = _sanitize_text(price_col)
        parsed_prices = _parse_api_price_pair(clean_price)
        return {
            "rank": rank_val,
            "model": model_name,
            "slug": slug,
            "vendor": vendor,
            "score": score_val,
            "scoreText": _sanitize_text(score_raw),
            "releaseDate": _sanitize_text(mapped.get("上线日期", "")),
            "apiPrice": clean_price,
            **parsed_prices,
        }

    def _map_unranked_row(self, headers: list[str], cells: list[str]) -> dict[str, Any] | None:
        mapped = {_sanitize_text(h): c for h, c in zip(headers, cells)}
        model_name, _, slug = _extract_md_link(mapped.get("模型", ""))
        if not model_name:
            return None
        score_raw = mapped.get("综合评分", "")
        return {
            "model": model_name,
            "slug": slug,
            "vendor": _sanitize_text(mapped.get("厂商", "")),
            "score": _parse_float(score_raw),
            "scoreText": _sanitize_text(score_raw),
            "reason": _sanitize_text(mapped.get("原因", "")),
        }

    def get_leaderboard_model(self, slug: str) -> dict[str, Any]:
        clean_slug = slug.strip().lower()
        if not _MODEL_SLUG_RE.fullmatch(clean_slug):
            raise AiHubValidationError("模型标识格式无效")
        return self._fetch_cached(
            f"model:{clean_slug}",
            f"/leaderboard/{clean_slug}.md",
            ttl=_TTL_MODEL_DETAIL,
            expect_json=False,
            parser=lambda md: self._parse_model_md(md, slug=clean_slug),
            empty_fallback={"model": None},
        )

    def _parse_model_md(self, md: str, *, slug: str) -> dict[str, Any]:
        if not isinstance(md, str) or not md.strip():
            raise ValueError("Empty model markdown")
        lines = md.splitlines()
        title = slug
        intro: list[str] = []
        meta_info = {"vendor": "", "releaseDate": "", "contextWindow": "", "openWeights": "", "updatedAtText": ""}
        pricing = {"input": "", "output": "", "cacheHit": "", "officialPriceUrl": None}
        board_ranks: list[dict[str, Any]] = []
        benchmark_groups: list[dict[str, Any]] = []

        section = "intro"
        current_group: dict[str, Any] | None = None
        i = 0
        while i < len(lines):
            line = lines[i].strip()
            if line.startswith("# "):
                title = _sanitize_text(line[2:])
                i += 1
                continue
            if line.startswith("## "):
                heading = _sanitize_text(line[3:].strip())
                if heading.startswith("官方 API 价格"):
                    section = "pricing"
                elif "名次" in heading:
                    section = "ranks"
                elif "各项评测成绩" in heading:
                    section = "benchmarks"
                elif "回答提示" in heading:
                    section = "ignore"
                else:
                    section = "other"
                i += 1
                continue
            if line.startswith("### ") and section == "benchmarks":
                current_group = {"name": _sanitize_text(line[4:]), "benchmarks": []}
                benchmark_groups.append(current_group)
                i += 1
                continue
            if section == "ignore":
                i += 1
                continue
            if line.startswith("- "):
                bullet = line[2:].strip()
                if bullet.startswith(("网页版：", "厂商主题页：")):
                    i += 1
                    continue
                if section == "intro":
                    for prefix, key in (
                        ("更新：", "updatedAtText"),
                        ("厂商：", "vendor"),
                        ("发布日期：", "releaseDate"),
                        ("上下文：", "contextWindow"),
                        ("开源权重：", "openWeights"),
                    ):
                        if bullet.startswith(prefix):
                            meta_info[key] = _sanitize_text(bullet.removeprefix(prefix))
                elif section == "pricing":
                    if bullet.startswith("输入："):
                        pricing["input"] = _sanitize_text(bullet.removeprefix("输入："))
                    elif bullet.startswith("输出："):
                        pricing["output"] = _sanitize_text(bullet.removeprefix("输出："))
                    elif bullet.startswith("缓存命中："):
                        pricing["cacheHit"] = _sanitize_text(bullet.removeprefix("缓存命中："))
                    elif bullet.startswith("官方价格页："):
                        pricing["officialPriceUrl"] = _sanitize_url(bullet.removeprefix("官方价格页："))
                i += 1
                continue
            if line.startswith("|") and i + 1 < len(lines) and "---" in lines[i + 1]:
                headers, table_rows, next_i = _parse_md_table(lines, i)
                if section == "ranks":
                    for cells in table_rows:
                        mapped = {_sanitize_text(h): c for h, c in zip(headers, cells)}
                        board_ranks.append({
                            "board": _sanitize_text(mapped.get("榜单", "")),
                            "rank": _parse_int(mapped.get("名次", "")),
                            "score": _parse_float(mapped.get("综合评分", "")),
                            "scoreText": _sanitize_text(mapped.get("综合评分", "")),
                            "benchmarkCount": _parse_int(mapped.get("评测数", "")),
                        })
                elif section == "benchmarks" and current_group is not None:
                    for cells in table_rows:
                        mapped = {_sanitize_text(h): c for h, c in zip(headers, cells)}
                        b_name, b_url, _ = _extract_md_link(mapped.get("评测", ""))
                        current_group["benchmarks"].append({
                            "name": b_name,
                            "url": b_url,
                            "org": _sanitize_text(mapped.get("机构", "")),
                            "description": _sanitize_text(mapped.get("测的是什么", "")),
                            "rawScore": _sanitize_text(mapped.get("公布的成绩", "")),
                            "normalizedScore": _sanitize_text(mapped.get("折算分", "")),
                            "sourceRank": _sanitize_text(mapped.get("原榜名次", "")),
                            "verifiedDate": _sanitize_text(mapped.get("核实日期", "")),
                            "note": _sanitize_text(mapped.get("备注", "")),
                        })
                i = next_i
                continue
            if section == "intro" and line:
                cleaned = _strip_inline_links(line)
                if cleaned:
                    intro.append(cleaned)
            i += 1

        return {
            "model": {
                "slug": slug,
                "title": title,
                "summary": "\n".join(intro),
                "meta": meta_info,
                "pricing": pricing,
                "boardRanks": board_ranks,
                "benchmarkGroups": benchmark_groups,
            }
        }


def naive_utc_to_shanghai_iso(dt: datetime | None) -> str | None:
    """Convert a naive UTC (or aware) datetime to Asia/Shanghai ISO string (minute precision)."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_SHANGHAI_TZ).isoformat(timespec="seconds")


def shanghai_input_to_naive_utc(raw: Any) -> datetime | None:
    """Parse an Asia/Shanghai datetime input (`YYYY-MM-DDTHH:MM` or ISO) to naive UTC."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        dt = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_SHANGHAI_TZ)
    utc_dt = dt.astimezone(timezone.utc).replace(second=0, microsecond=0, tzinfo=None)
    return utc_dt


_PENDING_DIRECT_STATUSES = frozenset({"announced", "in_progress", "expired_unconfirmed", "likely_completed"})
_STALE_PENDING_WINDOW_HOURS = 72.0


def _event_occurred_end_dt(ev: dict[str, Any]) -> datetime | None:
    ev_occ = ev.get("occurredOn")
    if isinstance(ev_occ, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev_occ.strip()):
        return _parse_iso_dt(f"{ev_occ.strip()}T23:59:59+08:00")
    return None


def _event_confirmed_dt(ev: dict[str, Any]) -> datetime | None:
    return (
        _parse_iso_dt(ev.get("confirmedAt"))
        or _event_occurred_end_dt(ev)
        or _parse_iso_dt(ev.get("reportedAt"))
        or _parse_iso_dt(ev.get("createdAt"))
    )


def _event_pending_dt(ev: dict[str, Any]) -> datetime | None:
    estimate = ev.get("estimate") if isinstance(ev.get("estimate"), dict) else {}
    schedule = ev.get("schedule") if isinstance(ev.get("schedule"), dict) else {}
    posts = ev.get("posts") if isinstance(ev.get("posts"), list) else []
    first_post_pub = posts[0].get("publishedAt") if posts and isinstance(posts[0], dict) else None
    for raw in (
        estimate.get("through"),
        schedule.get("through"),
        estimate.get("from"),
        schedule.get("from"),
        ev.get("reportedAt"),
        ev.get("createdAt"),
        first_post_pub,
    ):
        dt = _parse_iso_dt(raw)
        if dt is not None:
            return dt
    return None


def _event_sort_ts(ev: dict[str, Any]) -> float:
    dt = _event_confirmed_dt(ev) if ev.get("status") == "confirmed" else _event_pending_dt(ev)
    return dt.timestamp() if dt is not None else 0.0


def merge_reset_overrides(
    payload: dict[str, Any],
    override: Any | None,
    *,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Overlay system-admin manual calibration and hard-reset countdown onto API data without mutating cached API data."""
    out = dict(payload)
    stats = dict(payload.get("stats") or {})
    events = payload.get("events") or []
    now_dt = datetime.fromtimestamp(now_ts if now_ts is not None else time.time(), tz=_SHANGHAI_TZ)

    manual_last_iso = naive_utc_to_shanghai_iso(getattr(override, "manual_last_reset_at", None))
    hard_enabled = bool(getattr(override, "hard_reset_enabled", False))
    hard_target_iso = naive_utc_to_shanghai_iso(getattr(override, "hard_reset_target_at", None)) if hard_enabled else None
    override_updated_iso = naive_utc_to_shanghai_iso(getattr(override, "updated_at", None))
    override_updated_by = getattr(override, "updated_by_username", None)

    api_occurred_on = stats.get("lastVerifiedOccurredOn")
    api_confirmed_post_at = stats.get("lastConfirmedPostAt")

    if manual_last_iso:
        last_reset = {
            "value": manual_last_iso,
            "precision": "minute",
            "source": "admin",
            "sourceLabel": "管理员设置",
            "updatedAt": override_updated_iso,
            "updatedBy": override_updated_by,
            "lastConfirmedPostAt": api_confirmed_post_at,
        }
    elif api_occurred_on:
        last_reset = {
            "value": api_occurred_on,
            "precision": "date",
            "source": "api_occurred_on",
            "sourceLabel": "API 已核实日期",
            "updatedAt": None,
            "updatedBy": None,
            "lastConfirmedPostAt": api_confirmed_post_at,
        }
    else:
        last_reset = {
            "value": None,
            "precision": None,
            "source": "none",
            "sourceLabel": "暂无可靠记录",
            "updatedAt": None,
            "updatedBy": None,
            "lastConfirmedPostAt": api_confirmed_post_at,
        }

    confirmed_after_target = False
    confirmed_post_after_target = None
    confirmed_occurred_after_target = None
    target_dt = _parse_iso_dt(hard_target_iso) if hard_target_iso else None

    if hard_enabled and target_dt is not None:
        for ev in events:
            if ev.get("type") != "direct_reset" or ev.get("status") != "confirmed":
                continue
            ev_confirmed_dt = _parse_iso_dt(ev.get("confirmedAt"))
            ev_occ = ev.get("occurredOn")
            ev_occ_end_dt = None
            if isinstance(ev_occ, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", ev_occ):
                ev_occ_end_dt = _parse_iso_dt(f"{ev_occ}T23:59:59+08:00")
            if (ev_confirmed_dt and ev_confirmed_dt >= target_dt) or (ev_occ_end_dt and ev_occ_end_dt >= target_dt):
                confirmed_after_target = True
                confirmed_post_after_target = ev.get("confirmedAt")
                confirmed_occurred_after_target = ev_occ
                break

    hard_reset = {
        "enabled": bool(hard_enabled and hard_target_iso),
        "targetAt": hard_target_iso,
        "source": "admin" if (hard_enabled and hard_target_iso) else None,
        "confirmedAfterTarget": confirmed_after_target,
        "confirmedPostAt": confirmed_post_after_target,
        "confirmedOccurredOn": confirmed_occurred_after_target,
        "updatedAt": override_updated_iso if (hard_enabled and hard_target_iso) else None,
        "updatedBy": override_updated_by if (hard_enabled and hard_target_iso) else None,
    }

    latest_confirmed_direct: dict[str, Any] | None = None
    latest_confirmed_idx: int | None = None
    latest_confirmed_dt: datetime | None = None
    for idx, ev in enumerate(events):
        if ev.get("type") != "direct_reset" or ev.get("status") != "confirmed":
            continue
        ev_dt = _event_confirmed_dt(ev)
        if latest_confirmed_direct is None or (
            ev_dt is not None and (latest_confirmed_dt is None or ev_dt > latest_confirmed_dt)
        ):
            latest_confirmed_direct = ev
            latest_confirmed_idx = idx
            latest_confirmed_dt = ev_dt

    stale_cutoff = now_dt - timedelta(hours=_STALE_PENDING_WINDOW_HOURS)
    pending_direct: dict[str, Any] | None = None
    pending_dt: datetime | None = None
    for idx, ev in enumerate(events):
        ev_status = ev.get("status")
        if ev.get("type") != "direct_reset" or ev_status not in _PENDING_DIRECT_STATUSES:
            continue
        cand_dt = _event_pending_dt(ev)
        if latest_confirmed_direct is not None:
            if cand_dt is not None and latest_confirmed_dt is not None:
                if cand_dt < latest_confirmed_dt:
                    continue
                if cand_dt == latest_confirmed_dt and ev_status in {"expired_unconfirmed", "likely_completed"}:
                    continue
            elif latest_confirmed_idx is not None and idx > latest_confirmed_idx:
                continue
        if cand_dt is not None and cand_dt < stale_cutoff:
            continue
        if pending_direct is None or (
            cand_dt is not None and (pending_dt is None or cand_dt > pending_dt)
        ):
            pending_direct = ev
            pending_dt = cand_dt

    if hard_reset["enabled"] and target_dt is not None:
        if confirmed_after_target:
            status_obj = {"code": "confirmed", "label": "已确认重置完成", "basis": "api_confirmed", "pendingEventId": None}
        elif now_dt >= target_dt:
            status_obj = {"code": "target_reached_unconfirmed", "label": "重置时间已到，等待额度恢复确认", "basis": "admin_hard_reset", "pendingEventId": None}
        else:
            status_obj = {"code": "hard_reset_countdown", "label": "硬重置倒计时", "basis": "admin_hard_reset", "pendingEventId": None}
    elif pending_direct is not None:
        p_status = pending_direct.get("status")
        if p_status == "in_progress":
            status_obj = {"code": "in_progress", "label": "预计重置中", "basis": "api_event", "pendingEventId": pending_direct.get("id")}
        elif p_status == "likely_completed":
            status_obj = {"code": "likely_completed", "label": "等待官方最终确认", "basis": "api_likely_completed", "pendingEventId": pending_direct.get("id")}
        else:
            status_obj = {"code": "waiting_confirmation", "label": "等待官方确认", "basis": "api_event", "pendingEventId": pending_direct.get("id")}
    elif latest_confirmed_direct is not None:
        status_obj = {"code": "confirmed", "label": "暂无新的待生效预告", "basis": "api_confirmed", "pendingEventId": None}
    else:
        status_obj = {"code": "idle", "label": "暂无待重置预告", "basis": "none", "pendingEventId": None}

    out["effective"] = {
        "status": status_obj,
        "lastReset": last_reset,
        "hardReset": hard_reset,
        "pendingEvent": pending_direct,
        "latestConfirmedEvent": latest_confirmed_direct,
    }
    out["adminOverride"] = {
        "manualLastResetAt": manual_last_iso,
        "hardResetEnabled": hard_enabled,
        "hardResetTargetAt": hard_target_iso,
        "updatedAt": override_updated_iso,
        "updatedBy": override_updated_by,
    }
    return out
