import json
import os
import re
import sys
import tomllib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

SUPPORTED_CLIENTS = (
    "claude_code",
    "claude_desktop",
    "cursor",
    "windsurf",
    "gemini_cli",
    "codex",
)
def _parse_toml_section_header(line: str) -> tuple[bool, list[str] | None]:
    """Identify TOML [table] and [[array]] headers and extract table key paths."""
    stripped = line.strip()
    if not stripped.startswith("["):
        return False, None
    try:
        parsed = tomllib.loads(stripped)
    except tomllib.TOMLDecodeError:
        return False, None
    path: list[str] = []
    node: Any = parsed
    while isinstance(node, dict) and len(node) == 1:
        key, value = next(iter(node.items()))
        path.append(key)
        if isinstance(value, dict):
            if not value:
                return True, path
            node = value
            continue
        if isinstance(value, list) and len(value) == 1 and value == [{}]:
            return True, None
        return False, None
    return False, None


@dataclass(frozen=True)
class ClientTarget:
    client: str
    config_path: Path
    detect_dir: Path
    kind: Literal["json", "toml"]


def resolve_mcp_command(explicit_command: str | None = None) -> str:
    """Resolve the omnisearch-mcp executable sibling to the active Python interpreter."""
    if explicit_command and explicit_command.strip():
        return explicit_command.strip()
    scripts_dir = Path(sys.executable).resolve().parent
    candidate_name = "omnisearch-mcp.exe" if os.name == "nt" else "omnisearch-mcp"
    candidate = scripts_dir / candidate_name
    if candidate.is_file():
        return str(candidate)
    return "omnisearch-mcp"


def resolve_client_targets(
    *,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
    platform_name: str | None = None,
) -> dict[str, ClientTarget]:
    """Return known MCP client configuration locations for the current OS."""
    home = Path(home_dir) if home_dir is not None else Path.home()
    plat = platform_name or sys.platform
    if plat.startswith("win"):
        appdata = (
            Path(appdata_dir)
            if appdata_dir is not None
            else Path(os.environ.get("APPDATA", home / "AppData" / "Roaming"))
        )
        claude_desktop_cfg = appdata / "Claude" / "claude_desktop_config.json"
    elif plat == "darwin":
        claude_desktop_cfg = (
            home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
        )
    else:
        claude_desktop_cfg = home / ".config" / "Claude" / "claude_desktop_config.json"

    return {
        "claude_code": ClientTarget(
            client="claude_code",
            config_path=home / ".claude.json",
            detect_dir=home / ".claude",
            kind="json",
        ),
        "claude_desktop": ClientTarget(
            client="claude_desktop",
            config_path=claude_desktop_cfg,
            detect_dir=claude_desktop_cfg.parent,
            kind="json",
        ),
        "cursor": ClientTarget(
            client="cursor",
            config_path=home / ".cursor" / "mcp.json",
            detect_dir=home / ".cursor",
            kind="json",
        ),
        "windsurf": ClientTarget(
            client="windsurf",
            config_path=home / ".codeium" / "windsurf" / "mcp_config.json",
            detect_dir=home / ".codeium" / "windsurf",
            kind="json",
        ),
        "gemini_cli": ClientTarget(
            client="gemini_cli",
            config_path=home / ".gemini" / "settings.json",
            detect_dir=home / ".gemini",
            kind="json",
        ),
        "codex": ClientTarget(
            client="codex",
            config_path=home / ".codex" / "config.toml",
            detect_dir=home / ".codex",
            kind="toml",
        ),
    }


def _backup_file(path: Path, timestamp: str) -> Path:
    backup = path.with_name(f"{path.name}.omnisearch.bak.{timestamp}")
    backup.write_bytes(path.read_bytes())
    return backup


def _upsert_json_config(
    raw_text: str | None,
    *,
    server_name: str,
    entry: dict[str, Any],
) -> str:
    if raw_text and raw_text.strip():
        data = json.loads(raw_text)
        if not isinstance(data, dict):
            raise ValueError("existing MCP JSON config root must be an object")
    else:
        data = {}
    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError("existing mcpServers entry must be a JSON object")
    servers[server_name] = entry
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"


