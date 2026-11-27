$ErrorActionPreference = "Stop"
$Supervisor = Join-Path $PSScriptRoot "windows-native.ps1"
$ScheduledTaskName = "OmniSearch-Agent-Runtime"

function Test-OmniSearchQuickHealthy {
    try {
        $ApiHealth = Invoke-RestMethod -Uri "http://127.0.0.1:8000/health" -TimeoutSec 2
        if ($ApiHealth.status -ne "ok") {
            return $false
        }
        $Headers = @{ Accept = "application/json, text/event-stream" }
        $Body = '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"antigravity-hook","version":"1.0"}}}'
        $McpHealth = Invoke-RestMethod `
            -Uri "http://127.0.0.1:8010/mcp" `
            -Method Post `
            -ContentType "application/json" `
            -Headers $Headers `
            -Body $Body `
            -TimeoutSec 3
        return $McpHealth.result.serverInfo.name -eq "OmniSearch"
    }
    catch {
        return $false
    }
}

try {
    if (Test-OmniSearchQuickHealthy) {
        Write-Output "{}"
        exit 0
    }

    # Prefer the registered Windows Scheduled Task so recovered daemons run outside
    # the short-lived hook process tree / job object.
    $Task = Get-ScheduledTask -TaskName $ScheduledTaskName -ErrorAction SilentlyContinue
    if ($null -ne $Task) {
        Start-ScheduledTask -TaskName $ScheduledTaskName
        $Deadline = [DateTime]::UtcNow.AddSeconds(18)
        do {
            Start-Sleep -Milliseconds 750
            if (Test-OmniSearchQuickHealthy) {
                Write-Output "{}"
                exit 0
            }
        } while ([DateTime]::UtcNow -lt $Deadline)
    }

    $Output = & $Supervisor Ensure -Quiet 2>&1
    if (-not $?) {
        throw ($Output -join [Environment]::NewLine)
    }
    Write-Output "{}"
}
catch {
    $Message = (
        "OmniSearch SessionStart automatic recovery failed: $($_.Exception.Message). " +
        "In this turn, if web research is needed, inform the user that OmniSearch is unavailable, " +
        "explain why recovery failed, note the coverage impact, and continue with available built-in " +
        "search_web/browser fallback without hiding the failure."
    )
    @{
        injectSteps = @(
            @{
                systemMessage = @{
                    systemMessage = $Message
                }
            }
        )
    } | ConvertTo-Json -Depth 6 -Compress
}
