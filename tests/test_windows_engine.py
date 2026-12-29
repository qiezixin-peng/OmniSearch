from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest


def test_windows_lite_engine_switch(tmp_path: Path) -> None:
    shell = shutil.which("powershell.exe") or shutil.which("pwsh")
    if not shell:
        pytest.skip("requires PowerShell")
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "bin").mkdir()
    for binary in ("omnisearchd.exe", "omnisearch-core.exe"):
        (tmp_path / "bin" / binary).touch()
    shutil.copy(root / "scripts" / "windows-engine.ps1", tmp_path)
    # Stub all external services. Never connect to a developer's live ports.
    script = r"""
$ErrorActionPreference = 'Stop'
$ProjectRoot = $PWD.Path
$Python = Join-Path $ProjectRoot 'python.exe'
$Mode = 'Lite'
. ./windows-engine.ps1
function Get-ServiceDefinitions { return @{Name=(Get-RuntimeEngine)} }
function Get-ManagedProcess { return $null }
function Stop-OwnedLiteProcess {}
function Assert-LitePortsFree {}
function Ensure-Services {
    if ($Fail -and (Get-RuntimeEngine) -eq 'RustGo') { throw 'simulated failure' }
}
if ((Get-RuntimeEngine) -ne 'Python') { throw 'default' }
try { Set-LiteEngine RustGo; throw 'missing file accepted' }
catch { if ("$_" -notlike 'Missing *') { throw } }
New-Item -ItemType File $Python | Out-Null
$Fail = $true
try { Set-LiteEngine RustGo; throw 'expected failure' }
catch { if ("$_" -ne 'simulated failure') { throw } }
if ((Get-RuntimeEngine) -ne 'Python') { throw 'automatic recovery' }
$Fail = $false
Set-LiteEngine RustGo
if ((Get-RuntimeEngine) -ne 'RustGo') { throw 'selection' }
Set-LiteEngine Python
if ((Get-RuntimeEngine) -ne 'Python') { throw 'rollback' }
"""
    subprocess.run([shell, "-NoProfile", "-Command", script], cwd=tmp_path, check=True, timeout=30)


def test_python_accepts_shared_daemon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnisearch.config import Settings

    monkeypatch.delenv("OMNISEARCH_SIDECAR_PORT", raising=False)
    example = Path(__file__).resolve().parents[1] / ".env.example"
    assert Settings(_env_file=example).sidecar_port == 18020
