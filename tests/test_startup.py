import json
import subprocess
import sys


def test_mcp_contract_keeps_heavy_runtime_lazy() -> None:
    script = (
        "import sys; import omnisearch.apps.mcp.server; "
        "print('omnisearch.runtime' in sys.modules); "
        "print('omnisearch.workers.research_worker' in sys.modules); "
        "print('omnisearch.services.acquisition' in sys.modules)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stdout.splitlines() == ["False", "False", "False"]


def test_quality_package_keeps_benchmark_runner_lazy() -> None:
    script = (
        "import sys; import omnisearch.quality; "
        "print('omnisearch.quality.benchmark' in sys.modules)"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    assert completed.stdout.strip() == "False"


def test_cli_init_stays_lazy_without_loading_runtime(tmp_path) -> None:
    cursor_dir = tmp_path / ".cursor"
    cursor_dir.mkdir(parents=True)
    script = (
        "import json, pathlib, sys; "
        f"pathlib.Path.home = classmethod(lambda cls: pathlib.Path({str(tmp_path)!r})); "
        "from omnisearch.apps.cli import execute, parser; import asyncio; "
        "asyncio.run(execute(parser().parse_args(['init', '--client', 'cursor', '--dry-run']))); "
        "print('RUNTIME:' + str('omnisearch.runtime' in sys.modules))"
    )
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        capture_output=True,
        text=True,
    )
    lines = completed.stdout.strip().splitlines()
    assert lines[-1] == "RUNTIME:False"
    payload = json.loads("\n".join(lines[:-1]))
    assert payload["clients"][0]["status"] == "would_create"
