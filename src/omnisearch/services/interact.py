import asyncio
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import Field, HttpUrl, model_validator

from omnisearch.domain.models import StrictModel
from omnisearch.fetchers.ego import EgoBrowserFetcher, EgoBrowserUnavailable
from omnisearch.security import validate_public_url
from omnisearch.services.acquisition import AcquiredDocument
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
        "click",
        "fill",
        "press",
        "wait_selector",
        "wait_ms",
        "scroll",
        "evaluate_text",
    ]
    selector: str | None = Field(default=None, max_length=1000)
    value: str | None = Field(default=None, max_length=4000)
    timeout_ms: int = Field(default=10_000, ge=100, le=120_000)
    delta_y: int = Field(default=600, ge=-20_000, le=20_000)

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
    session_id: str | None = Field(default=None, min_length=1, max_length=120)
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


@dataclass
class _InteractSession:
    session_id: str
    backend: Literal["ego", "patchright"]
    last_url: str
    ego_task_space_id: int | None = None
    manager: Any = None
    context: Any = None
    page: Any = None


def _looks_like_challenge_or_login(title: str | None, text: str) -> bool:
    haystack = f"{title or ''}\n{text[:2000]}".lower()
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
        patchright_runner: Any | None = None,
    ) -> None:
        self.ego_fetcher = ego_fetcher
        self.documents = documents
        self.chrome_profile_root = Path(chrome_profile_root)
        self.headless = headless
        self.patchright_channel = patchright_channel
        self.max_sessions = max_sessions
        self._patchright_runner = patchright_runner
        self._sessions: dict[str, _InteractSession] = {}
        self._lock: asyncio.Lock | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _ensure_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._lock is None:
            self._loop = loop
            self._lock = asyncio.Lock()
        return self._lock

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
            backend = self._choose_backend(request, existing)
            action_dicts = [action.model_dump(mode="json") for action in request.actions]

            if backend == "ego":
                try:
                    payload = await self.ego_fetcher.interact(
                        url=str(request.url) if request.url is not None else None,
                        actions=action_dicts,
                        ego_task_space_id=existing.ego_task_space_id if existing else None,
                        task_name=f"OmniSearch interact {session_id}",
                        timeout_ms=request.timeout_ms,
                        keep_session=(request.keep_session or request.handoff_to_user),
                        close_session=request.close_session,
                    )
                except EgoBrowserUnavailable:
                    if request.backend == "ego" or request.handoff_to_user or (
                        existing and existing.backend == "ego"
                    ):
                        raise
                    backend = "patchright"
                    payload = await self._run_patchright(
                        session_id=session_id,
                        existing=existing,
                        url=str(request.url) if request.url is not None else None,
                        actions=action_dicts,
                        timeout_ms=request.timeout_ms,
                        keep_session=(request.keep_session or request.handoff_to_user),
                        close_session=request.close_session,
                    )
            else:
                payload = await self._run_patchright(
                    session_id=session_id,
                    existing=existing,
                    url=str(request.url) if request.url is not None else None,
                    actions=action_dicts,
                    timeout_ms=request.timeout_ms,
                    keep_session=(request.keep_session or request.handoff_to_user),
                    close_session=request.close_session,
                )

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
                request.handoff_to_user or _looks_like_challenge_or_login(title, text)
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

            should_keep = (request.keep_session or handoff_required) and not request.close_session
            if should_keep:
                if existing is None and len(self._sessions) >= self.max_sessions:
                    oldest_key = next(iter(self._sessions))
                    await self._close_entry(self._sessions.pop(oldest_key))
                if backend == "ego":
                    self._sessions[session_id] = _InteractSession(
                        session_id=session_id,
                        backend="ego",
                        last_url=final_url,
                        ego_task_space_id=payload.get("taskSpaceId"),
                    )
                else:
                    current = self._sessions.get(session_id)
                    if current is not None:
                        current.last_url = final_url
                    else:
                        self._sessions[session_id] = _InteractSession(
                            session_id=session_id,
                            backend="patchright",
                            last_url=final_url,
                        )
            else:
                popped = self._sessions.pop(session_id, None)
                if popped is not None:
                    await self._close_entry(popped)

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

    @staticmethod
    def _choose_backend(
        request: PageInteractRequest,
        existing: _InteractSession | None,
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
        return "ego"

    async def _run_patchright(
        self,
        *,
        session_id: str,
        existing: _InteractSession | None,
        url: str | None,
        actions: list[dict[str, Any]],
        timeout_ms: int,
        keep_session: bool,
        close_session: bool,
    ) -> dict[str, Any]:
        if self._patchright_runner is not None:
            return await self._patchright_runner(
                session_id=session_id,
                url=url,
                actions=actions,
                timeout_ms=timeout_ms,
                keep_session=keep_session,
                close_session=close_session,
            )

        from patchright.async_api import async_playwright

        session = existing
        if session is None or session.page is None:
            profile_dir = self.chrome_profile_root / "interact" / session_id
            profile_dir.mkdir(parents=True, exist_ok=True)
            manager = async_playwright()
            playwright = await manager.__aenter__()
            launch_args = (
                ["--disable-gpu", "--disable-software-rasterizer"] if self.headless else []
            )
            context = await playwright.chromium.launch_persistent_context(
                str(profile_dir),
                channel=self.patchright_channel,
                headless=self.headless,
                args=launch_args,
            )
            page = context.pages[0] if context.pages else await context.new_page()
            session = _InteractSession(
                session_id=session_id,
                backend="patchright",
                last_url=url or "",
                manager=manager,
                context=context,
                page=page,
            )
            self._sessions[session_id] = session

        page = session.page
        outputs: list[dict[str, Any]] = []
        try:
            if url is not None:
                await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            for idx, action in enumerate(actions):
                act_type = action["type"]
                act_timeout = int(action.get("timeout_ms") or 10_000)
                if act_type == "click":
                    await page.click(action["selector"], timeout=act_timeout)
                    outputs.append({"index": idx, "type": "click", "status": "ok"})
                elif act_type == "fill":
                    await page.fill(
                        action["selector"], action.get("value") or "", timeout=act_timeout
                    )
                    outputs.append({"index": idx, "type": "fill", "status": "ok"})
                elif act_type == "press":
                    if action.get("selector"):
                        await page.press(
                            action["selector"], action["value"], timeout=act_timeout
                        )
                    else:
                        await page.keyboard.press(action["value"])
                    outputs.append({"index": idx, "type": "press", "status": "ok"})
                elif act_type == "wait_selector":
                    await page.wait_for_selector(action["selector"], timeout=act_timeout)
                    outputs.append({"index": idx, "type": "wait_selector", "status": "ok"})
                elif act_type == "wait_ms":
                    await page.wait_for_timeout(act_timeout)
                    outputs.append({"index": idx, "type": "wait_ms", "status": "ok"})
                elif act_type == "scroll":
                    dy = int(action.get("delta_y") or 600)
                    await page.evaluate("(delta) => window.scrollBy(0, delta)", dy)
                    outputs.append({"index": idx, "type": "scroll", "status": "ok"})
                elif act_type == "evaluate_text":
                    extracted = await page.evaluate(
                        "(sel) => document.querySelector(sel)?.innerText ?? ''",
                        action["selector"],
                    )
                    outputs.append(
                        {
                            "index": idx,
                            "type": "evaluate_text",
                            "status": "ok",
                            "text": extracted,
                        }
                    )
            content = await page.evaluate(
                "() => ({"
                "finalUrl: location.href,"
                "title: document.title,"
                "contentType: document.contentType,"
                "html: document.documentElement?.outerHTML ?? '',"
                "text: (document.querySelector('main, article') ?? document.body)?.innerText ?? ''"
                "})"
            )
            return {**content, "actionOutputs": outputs}
        finally:
            if close_session or not keep_session:
                self._sessions.pop(session_id, None)
                await self._close_entry(session)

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

    async def _close_entry(self, session: _InteractSession) -> None:
        if session.backend == "ego" and session.ego_task_space_id is not None:
            with suppress(Exception):
                await self.ego_fetcher.interact(
                    url=None,
                    actions=[],
                    ego_task_space_id=session.ego_task_space_id,
                    keep_session=False,
                    close_session=True,
                )
        if session.context is not None:
            with suppress(Exception):
                await session.context.close()
        if session.manager is not None:
            with suppress(Exception):
                await session.manager.__aexit__(None, None, None)