def _upsert_toml_config(
    raw_text: str | None,
    *,
    server_name: str,
    transport: Literal["stdio", "http"],
    command: str,
    http_url: str,
) -> str:
    if raw_text and raw_text.strip():
        tomllib.loads(raw_text)
    section_key = (
        server_name
        if re.fullmatch(r"[A-Za-z0-9_-]+", server_name)
        else json.dumps(server_name, ensure_ascii=False)
    )
    target_header = f"mcp_servers.{section_key}"
    if transport == "stdio":
        section_lines = [
            f"[{target_header}]",
            f"command = {json.dumps(command, ensure_ascii=False)}",
            'args = ["--transport", "stdio"]',
        ]
    else:
        section_lines = [
            f"[{target_header}]",
            f"url = {json.dumps(http_url, ensure_ascii=False)}",
        ]

    lines = (raw_text or "").splitlines()
    out: list[str] = []
    idx = 0
    replaced = False
    while idx < len(lines):
        is_header, key_path = _parse_toml_section_header(lines[idx])
        if is_header and key_path == ["mcp_servers", server_name]:
            replaced = True
            out.extend(section_lines)
            idx += 1
            while idx < len(lines) and not _parse_toml_section_header(lines[idx])[0]:
                idx += 1
            if idx < len(lines) and out and out[-1].strip():
                out.append("")
            continue
        out.append(lines[idx])
        idx += 1

    if not replaced:
        if out and out[-1].strip():
            out.append("")
        out.extend(section_lines)

    rendered = "\n".join(out).rstrip() + "\n"
    tomllib.loads(rendered)
    return rendered


def init_mcp_clients(
    *,
    clients: list[str] | None = None,
    transport: Literal["stdio", "http"] = "stdio",
    server_name: str = "omnisearch",
    http_url: str = "http://127.0.0.1:8010/mcp",
    mcp_command: str | None = None,
    dry_run: bool = False,
    home_dir: Path | None = None,
    appdata_dir: Path | None = None,
    platform_name: str | None = None,
) -> list[dict[str, Any]]:
    """Detect or target AI agent configs, back up existing files, and register OmniSearch MCP."""
    targets = resolve_client_targets(
        home_dir=home_dir,
        appdata_dir=appdata_dir,
        platform_name=platform_name,
    )
    if clients:
        unknown = [name for name in clients if name not in targets]
        if unknown:
            raise ValueError(f"unsupported client(s): {', '.join(unknown)}")
        selected_names = list(dict.fromkeys(clients))
    else:
        selected_names = [
            name
            for name, target in targets.items()
            if target.config_path.is_file() or target.detect_dir.is_dir()
        ]

    resolved_command = resolve_mcp_command(mcp_command)
    json_entry: dict[str, Any] = (
        {"command": resolved_command, "args": ["--transport", "stdio"]}
        if transport == "stdio"
        else {"url": http_url}
    )
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    results: list[dict[str, Any]] = []

    for name in selected_names:
        target = targets[name]
        existed = target.config_path.is_file()
        existing_text = target.config_path.read_text(encoding="utf-8") if existed else None

        if target.kind == "json":
            updated_text = _upsert_json_config(
                existing_text,
                server_name=server_name,
                entry=json_entry,
            )
        else:
            updated_text = _upsert_toml_config(
                existing_text,
                server_name=server_name,
                transport=transport,
                command=resolved_command,
                http_url=http_url,
            )

        backup_path: str | None = None
        if dry_run:
            status = "would_update" if existed else "would_create"
        else:
            if existed:
                backup_path = str(_backup_file(target.config_path, timestamp))
            target.config_path.parent.mkdir(parents=True, exist_ok=True)
            target.config_path.write_text(updated_text, encoding="utf-8")
            status = "updated" if existed else "created"

        results.append(
            {
                "client": name,
                "config_path": str(target.config_path),
                "status": status,
                "backup_path": backup_path,
                "transport": transport,
                "server_name": server_name,
            }
        )
    return results
