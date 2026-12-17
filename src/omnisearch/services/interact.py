import asyncio
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, HttpUrl, model_validator

from omnisearch.domain.models import StrictModel
from omnisearch.fetchers.ego import EgoBrowserFetcher, EgoBrowserUnavailable
from omnisearch.security import UnsafeUrlError, validate_public_url
from omnisearch.services.acquisition import AcquiredDocument
from omnisearch.services.interact_backends import (
    InteractSession,
    cleanup_failed_new_session,
    cleanup_unsafe_session,
    close_interact_entry,
    evict_oldest_session,
    finalize_session_state,
    run_patchright_session,
)
from omnisearch.storage.documents import DocumentRepository, StoredDocument

_CHALLENGE_MARKERS = (
    "verify you are human",
    "checking your browser",
    "attention required! | cloudflare",
    "cf-turnstile",
    "g-recaptcha",
    "hcaptcha",
    "captcha",
)


class PageAction(StrictModel):
    type: Literal[
        "click", "fill", "press", "wait_selector", "wait_ms", "scroll", "evaluate_text"
    ]
    selector: str | None = Field(default=None, max_length=1000)
    value: str | None = Field(default=None, max_length=4000)
    timeout_ms: int = Field(default=10_000, ge=100, le=120_000)
    delta_y: int = Field(default=600, ge=-20_000, le=20_000)

    @model_validator(mode="before")
    @classmethod
    def normalize_action_aliases(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        if data.get("type") in {"wait", "sleep"}:
            data["type"] = "wait_ms"
        ms_val = data.pop("ms", None)
        dur_val = data.pop("duration_ms", None)
        alias_timeout = ms_val if ms_val is not None else dur_val
        if ("timeout_ms" not in data or data["timeout_ms"] is None) and alias_timeout is not None:
            data["timeout_ms"] = alias_timeout
        if data.get("type") == "wait_ms" and (
            "timeout_ms" not in data or data["timeout_ms"] is None
        ):
            val = data.get("value")
            if (isinstance(val, int) and not isinstance(val, bool)) or (
                isinstance(val, str) and val.strip().isdigit()
            ):
                data["timeout_ms"] = int(val)
                data["value"] = None
        if (
            data.get("type") == "wait_selector"
            and not data.get("selector")
            and isinstance(data.get("value"), str)
            and data["value"].strip()
        ):
            data["selector"] = data["value"]
            data["value"] = None
        return data

    @model_validator(mode="after")
    def validate_action_fields(self) -> "PageAction":
        if self.type in {"click", "wait_selector", "evaluate_text"} and not self.selector:
            raise ValueError(f"{self.type} action requires selector")
        if self.type == "fill" and (not self.selector or self.value is None):
            raise ValueError("fill action requires selector and value")
        if self.type == "press" and not self.value:
            raise ValueError("press action requires key value")
        return self


class PageInteractRequest(StrictModel):
    url: HttpUrl | None = None
    session_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        pattern=r"^[A-Za-z0-9_-]{1,64}$",
    )
    backend: Literal["auto", "ego", "patchright"] = "auto"
    actions: list[PageAction] = Field(default_factory=list, max_length=30)
    keep_session: bool = True
    close_session: bool = False
    handoff_to_user: bool = False
    store_document: bool = True
    timeout_ms: int = Field(default=30_000, ge=1_000, le=180_000)

    @model_validator(mode="after")
    def validate_target(self) -> "PageInteractRequest":
        if self.url is None and not self.session_id:
            raise ValueError("either url or session_id is required")
        if self.session_id is not None:
            from omnisearch.services.interact_backends import _WINDOWS_RESERVED_NAMES

            if self.session_id.upper() in _WINDOWS_RESERVED_NAMES:
                raise ValueError("invalid interact session_id")
        return self


class PageInteractResult(StrictModel):
    session_id: str
    backend: str
    final_url: HttpUrl
    title: str | None = None
    actions_executed: int = Field(ge=0)
    action_outputs: list[dict[str, Any]] = Field(default_factory=list)
    ego_task_space_id: int | None = None
    handoff_required: bool = False
    document: AcquiredDocument
    stored: StoredDocument | None = None


def _looks_like_challenge_or_login(
    title: str | None,
    text: str,
    raw_html: str = "",
) -> bool:
    haystack = f"{title or ''}\n{text[:2000]}\n{raw_html[:20000]}".lower()
    return any(marker in haystack for marker in _CHALLENGE_MARKERS)


