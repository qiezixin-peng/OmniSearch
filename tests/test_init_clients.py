import json
import tomllib
from pathlib import Path

import pytest

from omnisearch.apps.cli import execute, parser
from omnisearch.apps.init_clients import init_mcp_clients


def test_init_detects_backs_up_and_preserves_json_and_toml_configs(tmp_path: Path) -> None:
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"
    (home / ".claude").mkdir(parents=True)
    claude_cfg = home / ".claude.json"
    claude_cfg.write_text(
        json.dumps({"mcpServers": {"other-tool": {"command": "other"}}}),
        encoding="utf-8",
    )

    cursor_dir = home / ".cursor"
    cursor_dir.mkdir(parents=True)

    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(
        'model = "gpt-5"\n\n[mcp_servers.existing]\ncommand = "demo"\n',
        encoding="utf-8",
    )

    dry = init_mcp_clients(
        dry_run=True,
        home_dir=home,
        appdata_dir=appdata,
        platform_name="win32",
        mcp_command=r"C:\OmniSearch\.venv\Scripts\omnisearch-mcp.exe",
    )
    assert {item["client"]: item["status"] for item in dry} == {
        "claude_code": "would_update",
        "cursor": "would_create",
        "codex": "would_update",
    }
    assert not list(home.glob("*.bak.*"))
    assert not (cursor_dir / "mcp.json").exists()

    applied = init_mcp_clients(
        dry_run=False,
        home_dir=home,
        appdata_dir=appdata,
        platform_name="win32",
        mcp_command=r"C:\OmniSearch\.venv\Scripts\omnisearch-mcp.exe",
    )
    statuses = {item["client"]: item for item in applied}
    assert statuses["claude_code"]["status"] == "updated"
    assert Path(statuses["claude_code"]["backup_path"]).is_file()
    assert statuses["cursor"]["status"] == "created"
    assert statuses["cursor"]["backup_path"] is None
    assert statuses["codex"]["status"] == "updated"
    assert Path(statuses["codex"]["backup_path"]).is_file()

    updated_claude = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert updated_claude["mcpServers"]["other-tool"] == {"command": "other"}
    assert updated_claude["mcpServers"]["omnisearch"] == {
        "command": r"C:\OmniSearch\.venv\Scripts\omnisearch-mcp.exe",
        "args": ["--transport", "stdio"],
    }

    updated_cursor = json.loads((cursor_dir / "mcp.json").read_text(encoding="utf-8"))
    assert "omnisearch" in updated_cursor["mcpServers"]

    parsed_codex = tomllib.loads(codex_cfg.read_text(encoding="utf-8"))
    assert parsed_codex["model"] == "gpt-5"
    assert parsed_codex["mcp_servers"]["existing"] == {"command": "demo"}
    assert parsed_codex["mcp_servers"]["omnisearch"] == {
        "command": r"C:\OmniSearch\.venv\Scripts\omnisearch-mcp.exe",
        "args": ["--transport", "stdio"],
    }


def test_init_supports_http_transport_and_explicit_client_update(tmp_path: Path) -> None:
    home = tmp_path / "home"
    appdata = tmp_path / "appdata"

    first = init_mcp_clients(
        clients=["codex", "gemini_cli"],
        transport="http",
        http_url="http://127.0.0.1:18010/mcp",
        home_dir=home,
        appdata_dir=appdata,
        platform_name="linux",
    )
    assert [item["status"] for item in first] == ["created", "created"]

    codex_cfg = home / ".codex" / "config.toml"
    gemini_cfg = home / ".gemini" / "settings.json"
    assert tomllib.loads(codex_cfg.read_text(encoding="utf-8"))["mcp_servers"]["omnisearch"] == {
        "url": "http://127.0.0.1:18010/mcp"
    }
    assert json.loads(gemini_cfg.read_text(encoding="utf-8"))["mcpServers"]["omnisearch"] == {
        "url": "http://127.0.0.1:18010/mcp"
    }


@pytest.mark.asyncio
async def test_cli_init_command_runs_without_building_runtime(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    home = tmp_path / "cli_home"
    (home / ".cursor").mkdir(parents=True)
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    monkeypatch.setattr(
        "omnisearch.apps.cli.build_runtime",
        lambda: (_ for _ in ()).throw(AssertionError("init must not build runtime")),
    )
    args = parser().parse_args(["init", "--client", "cursor", "--dry-run"])
    await execute(args)
    out = json.loads(capsys.readouterr().out)
    assert out["clients"][0]["client"] == "cursor"
    assert out["clients"][0]["status"] == "would_create"


def test_toml_upsert_preserves_array_of_tables_quoted_headers_and_unicode(tmp_path: Path) -> None:
    home = tmp_path / "unicode_home"
    codex_dir = home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_cfg = codex_dir / "config.toml"
    codex_cfg.write_text(
        'model = "gpt-5"\n\n'
        '[mcp_servers."omnisearch"] # quoted section\n'
        'command = "old"\n\n'
        "[[projects]]\n"
        'path = "D:/work/repo-a"\n'
        "[[projects]]\n"
        'path = "D:/work/repo-b"\n',
        encoding="utf-8",
    )

    unicode_cmd = "D:\\三喜\\Agent项目\\OmniSearch\\.venv\\Scripts\\omnisearch-mcp.exe"
    init_mcp_clients(
        clients=["codex"],
        mcp_command=unicode_cmd,
        home_dir=home,
        appdata_dir=tmp_path / "appdata",
        platform_name="win32",
    )

    raw = codex_cfg.read_text(encoding="utf-8")
    assert "三喜" in raw
    assert "\\u4e09" not in raw.lower()
    parsed = tomllib.loads(raw)
    assert parsed["mcp_servers"]["omnisearch"]["command"] == unicode_cmd
    assert parsed["projects"] == [
        {"path": "D:/work/repo-a"},
        {"path": "D:/work/repo-b"},
    ]
