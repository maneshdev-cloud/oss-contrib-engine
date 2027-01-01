<#
.SYNOPSIS
One-command preflight-verified live mission control & hands-off autopilot launcher.
.DESCRIPTION
1. Runs ensure-docker.ps1 (starts dockerDesktopLinuxEngine, builds oss-contrib-sandbox:py312, runs doctor).
2. Executes `oss-contrib preflight --strict` to verify git, Docker, sandbox image, GitHub auth, and backends BEFORE starting.
3. Opens http://127.0.0.1:<Port> cleanly once listening (unless -NoBrowser).
4. Starts `oss-contrib dashboard --autopilot` (review-gate by default: automatically discovers eligible repos, solves in Docker sandbox, commits, and holds for 1-click PR approval).
#>
[CmdletBinding()]
param(
    [ValidateSet("dry-run", "review-gate", "draft-pr", "ready-pr")]
    [string]$Mode = "review-gate",
    [string]$Language = "python",
    [string]$Repo = "",
    [int]$Issue = 0,
    [int]$IntervalSec = 300,
    [switch]$WatchOnly,
    [bool]$AllowUnknownPolicy = $true,
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 8765,
    [switch]$NoBrowser,
    [switch]$NoAutopilot,
    [switch]$InstallAutoStart,
    [string]$LogFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$EnsureScript = Join-Path $PSScriptRoot "ensure-docker.ps1"
$CliExe = Join-Path $RepoRoot ".venv\Scripts\oss-contrib.exe"
if (-not $LogFile) {
    $LogFile = Join-Path $RepoRoot "logs\live-launcher.log"
}
$logDir = Split-Path -Parent $LogFile
if ($logDir -and -not (Test-Path $logDir)) {
    New-Item -ItemType Directory -Path $logDir -Force | Out-Null
}

function Write-LauncherLog([string]$Text) {
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Text"
    Write-Output $line
    Add-Content -Path $LogFile -Value $line -Encoding UTF8
}

Push-Location $RepoRoot
try {
    Write-LauncherLog "Step 1/3: Ensuring Docker Desktop Linux engine, sandbox image, and doctor..."
    $ensureArgs = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", $EnsureScript, "-LogFile", $LogFile)
    if ($InstallAutoStart) { $ensureArgs += "-InstallAutoStart" }
    & powershell.exe @ensureArgs
    if ($LASTEXITCODE -ne 0) {
        Write-LauncherLog "ABORTED: Docker/doctor readiness failed with exit $LASTEXITCODE."
        exit $LASTEXITCODE
    }

    Write-LauncherLog "Step 2/3: Running strict engine preflight (logging to live stream DB)..."
    & $CliExe preflight --strict
    if ($LASTEXITCODE -ne 0) {
        Write-LauncherLog "ABORTED: Preflight gate failed. Fix reported component before engine activation."
        exit $LASTEXITCODE
    }

    $dashArgs = @("dashboard", "--host", $BindHost, "--port", "$Port")
    if (-not $NoAutopilot) {
        $dashArgs += @("--autopilot", "--mode", $Mode, "--language", $Language, "--interval-sec", "$IntervalSec")
        if ($WatchOnly) { $dashArgs += "--watch-only" }
        if ($AllowUnknownPolicy) { $dashArgs += "--allow-unknown" }
        if ($Repo) { $dashArgs += @("--repo", $Repo) }
        if ($Issue -gt 0) { $dashArgs += @("--issue", "$Issue") }
    }

    $url = "http://${BindHost}:${Port}"
    if (-not $NoBrowser) {
        Start-Job -ScriptBlock {
            param($targetUrl)
            for ($i = 0; $i -lt 30; $i++) {
                Start-Sleep -Milliseconds 500
                try {
                    $resp = Invoke-WebRequest -Uri "$targetUrl/api/health" -UseBasicParsing -TimeoutSec 2
                    if ($resp.StatusCode -eq 200) {
                        Start-Process $targetUrl | Out-Null
                        break
                    }
                } catch {}
            }
        } -ArgumentList $url | Out-Null
    }

    Write-LauncherLog "Step 3/3: Starting Live Mission Control at $url (autopilot=$(-not $NoAutopilot), mode=$Mode, watch_only=$WatchOnly)..."
    & $CliExe @dashArgs
    exit $LASTEXITCODE
}
finally {
    Pop-Location
}
