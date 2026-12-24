param(
    [ValidateSet("Start", "Ensure", "Stop", "Status")]
    [string]$Action = "Status",
    [int]$ApiPort = 18000,
    [int]$McpPort = 18010,
    [ValidateSet("lite", "full")]
    [string]$McpProfile = "lite",
    [switch]$Quiet
)

$ErrorActionPreference = "Stop"
$ProjectRoot = Split-Path -Parent (Split-Path -Parent $PSCommandPath)
$DaemonExe = Join-Path $ProjectRoot "bin\omnisearchd.exe"
$RustCoreExe = Join-Path $ProjectRoot "bin\omnisearch-core.exe"
$EnvFile = Join-Path $ProjectRoot ".env"

function Get-DotEnvValue([string]$Key) {
    $Inherited = [Environment]::GetEnvironmentVariable($Key, "Process")
    if ($null -ne $Inherited) { return $Inherited }
    if (-not (Test-Path -LiteralPath $EnvFile)) { return $null }
    $Value = $null
    foreach ($Line in (Get-Content -LiteralPath $EnvFile -Encoding utf8)) {
        if ($Line.Trim() -cmatch ('^(?:export )?\s*' + [Regex]::Escape($Key) + '\s*=(.*)$')) {
            $Value = $Matches[1].Trim()
            if ($Value -match '^([\x22\x27])(.*)\1$') { $Value = $Matches[2] }
        }
    }
    return $Value
}

