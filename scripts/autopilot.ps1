<#
.SYNOPSIS
Minimal-interaction autopilot runner for oss-contrib-engine.
.DESCRIPTION
Automatically ensures Docker Desktop Linux engine & oss-contrib doctor are ready, watches open PRs,
runs bounded contribution discovery/execution under review-gate safety by default, and supports optional looping.
#>
[CmdletBinding()]
param(
    [ValidateSet("dry-run", "review-gate", "draft-pr", "ready-pr")]
    [string]$Mode = "review-gate",
    [string]$Repo = "",
    [int]$Issue = 0,
    [string[]]$Language = @("python"),
    [int]$Limit = 1,
    [string]$Backend = "auto",
    [switch]$WatchOnly,
    [switch]$Dashboard,
    [switch]$Loop,
    [int]$IntervalSec = 900,
    [switch]$InstallAutoStart,
    [string]$LogFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnsureScript = Join-Path $PSScriptRoot "ensure-docker.ps1"
$PyExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$CliExe = Join-Path $RepoRoot ".venv\Scripts\oss-contrib.exe"
if (-not $LogFile) {
    $LogFile = Join-Path $RepoRoot "logs\autopilot.log"
}
$logDir = Split-Path -Parent $LogFile
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

function Write-Log([string]$Text) {
    $entry = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Text"
    Write-Output $entry
    Add-Content -Path $LogFile -Value $entry -Encoding UTF8
}

Push-Location $RepoRoot
try {
    $ensureArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $EnsureScript, "-LogFile", $LogFile)
    if ($InstallAutoStart) { $ensureArgs += "-InstallAutoStart" }
    Write-Log "Running preflight (Docker engine + oss-contrib doctor)..."
    & powershell.exe @ensureArgs
    if ($LASTEXITCODE -ne 0) {
        Write-Log "ERROR: Preflight failed with exit code $LASTEXITCODE. Aborting autopilot."
        exit $LASTEXITCODE
    }

    if ($Dashboard) {
        Write-Log "Starting preflight-verified Live Mission Control on 127.0.0.1:8765..."
        $dashArgs = @("dashboard", "--host", "127.0.0.1", "--port", "8765", "--autopilot", "--mode", $Mode, "--interval-sec", "$IntervalSec")
        if ($WatchOnly) { $dashArgs += "--watch-only" }
        if ($Repo) { $dashArgs += @("--repo", $Repo) }
        if ($Issue -gt 0) { $dashArgs += @("--issue", "$Issue") }
        & $CliExe @dashArgs
        exit $LASTEXITCODE
    }

    do {
        # 1. Watch all currently open PRs first (hostility halt, CI approval check, workspace prune on merge/close)
        $openIdsRaw = & $PyExe -c "from oss_contrib.config import EngineSettings; from oss_contrib.models import RunStatus; from oss_contrib.store import RunStore; s=RunStore(EngineSettings().db_path); print('\n'.join(r.run_id for r in s.list_runs(status=RunStatus.PR_OPENED, limit=25)))"
        foreach ($rid in ($openIdsRaw -split "`r?`n" | Where-Object { $_.Trim() })) {
            Write-Log "Watching open PR run_id=$rid..."
            $watchOut = & $CliExe watch $rid.Trim() 2>&1 | Out-String
            Write-Log $watchOut.Trim()
        }

        # 2. Execute single bounded run unless -WatchOnly
        if (-not $WatchOnly) {
            $runArgs = @("run", "--mode", $Mode, "--backend", $Backend, "--limit", "$Limit")
            if ($Repo) { $runArgs += @("--repo", $Repo) }
            if ($Issue -gt 0) { $runArgs += @("--issue", "$Issue") }
            if (-not $Repo) {
                foreach ($lang in $Language) {
                    if ($lang.Trim()) { $runArgs += @("--language", $lang.Trim()) }
                }
            }
            Write-Log "Launching: oss-contrib $($runArgs -join ' ')"
            $runOut = & $CliExe @runArgs 2>&1 | Out-String
            Write-Log $runOut.Trim()
        }

        if ($Loop) {
            Write-Log "Sleeping ${IntervalSec}s before next cycle..."
            Start-Sleep -Seconds $IntervalSec
        }
    } while ($Loop)
}
finally {
    Pop-Location
}
