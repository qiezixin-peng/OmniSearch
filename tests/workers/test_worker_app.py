import asyncio
import json
import logging

import pytest

from omnisearch import observability
from omnisearch.apps.worker import _write_heartbeat, serve


def test_worker_heartbeat_is_atomic_and_identifies_process(tmp_path, monkeypatch) -> None:
    heartbeat = tmp_path / "worker.heartbeat.json"

    _write_heartbeat(heartbeat)

    payload = json.loads(heartbeat.read_text(encoding="utf-8"))
    assert payload["pid"] > 0
    assert payload["host"]
    assert payload["timestamp"] > 0
    assert list(tmp_path.glob("*.tmp")) == []

    monkeypatch.setattr(
        "omnisearch.apps.worker.os.replace",
        lambda _src, _dst: (_ for _ in ()).throw(OSError("replace failed")),
    )
    with pytest.raises(OSError, match="replace failed"):
        _write_heartbeat(heartbeat)
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_worker_serve_awaits_runtime_aclose_and_cleans_temp_files(
    monkeypatch, tmp_path
) -> None:
    closed_sync = False
    closed_async = False
    heartbeat = tmp_path / "worker.heartbeat.json"
    stale_tmp = tmp_path / "worker.heartbeat.json.99999.tmp"
    stale_tmp.write_text("stale", encoding="utf-8")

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

    task = asyncio.create_task(serve(0.01, heartbeat))
    await asyncio.sleep(0.03)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert closed_async is True
    assert closed_sync is False
    assert not heartbeat.exists()
    assert not stale_tmp.exists()


def test_configure_observability_mutes_noisy_loggers_and_attaches_filters() -> None:
    observability.configure_observability()
    observability.configure_observability()

    for logger_name in (
        "httpx",
        "httpcore",
        "trafilatura",
        "trafilatura.core",
        "trafilatura.utils",
        "urllib3",
    ):
        assert logging.getLogger(logger_name).level == logging.WARNING

    scrapling_logger = logging.getLogger("scrapling")
    assert scrapling_logger.level == logging.WARNING
    assert scrapling_logger.propagate is False

    uvicorn_access = logging.getLogger("uvicorn.access")
    oauth_filters = [
        f
        for f in uvicorn_access.filters
        if isinstance(f, observability._OAuthWellKnownAccessFilter)
    ]
    assert len(oauth_filters) == 1
    assert not uvicorn_access.filter(
        logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '127.0.0.1 - "GET /.well-known/oauth-protected-resource HTTP/1.1" 404',
            (),
            None,
        )
    )
    assert uvicorn_access.filter(
        logging.LogRecord(
            "uvicorn.access",
            logging.INFO,
            "",
            0,
            '127.0.0.1 - "POST /mcp HTTP/1.1" 200',
            (),
            None,
        )
    )

    asyncio_logger = logging.getLogger("asyncio")
    proactor_filters = [
        f
        for f in asyncio_logger.filters
        if isinstance(f, observability._ProactorDisconnectNoiseFilter)
    ]
    assert len(proactor_filters) == 1
    assert not asyncio_logger.filter(
        logging.LogRecord(
            "asyncio",
            logging.ERROR,
            "",
            0,
            "Exception in callback _ProactorBasePipeTransport._call_connection_lost()",
            (),
            (ConnectionResetError, ConnectionResetError(10054, "WinError 10054"), None),
        )
    )
    assert asyncio_logger.filter(
        logging.LogRecord(
            "asyncio",
            logging.ERROR,
            "",
            0,
            "Exception in callback some_other_task()",
            (),
            (RuntimeError, RuntimeError("real bug"), None),
        )
    )
