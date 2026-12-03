import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from omnisearch.fetchers.ego import EgoBrowserFetcher, EgoBrowserUnavailable
from omnisearch.security import UnsafeUrlError
from omnisearch.services.interact import (
    PageAction,
    PageInteractionService,
    PageInteractRequest,
)
from omnisearch.storage.database import Database
from omnisearch.storage.documents import DocumentRepository


def _setup_interact_db(tmp_path: Path) -> tuple[Database, DocumentRepository]:
    database = Database(f"sqlite:///{(tmp_path / 'interact.db').as_posix()}")
    database.create_schema()
    return database, DocumentRepository(database)


@pytest.mark.asyncio
async def test_ego_interact_keeps_session_and_closes_cleanly(
    tmp_path: Path, monkeypatch
) -> None:
    async def allow(_url: str) -> None:
        return None

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", allow)
    database, docs = _setup_interact_db(tmp_path)
    calls: list[str] = []

    async def runner(args):
        script_uri = args[3].removeprefix("await import(").rstrip(")")
        script_path = Path(json.loads(script_uri).removeprefix("file:///"))
        calls.append(script_path.read_text(encoding="utf-8"))
        marker = EgoBrowserFetcher._result_marker
        payload = {
            "taskSpaceId": 88,
            "finalUrl": "https://example.com/search?q=audio",
            "title": "Search Results",
            "contentType": "text/html",
            "html": (
                "<html><body><main><h1>Search Results</h1>"
                "<p>Detailed matched results for audio watermarking.</p></main></body></html>"
            ),
            "text": "Search Results\nDetailed matched results for audio watermarking.",
            "actionOutputs": [
                {"index": 0, "type": "fill", "status": "ok"},
                {"index": 1, "type": "click", "status": "ok"},
            ],
        }
        return 0, "", marker + json.dumps(payload)

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=runner)
    service = PageInteractionService(ego, docs, tmp_path / "profiles")
    try:
        first = await service.interact(
            PageInteractRequest(
                url="https://example.com",
                actions=[
                    PageAction(type="fill", selector="input[name=q]", value="audio"),
                    PageAction(type="click", selector="button[type=submit]"),
                ],
                keep_session=True,
            )
        )
        assert first.backend == "ego"
        assert first.ego_task_space_id == 88
        assert first.actions_executed == 2
        assert first.stored is not None
        assert first.handoff_required is False
        assert "task.finish" not in calls[0]

        second = await service.interact(
            PageInteractRequest(
                session_id=first.session_id,
                actions=[PageAction(type="scroll", delta_y=400)],
                close_session=True,
            )
        )
        assert second.session_id == first.session_id
        assert "const SPACE_ID = 88;" in calls[1]
        assert "await task.finish({ keep: [] });" in calls[1]
        assert await service.close(first.session_id) is False
    finally:
        await service.aclose()
        database.engine.dispose()


@pytest.mark.asyncio
async def test_auto_falls_back_to_patchright_and_respects_handoff_rules(
    tmp_path: Path, monkeypatch
) -> None:
    async def check_url(url: str) -> None:
        if (urlsplit(url).hostname or "") == "127.0.0.1":
            raise UnsafeUrlError("private address")

    monkeypatch.setattr("omnisearch.services.interact.validate_public_url", check_url)
    database, docs = _setup_interact_db(tmp_path)

    async def broken_ego(_args):
        return 1, "", "ego-browser offline"

    async def fake_patchright(**kwargs):
        return {
            "finalUrl": kwargs["url"] or "https://example.com/portal",
            "title": "Verify you are human",
            "contentType": "text/html",
            "html": "<html><body><p>Please verify you are human (cf-turnstile).</p></body></html>",
            "text": "Please verify you are human",
            "actionOutputs": [{"index": 0, "type": "wait_ms", "status": "ok"}],
        }

    ego = EgoBrowserFetcher(tmp_path / "ego-scripts", runner=broken_ego)
    service = PageInteractionService(
        ego,
        docs,
        tmp_path / "profiles",
        patchright_runner=fake_patchright,
    )
    try:
        with pytest.raises(UnsafeUrlError):
            await service.interact(PageInteractRequest(url="http://127.0.0.1:8000"))

        with pytest.raises(EgoBrowserUnavailable):
            await service.interact(
                PageInteractRequest(
                    url="https://example.com/login",
                    handoff_to_user=True,
                )
            )

        res = await service.interact(
            PageInteractRequest(
                url="https://example.com/portal",
                actions=[PageAction(type="wait_ms", timeout_ms=200)],
                keep_session=False,
            )
        )
        assert res.backend == "patchright"
        assert res.handoff_required is True
        assert await service.close(res.session_id) is True

        with pytest.raises(LookupError, match="interact session not found"):
            await service.interact(PageInteractRequest(session_id="missing-id"))
    finally:
        await service.aclose()
        database.engine.dispose()


def test_action_validation_rejects_incomplete_actions() -> None:
    with pytest.raises(ValueError, match="requires selector"):
        PageAction(type="click")
    with pytest.raises(ValueError, match="requires selector and value"):
        PageAction(type="fill", selector="#q")
    with pytest.raises(ValueError, match="requires key value"):
        PageAction(type="press")
