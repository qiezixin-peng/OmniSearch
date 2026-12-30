import asyncio
import json
import os
import re
import shutil
import subprocess
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4

from omnisearch.domain.enums import AdapterReliability, Channel, SourceCategory
from omnisearch.domain.models import ProviderCapabilities, SearchRequest, SearchResult
from omnisearch.providers.base import ProviderAdapter, ProviderError

AGENT_REACH_READ_HOSTS: tuple[str, ...] = (
    "bilibili.com",
    "b23.tv",
    "v2ex.com",
    "xiaohongshu.com",
    "xhslink.com",
    "xueqiu.com",
)

_DEFAULT_CHANNELS = frozenset({"bilibili", "v2ex"})
_V2EX_TOPIC_ID_RE = re.compile(r"/t/(\d+)")
_STATE_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _default_state_path() -> Path:
    return Path.home() / ".agent-reach" / "state.json"


def _load_state(state_path: Path | None = None) -> dict[str, Any] | None:
    target = state_path if state_path is not None else _default_state_path()
    try:
        stat = target.stat()
    except OSError:
        return None
    if not target.is_file():
        return None
    key = str(target)
    mtime = stat.st_mtime
    cached = _STATE_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    _STATE_CACHE[key] = (mtime, data)
    return data


def _channel_entry_disabled(val: Any) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return not val
    if isinstance(val, dict):
        if "enabled" in val and val["enabled"] is False:
            return True
        status = str(val.get("status") or "").strip().lower()
        if status in {"removed", "disabled", "not_added"}:
            return True
    return bool(
        isinstance(val, str) and val.strip().lower() in {"removed", "disabled", "not_added"}
    )


def is_agent_reach_channel_active(channel: str, state_path: Path | None = None) -> bool:
    ch = channel.strip().lower()
    if not ch:
        return False
    is_default = ch in _DEFAULT_CHANNELS
    state = _load_state(state_path)
    if state is None:
        return is_default
    removed_defaults = {
        str(item).strip().lower() for item in (state.get("removed_defaults") or [])
    }
    if ch in removed_defaults:
        return False
    channels = state.get("channels")
    if isinstance(channels, dict) and ch in channels:
        return not _channel_entry_disabled(channels[ch])
    return is_default


def agent_reach_channel_for_url(raw_url: str) -> str | None:
    host = (urlsplit(raw_url.strip()).hostname or "").lower()
    if any(host == nh or host.endswith(f".{nh}") for nh in ("bilibili.com", "b23.tv")):
        return "bilibili"
    if host == "v2ex.com" or host.endswith(".v2ex.com"):
        return "v2ex"
    if any(host == nh or host.endswith(f".{nh}") for nh in ("xiaohongshu.com", "xhslink.com")):
        return "xiaohongshu"
    if host == "xueqiu.com" or host.endswith(".xueqiu.com"):
        return "xueqiu"
    return None


def is_agent_reach_url(raw_url: str) -> bool:
    return agent_reach_channel_for_url(raw_url) is not None


def is_active_agent_reach_url(raw_url: str, state_path: Path | None = None) -> bool:
    ch = agent_reach_channel_for_url(raw_url)
    return bool(ch and is_agent_reach_channel_active(ch, state_path=state_path))


def discover_agent_reach(explicit: str = "") -> str | None:
    if explicit and explicit.strip():
        cand = Path(explicit.strip()).expanduser()
        if cand.is_file():
            return str(cand)
    found = shutil.which("agent-reach")
    if found:
        return found
    home_cand = Path.home() / ".local" / "bin" / "agent-reach.exe"
    if home_cand.is_file():
        return str(home_cand)
    return None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _map_error(err: dict[str, Any] | None) -> ProviderError:
    if not isinstance(err, dict):
        return ProviderError("SOURCE_CLIENT_ERROR", "agent-reach returned error without details")
    code = str(err.get("code") or "").strip().upper()
    msg = str(err.get("message") or "agent-reach failed").strip()
    hint = str(err.get("hint") or "").strip()
    if hint:
        msg = f"{msg} ({hint})"
    if code == "NEED_LOGIN":
        return ProviderError("AUTH_REQUIRED", msg, retryable=False)
    if code == "NEED_SETUP":
        return ProviderError("NOT_CONFIGURED", msg, retryable=False)
    if code == "RATE_LIMITED":
        return ProviderError("RATE_LIMITED", msg, retryable=True)
    if code == "PLATFORM_BLOCKED":
        return ProviderError("PLATFORM_BLOCKED", msg, retryable=False)
    if code == "TIMEOUT":
        return ProviderError("TIMEOUT", msg, retryable=True)
    if code == "NOT_FOUND":
        return ProviderError("NOT_FOUND", msg, retryable=False)
    if code == "BAD_INPUT":
        return ProviderError("INVALID_REQUEST", msg, retryable=False)
    return ProviderError("SOURCE_CLIENT_ERROR", msg, retryable=False)