function Resolve-ProjectAnchoredPath([string]$RawPath) {
    $Expanded = [Environment]::ExpandEnvironmentVariables($RawPath.Trim())
    if (-not [IO.Path]::IsPathRooted($Expanded)) {
        $Expanded = Join-Path $ProjectRoot $Expanded
    }
    return [IO.Path]::GetFullPath($Expanded).TrimEnd('\', '/')
}

function Test-PathInsideRoot([string]$Candidate, [string]$Root) {
    $NormCandidate = [IO.Path]::GetFullPath($Candidate).TrimEnd('\', '/')
    $NormRoot = [IO.Path]::GetFullPath($Root).TrimEnd('\', '/')
    if ([string]::Equals($NormCandidate, $NormRoot, [StringComparison]::OrdinalIgnoreCase)) {
        return $true
    }
    return $NormCandidate.StartsWith(($NormRoot + "\"), [StringComparison]::OrdinalIgnoreCase)
}

# Hard production isolation guardrails (ASCII codepoint escapes for PowerShell 5.1 safety).
$ProductionRoot = [IO.Path]::GetFullPath(
    "D:\" + [char]0x4E09 + [char]0x559C + "\Agent" + [char]0x9879 + [char]0x76EE + "\OmniSearch"
).TrimEnd('\', '/')
$ProductionRuntimeRoot = [IO.Path]::GetFullPath(
    "D:\" + [char]0x4E09 + [char]0x559C + "\" +
    [char]0x4E34 + [char]0x65F6 + [char]0x6587 + [char]0x4EF6 + "\OmniSearch" +
    [char]0x8FD0 + [char]0x884C
).TrimEnd('\', '/')

function Assert-NotProductionPath([string]$Label, [string]$CandidatePath) {
    $Cursor = [IO.Path]::GetFullPath($CandidatePath)
    while ($Cursor) {
        if ((Test-Path -LiteralPath $Cursor) -and
            ((Get-Item -LiteralPath $Cursor -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Refusing staging path through reparse point: $Label"
        }
        $Cursor = [IO.Path]::GetDirectoryName($Cursor)
    }
    if ((Test-PathInsideRoot $CandidatePath $ProductionRoot) -or
        (Test-PathInsideRoot $CandidatePath $ProductionRuntimeRoot)) {
        throw "Refusing to run staging Rust+Go daemon with $Label inside Production path: $CandidatePath"
    }
}

$NormalizedProjectRoot = [IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\', '/')
$RuntimeRootRaw = Get-DotEnvValue "OMNISEARCH_RUNTIME_DIR"
if ([string]::IsNullOrWhiteSpace($RuntimeRootRaw)) {
    $NormalizedRuntimeRoot = Resolve-ProjectAnchoredPath ".runtime"
} else {
    $NormalizedRuntimeRoot = Resolve-ProjectAnchoredPath $RuntimeRootRaw
}

Assert-NotProductionPath "ProjectRoot" $NormalizedProjectRoot
Assert-NotProductionPath "OMNISEARCH_RUNTIME_DIR" $NormalizedRuntimeRoot

foreach ($PathKey in @("OMNISEARCH_OBJECT_STORE_PATH", "OMNISEARCH_CHROME_USER_DATA_DIR", "OMNISEARCH_EGO_SCRIPT_DIR")) {
    $PathVal = Get-DotEnvValue $PathKey
    if (-not [string]::IsNullOrWhiteSpace($PathVal)) {
        Assert-NotProductionPath $PathKey (Resolve-ProjectAnchoredPath $PathVal)
    }
}

$DatabaseUrl = Get-DotEnvValue "OMNISEARCH_DATABASE_URL"
if (-not [string]::IsNullOrWhiteSpace($DatabaseUrl) -and
    ($DatabaseUrl -match '^sqlite(?:\+[^:]+)?:///(.+)$')) {
    $DbRawPath = ($Matches[1] -split '\?', 2)[0]
    if ($DbRawPath -match '^/([A-Za-z]:[/\\].*)$') {
        $DbRawPath = $Matches[1]
    }
    if (-not [string]::IsNullOrWhiteSpace($DbRawPath) -and ($DbRawPath -ne ":memory:")) {
        Assert-NotProductionPath "OMNISEARCH_DATABASE_URL" (Resolve-ProjectAnchoredPath ($DbRawPath -replace '/', '\'))
    }
}

if ($DatabaseUrl -and $DatabaseUrl -notmatch '^sqlite(?:\+pysqlite)?:///') {
    throw "Staging requires an isolated SQLite database"
}
if (Get-DotEnvValue "OMNISEARCH_SIDECAR_URL") { throw "Staging requires its own sidecar" }
$ForbiddenPorts = @(8000, 8010, 1200, 17897, 19097, 17997, 19197, 18020)
if (($ApiPort -le 0) -or ($McpPort -le 0) -or ($ApiPort -eq $McpPort) -or
    ($ForbiddenPorts -contains $ApiPort) -or ($ForbiddenPorts -contains $McpPort)) {
    throw "Refusing invalid or production-reserved ports (ApiPort=$ApiPort, McpPort=$McpPort)."
}

$ProcessDir = Join-Path $NormalizedRuntimeRoot "processes"
$LogDir = Join-Path $NormalizedRuntimeRoot "logs"
$PidFile = Join-Path $ProcessDir "omnisearchd.pid"
New-Item -ItemType Directory -Force -Path $ProcessDir, $LogDir | Out-Null

function Get-DaemonProcess {
    if (-not (Test-Path -LiteralPath $PidFile)) {
        return $null
    }
    try {
        $ManagedPid = [int](Get-Content -LiteralPath $PidFile -Raw)
        $Proc = Get-Process -Id $ManagedPid -ErrorAction SilentlyContinue
        if ($null -eq $Proc) { return $null }
        $Expected = [IO.Path]::GetFullPath($DaemonExe)
        if (-not [string]::Equals($Proc.Path, $Expected, [StringComparison]::OrdinalIgnoreCase)) {
            return $null
        }
        return $Proc
    } catch {
        return $null
    }
}

function Test-ApiHealth {
    try {
        $H = Invoke-RestMethod -Uri "http://127.0.0.1:$ApiPort/health" -TimeoutSec 2
        return $H.status -eq "ok"
    } catch {
        return $false
    }
}

function Test-McpHealth {
    try {
        $Body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"staging-check","version":"1.0"}}}'
        $R = Invoke-RestMethod -Uri "http://127.0.0.1:$McpPort/mcp" -Method Post -ContentType "application/json" -Body $Body -TimeoutSec 3
        return $R.result.serverInfo.name -eq "OmniSearch"
    } catch {
        return $false
    }
}

function Stop-Daemon {
    $Proc = Get-DaemonProcess
    if ($null -ne $Proc) {
        Stop-Process -Id $Proc.Id -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 300
    }
    Remove-Item -LiteralPath $PidFile -Force -ErrorAction SilentlyContinue
}

function Start-Daemon {
    if (-not (Test-Path -LiteralPath $DaemonExe)) {
        throw "Missing Go daemon binary: $DaemonExe"
    }
    if ((Get-DaemonProcess) -and (Test-ApiHealth) -and (Test-McpHealth)) {
        if (-not $Quiet) { Write-Host "omnisearchd staging already healthy (API=$ApiPort, MCP=$McpPort)" }
        return
    }
    Stop-Daemon
    $StdOut = Join-Path $LogDir "omnisearchd.stdout.log"
    $StdErr = Join-Path $LogDir "omnisearchd.stderr.log"
    $EnvVars = @{
        "OMNISEARCH_ENV" = "staging"
        "OMNISEARCH_OBJECT_STORE_BACKEND" = "local"
        "OMNISEARCH_API_HOST" = "127.0.0.1"
        "OMNISEARCH_MCP_HOST" = "127.0.0.1"
        "OMNISEARCH_SIDECAR_HOST" = "127.0.0.1"
        "OMNISEARCH_STICKY_PROXY_ENABLED" = "false"
        "OMNISEARCH_STICKY_PROXY_PORT" = "17997"
        "OMNISEARCH_STICKY_PROXY_CONTROLLER_PORT" = "19197"
        "OMNISEARCH_RUST_CORE_BINARY" = $(if (Test-Path -LiteralPath $RustCoreExe) { $RustCoreExe } else { Join-Path $ProjectRoot "rust\omnisearch-core\target\release\omnisearch-core.exe" })
        "OMNISEARCH_SIDECAR_PYTHON"   = (Join-Path $ProjectRoot ".venv\Scripts\python.exe")
        "OMNISEARCH_SIDECAR_PORT"     = "18020"
    }
    $Previous = @{}
    try {
        foreach ($K in $EnvVars.Keys) {
            $Previous[$K] = [Environment]::GetEnvironmentVariable($K, "Process")
            [Environment]::SetEnvironmentVariable($K, $EnvVars[$K], "Process")
        }
        $Args = @("serve", "--env-file", ('"' + $EnvFile + '"'), "--api-port", "$ApiPort", "--mcp-port", "$McpPort", "--mcp-profile", $McpProfile)
        $Proc = Start-Process -FilePath $DaemonExe -ArgumentList $Args -WorkingDirectory $ProjectRoot -WindowStyle Hidden -RedirectStandardOutput $StdOut -RedirectStandardError $StdErr -PassThru
    } finally {
        foreach ($K in $Previous.Keys) {
            [Environment]::SetEnvironmentVariable($K, $Previous[$K], "Process")
        }
    }
    Set-Content -LiteralPath $PidFile -Value "$($Proc.Id)" -Encoding ascii
    $Deadline = (Get-Date).AddSeconds(15)
    while ((Get-Date) -lt $Deadline) {
        if ((Get-DaemonProcess) -and (Test-ApiHealth) -and (Test-McpHealth)) {
            if (-not $Quiet) { Write-Host "omnisearchd staging healthy (PID=$($Proc.Id), API=$ApiPort, MCP=$McpPort, Profile=$McpProfile)" }
            return
        }
        if ($Proc.HasExited) {
            throw "omnisearchd exited prematurely (code=$($Proc.ExitCode)); check $StdErr"
        }
        Start-Sleep -Milliseconds 200
    }
    throw "omnisearchd staging failed to become healthy within 15s; check $StdErr"
}

switch ($Action) {
    "Start"  { Start-Daemon }
    "Ensure" { if (-not ((Get-DaemonProcess) -and (Test-ApiHealth) -and (Test-McpHealth))) { Start-Daemon } }
    "Stop"   { Stop-Daemon; if (-not $Quiet) { Write-Host "omnisearchd staging stopped" } }
    "Status" {
        $Proc = Get-DaemonProcess
        $ApiOk = Test-ApiHealth
        $McpOk = Test-McpHealth
        $PidText = if ($null -ne $Proc) { "$($Proc.Id)" } else { "none" }
        Write-Host "omnisearchd: pid=$PidText api($ApiPort)=$ApiOk mcp($McpPort)=$McpOk"
    }
}
