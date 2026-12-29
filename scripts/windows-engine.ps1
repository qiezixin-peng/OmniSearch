# Loaded by windows-native.ps1 under the same supervisor lock as scheduled Ensure.
$EngineFile = Join-Path $ProjectRoot 'bin\runtime-engine.txt'
$Daemon = Join-Path $ProjectRoot 'bin\omnisearchd.exe'
$Core = Join-Path $ProjectRoot 'bin\omnisearch-core.exe'

function Get-RuntimeEngine {
    if (-not (Test-Path -LiteralPath $EngineFile)) { return 'Python' }
    $Value = (Get-Content -LiteralPath $EngineFile -Raw).Trim()
    if ($Value -notin 'RustGo', 'Python') { throw "Invalid runtime engine in $EngineFile" }
    return $Value
}

function Get-DaemonService {
    return @{
        Name = 'daemon'
        Command = $Daemon
        Marker = $Daemon
        WorkingDirectory = $ProjectRoot
        Arguments = @('serve','--api-host','127.0.0.1','--api-port','8000',
                      '--mcp-host','127.0.0.1','--mcp-port','8010','--mcp-profile','lite')
        Environment = @{
            OMNISEARCH_RUST_CORE_BINARY = $Core
            OMNISEARCH_SIDECAR_PYTHON = $Python
        }
    }
}

function Stop-OwnedLiteProcess([hashtable]$Service) {
    $Process = Get-ManagedProcess $Service
    if ($null -eq $Process) { return }
    $Cim = Get-CimInstance Win32_Process -Filter "ProcessId = $($Process.Id)"
    if ($Service.Name -eq 'daemon') {
        if ($Cim.ExecutablePath -ne $Daemon) { throw 'Unexpected daemon executable' }
    } elseif ($Cim.CommandLine -notlike '*omnisearch.apps.mcp.server*' -or
              $Cim.CommandLine -notlike "*$Python*") {
        throw 'Unexpected Python MCP process'
    }
    $Process.Kill()
    if (-not $Process.WaitForExit(10000)) { throw 'Timed out stopping the previous engine' }
}

function Assert-LitePortsFree([int[]]$Ports) {
    foreach ($Endpoint in [Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners()) {
        if ($Ports -contains $Endpoint.Port) { throw "Port $($Endpoint.Port) already in use" }
    }
}

function Set-LiteEngine([string]$Target) {
    if ($Mode -ne 'Lite') { throw 'Engine switching requires Lite mode' }
    $Previous = Get-RuntimeEngine
    if ($Target -eq $Previous) { Ensure-Services; return }
    if ($Target -eq 'RustGo') {
        foreach ($File in @($Daemon,$Core,$Python)) {
            if (-not (Test-Path -LiteralPath $File -PathType Leaf)) { throw "Missing $File" }
        }
        Assert-LitePortsFree @(8000)
    }
    $Old = @(Get-ServiceDefinitions)[0]
    $Managed = Get-ManagedProcess $Old
    if ($null -eq $Managed) { Assert-LitePortsFree @(8010) }
    $Next = "$EngineFile.next"
    [IO.File]::WriteAllText($Next, $Target)
    Stop-OwnedLiteProcess $Old
    try {
        if (Test-Path -LiteralPath $EngineFile) {
            [IO.File]::Replace($Next, $EngineFile, "$EngineFile.previous")
        } else {
            [IO.File]::Move($Next, $EngineFile)
        }
        Assert-LitePortsFree @(8010)
        Ensure-Services
    } catch {
        $Failure = $_
        if ((Get-RuntimeEngine) -eq $Target) {
            Stop-OwnedLiteProcess (@(Get-ServiceDefinitions)[0])
        }
        [IO.File]::WriteAllText($EngineFile, $Previous)
        Assert-LitePortsFree @(8010)
        Ensure-Services
        throw $Failure
    }
}