def _run_agent_reach_sync(
    executable: str,
    args: list[str],
    timeout_seconds: float,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [executable, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
            env=env,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError("TIMEOUT", "agent-reach command timed out", retryable=True) from exc
    except OSError as exc:
        raise ProviderError("SOURCE_CLIENT_ERROR", str(exc)) from exc

    stdout = (proc.stdout or "").strip()
    if "{" in stdout:
        try:
            payload = json.loads(stdout[stdout.index("{") :])
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if not payload.get("ok"):
                raise _map_error(payload.get("error"))
            return payload
    if proc.returncode != 0:
        detail = (proc.stderr or "").strip() or f"exit code {proc.returncode}"
        raise ProviderError("SOURCE_CLIENT_ERROR", detail)
    raise ProviderError("INVALID_RESPONSE", "agent-reach returned invalid JSON")


async def read_with_agent_reach(
    executable: str,
    target_url: str,
    *,
    timeout_seconds: float = 20.0,
) -> tuple[dict[str, Any], str]:
    payload = await asyncio.to_thread(
        _run_agent_reach_sync, executable, ["read", target_url], timeout_seconds
    )
    items = payload.get("items") or []
    if not items or not isinstance(items[0], dict):
        raise ProviderError("NOT_FOUND", "agent-reach read returned no items")
    return items[0], str(payload.get("backend") or "agent-reach")


class AgentReachAdapter(ProviderAdapter):
    """CLI-backed adapter wrapping Agent-Reach for vertical Chinese community platforms."""

    def __init__(
        self,
        *,
        source_id: str,
        adapter_id: str,
        channel: str,
        result_type: str,
        search_capabilities: set[str],
        enabled: bool = True,
        executable: str = "",
        timeout_seconds: float = 25.0,
        state_path: Path | None = None,
        v2ex_fallback: ProviderAdapter | None = None,
        hot_cache_ttl_seconds: float = 90.0,
    ) -> None:
        self.source_id = source_id
        self.adapter_id = adapter_id
        self.channel = channel
        self.result_type = result_type
        self._search_capabilities = search_capabilities
        self.enabled = enabled
        self.executable = discover_agent_reach(executable) if enabled else None
        self.timeout_seconds = timeout_seconds
        self.state_path = state_path
        self.v2ex_fallback = v2ex_fallback
        self.hot_cache_ttl_seconds = hot_cache_ttl_seconds
        self._hot_cache: tuple[float, list[dict[str, Any]], str] | None = None

    @property
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            source_id=self.source_id,
            adapter_id=self.adapter_id,
            category=SourceCategory.COMMUNITY,
            channel=Channel.API,
            supported_languages={"*"},
            search_capabilities=self._search_capabilities,
            supports_pagination=False,
            supports_date_filter=False,
            supports_domain_filter=False,
            max_concurrency=1,
            requires_credentials=False,
            backend="agent_reach",
            reliability_class=AdapterReliability.SOURCE_CLIENT,
        )

    @property
    def is_configured(self) -> bool:
        return bool(
            self.enabled
            and self.executable
            and is_agent_reach_channel_active(self.channel, state_path=self.state_path)
        )

    @property
    def min_request_interval_seconds(self) -> float:
        return 0.5

    async def healthcheck(self) -> bool:
        return self.is_configured

    async def _fetch_v2ex_hot(self, fetch_limit: int) -> tuple[list[dict[str, Any]], str]:
        now = monotonic()
        if (
            self.hot_cache_ttl_seconds > 0
            and self._hot_cache is not None
            and now < self._hot_cache[0]
        ):
            return list(self._hot_cache[1]), self._hot_cache[2]
        assert self.executable is not None
        payload = await asyncio.to_thread(
            _run_agent_reach_sync,
            self.executable,
            ["v2ex", "hot", "--limit", str(fetch_limit)],
            self.timeout_seconds,
        )
        items = list(payload.get("items") or [])
        backend = str(payload.get("backend") or "agent-reach")
        if self.hot_cache_ttl_seconds > 0 and items:
            self._hot_cache = (monotonic() + self.hot_cache_ttl_seconds, list(items), backend)
        return items, backend

    async def search(self, request: SearchRequest) -> AsyncIterator[SearchResult]:
        if not self.is_configured or not self.executable:
            raise ProviderError(
                "NOT_CONFIGURED",
                "agent-reach executable not found, disabled, or channel not added",
            )
        limit = max(1, min(request.max_results, 20))
        v2ex_filter = ""
        if self.channel == "v2ex":
            q_trim = request.query.strip()
            q_low = q_trim.lower()
            if q_low.startswith("node:"):
                node_name = q_trim[len("node:") :].strip()
                if not node_name:
                    raise ProviderError("INVALID_REQUEST", "v2ex node name is empty")
                payload = await asyncio.to_thread(
                    _run_agent_reach_sync,
                    self.executable,
                    ["v2ex", "node", node_name, "--limit", str(limit)],
                    self.timeout_seconds,
                )
                items = list(payload.get("items") or [])
                backend = str(payload.get("backend") or "agent-reach")
            else:
                if q_low and q_low not in {"hot", "热门"}:
                    v2ex_filter = q_trim
                items, backend = await self._fetch_v2ex_hot(max(limit, 30))
        else:
            payload = await asyncio.to_thread(
                _run_agent_reach_sync,
                self.executable,
                [self.channel, "search", request.query, "--limit", str(limit)],
                self.timeout_seconds,
            )
            items = list(payload.get("items") or [])
            backend = str(payload.get("backend") or "agent-reach")

        tokens = [tok for tok in v2ex_filter.lower().split() if tok]
        emitted = 0
        seen_urls: set[str] = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or "").strip()
            if not item_url:
                continue
            title = str(item.get("title") or "").strip() or item_url
            text = str(item.get("text") or "").strip()
            if tokens:
                hay = f"{title}\n{text}".lower()
                if not any(tok in hay for tok in tokens):
                    continue
            raw = item.get("raw") if isinstance(item.get("raw"), dict) else None
            ext: dict[str, str] = {}
            if raw:
                if raw.get("bvid"):
                    ext["bilibili_bvid"] = str(raw["bvid"])
                if raw.get("id") not in (None, ""):
                    ext[f"{self.source_id}_id"] = str(raw["id"])
            authors = [str(item["author"]).strip()] if str(item.get("author") or "").strip() else []
            seen_urls.add(item_url.rstrip("/"))
            yield SearchResult(
                source_id=self.source_id,
                adapter_id=self.adapter_id,
                channel=Channel.API,
                result_type=self.result_type,
                title=title,
                url=item_url,
                original_language=request.language,
                snippet=(text[:600] or None),
                published_at=_parse_iso(item.get("published_at")),
                authors=authors,
                external_identifiers=ext,
                raw_payload={
                    "agent_reach_channel": self.channel,
                    "agent_reach_backend": backend,
                    **({"raw": raw} if raw is not None else {}),
                },
            )
            emitted += 1
            if emitted >= limit:
                return

        if (
            self.channel == "v2ex"
            and v2ex_filter
            and emitted < min(limit, 3)
            and self.v2ex_fallback is not None
            and getattr(self.v2ex_fallback, "is_configured", False)
        ):
            fb_req = SearchRequest(
                query_id=uuid4(),
                query=v2ex_filter,
                language=request.language,
                max_results=limit,
                domain="v2ex.com",
            )
            try:
                fb_items = [item async for item in self.v2ex_fallback.search(fb_req)]
            except Exception:
                return
            for fr in fb_items:
                u_str = str(fr.url).strip()
                u_key = u_str.rstrip("/")
                if not u_key or u_key in seen_urls:
                    continue
                seen_urls.add(u_key)
                ext = dict(fr.external_identifiers)
                match = _V2EX_TOPIC_ID_RE.search(u_str)
                if match:
                    ext["v2ex_id"] = match.group(1)
                yield SearchResult(
                    source_id="v2ex",
                    adapter_id=self.adapter_id,
                    channel=Channel.API,
                    result_type="post",
                    title=fr.title,
                    url=u_str,
                    original_language=request.language,
                    snippet=fr.snippet,
                    published_at=fr.published_at,
                    external_identifiers=ext,
                    raw_payload={
                        "agent_reach_channel": "v2ex",
                        "v2ex_search_mode": "keenable_site_index",
                    },
                )
                emitted += 1
                if emitted >= limit:
                    return
