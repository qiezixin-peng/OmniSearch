import asyncio
import json

import pytest

from omnisearch.apps.worker import _write_heartbeat, serve


def test_worker_heartbeat_is_atomic_and_identifies_process(tmp_path) -> None:
    heartbeat = tmp_path / "worker.heartbeat.json"

    _write_heartbeat(heartbeat)

    payload = json.loads(heartbeat.read_text(encoding="utf-8"))
    assert payload["pid"] > 0
    assert payload["host"]
    assert payload["timestamp"] > 0
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_worker_serve_awaits_runtime_aclose_on_cancellation(
    monkeypatch, tmp_path
) -> None:
    closed_sync = False
    closed_async = False

    class FakeRuntime:
        jobs = object()
        research = object()
        repository = object()

        def close(self) -> None:
            nonlocal closed_sync
            closed_sync = True

        async def aclose(self) -> None:
            nonlocal closed_async
            closed_async = True

    class FakeWorker:
        def __init__(self, *_args, **_kwargs) -> None:
            pass

        async def run_once(self) -> bool:
            return False

    monkeypatch.setattr("omnisearch.apps.worker.build_runtime", lambda: FakeRuntime())
    monkeypatch.setattr("omnisearch.apps.worker.ResearchWorker", FakeWorker)

    task = asyncio.create_task(serve(0.01, tmp_path / "worker.heartbeat.json"))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert closed_async is True
    assert closed_sync is False