class PageInteractionService:
    """Controlled multi-step page interaction loop with Ego and isolated Patchright sessions."""

    def __init__(
        self,
        ego_fetcher: EgoBrowserFetcher,
        documents: DocumentRepository,
        chrome_profile_root: Path,
        *,
        headless: bool = True,
        patchright_channel: str = "chrome",
        max_sessions: int = 16,
        disable_gpu: bool = True,
        disable_background_downloads: bool = True,
        prefer_ego_auto: bool = True,
        patchright_runner: Any | None = None,
    ) -> None:
        self.ego_fetcher = ego_fetcher
        self.documents = documents
        self.chrome_profile_root = Path(chrome_profile_root)
        self.headless = headless
        self.patchright_channel = patchright_channel
        self.max_sessions = max_sessions
        self.disable_gpu = disable_gpu
        self.disable_background_downloads = disable_background_downloads
        self.prefer_ego_auto = prefer_ego_auto
        self._patchright_runner = patchright_runner
        self._sessions: dict[str, InteractSession] = {}
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._lock is None:
            self._loop = loop
            self._lock = asyncio.Lock()
        return self._lock

    def active_profile_dirs(self) -> set[Path]:
        return {
            session.profile_dir.expanduser().resolve()
            for session in self._sessions.values()
            if session.profile_dir is not None
        }

    async def _evict_oldest_if_full(self) -> None:
        await evict_oldest_session(self._sessions, self.max_sessions, self.ego_fetcher)

    async def interact(self, request: PageInteractRequest) -> PageInteractResult:
        lock = self._ensure_lock()
        async with lock:
            if request.url is not None:
                await validate_public_url(str(request.url))

            existing = (
                self._sessions.get(request.session_id) if request.session_id else None
            )
            if request.session_id and existing is None and request.url is None:
                raise LookupError(f"interact session not found: {request.session_id}")

            session_id = request.session_id or uuid4().hex[:16]
            backend = self._choose_backend(request, existing, prefer_ego_auto=self.prefer_ego_auto)
            action_dicts = [action.model_dump(mode="json") for action in request.actions]

            if (
                existing is None
                and (request.keep_session or request.handoff_to_user)
                and not request.close_session
            ):
                await self._evict_oldest_if_full()

            live_patchright: InteractSession | None = None
            try:
                backend, payload, live_patchright = await self._execute_backend(
                    request=request,
                    session_id=session_id,
                    existing=existing,
                    backend=backend,
                    action_dicts=action_dicts,
                )
            except UnsafeUrlError as error:
                await cleanup_unsafe_session(
                    sessions=self._sessions,
                    session_id=session_id,
                    existing=existing,
                    live_patchright=live_patchright,
                    ego_task_space_id=getattr(error, "ego_task_space_id", None),
                    ego_fetcher=self.ego_fetcher,
                )
                raise

            try:
                final_url = str(
                    payload.get("finalUrl")
                    or (str(request.url) if request.url else existing.last_url)
                )
                await validate_public_url(final_url)

                raw_html = str(payload.get("html") or "")
                fallback_text = str(payload.get("text") or "")
                from omnisearch.extractors.html import extract_html, extract_links

                text, html_meta = (
                    extract_html(raw_html, fallback_text)
                    if raw_html.strip()
                    else (fallback_text.strip(), {})
                )
                title = payload.get("title") or html_meta.get("title")
                handoff_required = bool(
                    request.handoff_to_user
                    or _looks_like_challenge_or_login(title, text, raw_html)
                )
                links = extract_links(raw_html, final_url) if raw_html.strip() else []
                document = AcquiredDocument(
                    url=request.url or final_url,
                    final_url=final_url,
                    content_type=payload.get("contentType") or "text/html",
                    acquisition_mode=f"interact_{backend}",
                    text=text,
                    metadata={
                        **html_meta,
                        "title": title,
                        "engine": f"interact_{backend}",
                        "session_id": session_id,
                        "links": links,
                    },
                )
                stored = (
                    self.documents.store(document)
                    if request.store_document and text
                    else None
                )

                await finalize_session_state(
                    sessions=self._sessions,
                    max_sessions=self.max_sessions,
                    ego_fetcher=self.ego_fetcher,
                    session_id=session_id,
                    backend=backend,
                    final_url=final_url,
                    payload=payload,
                    existing=existing,
                    live_patchright=live_patchright,
                    should_keep=(request.keep_session or handoff_required)
                    and not request.close_session,
                )
            except UnsafeUrlError:
                await cleanup_unsafe_session(
                    sessions=self._sessions,
                    session_id=session_id,
                    existing=existing,
                    live_patchright=live_patchright,
                    ego_task_space_id=(
                        payload.get("taskSpaceId") if backend == "ego" else None
                    ),
                    ego_fetcher=self.ego_fetcher,
                )
                raise
            except BaseException:
                await cleanup_failed_new_session(
                    sessions=self._sessions,
                    session_id=session_id,
                    existing=existing,
                    backend=backend,
                    payload=payload,
                    live_patchright=live_patchright,
                    ego_fetcher=self.ego_fetcher,
                )
                raise

            outputs = list(payload.get("actionOutputs") or [])
            return PageInteractResult(
                session_id=session_id,
                backend=backend,
                final_url=final_url,
                title=title,
                actions_executed=len(outputs),
                action_outputs=outputs,
                ego_task_space_id=payload.get("taskSpaceId"),
                handoff_required=handoff_required,
                document=document,
                stored=stored,
            )

    async def _execute_backend(
        self,
        *,
        request: PageInteractRequest,
        session_id: str,
        existing: InteractSession | None,
        backend: Literal["ego", "patchright"],
        action_dicts: list[dict[str, Any]],
    ) -> tuple[Literal["ego", "patchright"], dict[str, Any], InteractSession | None]:
        url = str(request.url) if request.url is not None else None
        keep_or_handoff = request.keep_session or request.handoff_to_user
        if backend == "ego":
            try:
                payload = await self.ego_fetcher.interact(
                    url=url,
                    actions=action_dicts,
                    ego_task_space_id=existing.ego_task_space_id if existing else None,
                    task_name=f"OmniSearch interact {session_id}",
                    timeout_ms=request.timeout_ms,
                    keep_session=keep_or_handoff,
                    close_session=request.close_session,
                    challenge_markers=_CHALLENGE_MARKERS,
                )
                return "ego", payload, None
            except EgoBrowserUnavailable:
                if (
                    request.backend == "ego"
                    or request.handoff_to_user
                    or (existing and existing.backend == "ego")
                ):
                    raise
                payload, live_patchright = await self._run_patchright(
                    session_id=session_id,
                    existing=existing,
                    url=url,
                    actions=action_dicts,
                    timeout_ms=request.timeout_ms,
                    keep_session=keep_or_handoff,
                    close_session=request.close_session,
                )
                return "patchright", payload, live_patchright

        payload, live_patchright = await self._run_patchright(
            session_id=session_id,
            existing=existing,
            url=url,
            actions=action_dicts,
            timeout_ms=request.timeout_ms,
            keep_session=keep_or_handoff,
            close_session=request.close_session,
        )
        return "patchright", payload, live_patchright

    @staticmethod
    def _choose_backend(
        request: PageInteractRequest,
        existing: InteractSession | None,
        *,
        prefer_ego_auto: bool = True,
    ) -> Literal["ego", "patchright"]:
        if existing is not None:
            if request.backend != "auto" and request.backend != existing.backend:
                raise ValueError(
                    f"session {existing.session_id} belongs to {existing.backend}, "
                    f"not {request.backend}"
                )
            return existing.backend
        if request.backend != "auto":
            return request.backend
        if request.handoff_to_user or prefer_ego_auto:
            return "ego"
        return "patchright"

    async def _run_patchright(
        self,
        *,
        session_id: str,
        existing: InteractSession | None,
        url: str | None,
        actions: list[dict[str, Any]],
        timeout_ms: int,
        keep_session: bool,
        close_session: bool,
    ) -> tuple[dict[str, Any], InteractSession]:
        if self._patchright_runner is not None:
            payload = await self._patchright_runner(
                session_id=session_id,
                url=url,
                actions=actions,
                timeout_ms=timeout_ms,
                keep_session=keep_session,
                close_session=close_session,
            )
            session = existing or InteractSession(
                session_id=session_id,
                backend="patchright",
                last_url=url or "",
            )
            return payload, session
        return await run_patchright_session(
            session_id=session_id, existing=existing, chrome_profile_root=self.chrome_profile_root,
            headless=self.headless, patchright_channel=self.patchright_channel, url=url,
            actions=actions, timeout_ms=timeout_ms, url_validator=validate_public_url,
            disable_gpu=self.disable_gpu,
            disable_background_downloads=self.disable_background_downloads,
        )

    async def close(self, session_id: str) -> bool:
        lock = self._ensure_lock()
        async with lock:
            session = self._sessions.pop(session_id, None)
            if session is None:
                return False
            await self._close_entry(session)
            return True

    async def aclose(self) -> None:
        lock = self._ensure_lock()
        async with lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            for session in sessions:
                await self._close_entry(session)

    async def _close_entry(self, session: InteractSession) -> None:
        await close_interact_entry(session, self.ego_fetcher)
