import json
import os
import subprocess

import pytest

from omnisearch.fetchers import EgoBrowserFetcher, FetchMode, FetchRequest
from omnisearch.fetchers.ego import _subprocess_options


def test_ego_bridge_process_is_hidden_on_windows() -> None:
    options = _subprocess_options()
    if os.name == "nt":
        assert options["creationflags"] == subprocess.CREATE_NO_WINDOW
    else:
        assert "creationflags" not in options


@pytest.mark.asyncio
async def test_ego_bridge_uses_documented_taskspace_protocol(tmp_path) -> None:
    captured = {}

    async def runner(args):
        captured["args"] = args
        marker = EgoBrowserFetcher._result_marker
        payload = {
            "taskSpaceId": 42,
            "finalUrl": "https://example.com/result",
            "title": "Result",
            "contentType": "text/html",
            "html": "<p>Evidence</p>",
            "text": "Evidence",
        }
        return 0, marker + json.dumps(payload), ""

    fetcher = EgoBrowserFetcher(tmp_path, runner=runner)
    document = await fetcher.fetch(
        FetchRequest(
            url="https://example.com",
            mode=FetchMode.EGO_BROWSER,
            ego_task_space_id=42,
        )
    )
    assert document.markdown == "Evidence"
    assert document.metadata["task_space_id"] == 42
    assert captured["args"][:3] == ["ego-browser", "nodejs", "-e"]
    assert not list(tmp_path.glob("*.mjs"))


@pytest.mark.asyncio
async def test_ego_bridge_rejects_other_modes(tmp_path) -> None:
    fetcher = EgoBrowserFetcher(tmp_path)
    with pytest.raises(ValueError, match="only accepts"):
        await fetcher.fetch(FetchRequest(url="https://example.com"))


@pytest.mark.asyncio
async def test_ego_bridge_accepts_windows_stderr_console_output(tmp_path) -> None:
    async def runner(args):
        marker = EgoBrowserFetcher._result_marker
        payload = {
            "taskSpaceId": 7,
            "finalUrl": "https://example.com",
            "text": "from stderr",
        }
        return 0, "", marker + json.dumps(payload)

    document = await EgoBrowserFetcher(tmp_path, runner=runner).fetch(
        FetchRequest(url="https://example.com", mode=FetchMode.EGO_BROWSER)
    )
    assert document.markdown == "from stderr"


def test_ego_scripts_use_v2_taskspace_api_and_valid_esm_syntax(tmp_path) -> None:
    import shutil

    from omnisearch.fetchers.ego_scripts import render_fetch_script

    fetcher = EgoBrowserFetcher(tmp_path)
    fetch_script = render_fetch_script(
        FetchRequest(url="https://example.com", mode=FetchMode.EGO_BROWSER),
        result_marker=fetcher._result_marker,
    )
    existing_fetch_script = render_fetch_script(
        FetchRequest(url="https://example.com", mode=FetchMode.EGO_BROWSER, ego_task_space_id=12),
        result_marker=fetcher._result_marker,
    )
    interact_script = fetcher._render_interact_script(
        url="https://example.com",
        actions=[],
        ego_task_space_id=12,
        task_name="t",
        timeout_ms=5_000,
        keep_session=True,
        close_session=False,
    )
    for script in (fetch_script, existing_fetch_script, interact_script):
        assert "createTaskSpace" in script
        assert "useTaskSpace" in script
        assert "EGO_TASK_SPACE_NAME_IN_USE" in script
    if node_bin := shutil.which("node"):
        for idx, script in enumerate((fetch_script, interact_script)):
            mjs = tmp_path / f"check_{idx}.mjs"
            mjs.write_text(script, encoding="utf-8")
            proc = subprocess.run([node_bin, "--check", str(mjs)], check=False, capture_output=True)
            assert proc.returncode == 0, proc.stderr.decode()
