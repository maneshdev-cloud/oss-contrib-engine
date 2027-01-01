<#
.SYNOPSIS
Ensure Docker Desktop (dockerDesktopLinuxEngine) and oss-contrib doctor are healthy with zero user prompts.
.DESCRIPTION
1. Sets Docker Desktop's official "AutoStart": true in %APPDATA%\Docker\settings-store.json.
2. Starts Docker Desktop cleanly if the Linux engine pipe is not reachable and waits up to TimeoutSec.
3. Builds oss-contrib-sandbox:py312 from Dockerfile.sandbox if not already present.
4. Executes `oss-contrib doctor` cleanly and optionally installs a per-user Windows Startup launcher.
#>
[CmdletBinding()]
param(
    [int]$TimeoutSec = 90,
    [switch]$InstallAutoStart,
    [switch]$SkipImageBuild,
    [switch]$Quiet,
    [string]$LogFile = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$DoctorExe = Join-Path $RepoRoot ".venv\Scripts\oss-contrib.exe"
$DockerExe = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
$DockerCli = "C:\Program Files\Docker\Docker\DockerCli.exe"
$SettingsPath = Join-Path $env:APPDATA "Docker\settings-store.json"

function Write-Info([string]$Msg) {
    $line = "[$(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')] $Msg"
    if (-not $Quiet) { Write-Output $line }
    if ($LogFile) {
        $logParent = Split-Path -Parent $LogFile
        if ($logParent -and -not (Test-Path $logParent)) {
            New-Item -ItemType Directory -Path $logParent -Force | Out-Null
        }
        Add-Content -Path $LogFile -Value $line -Encoding UTF8
    }
}

# 1. Enable official Docker Desktop AutoStart setting
if (Test-Path $SettingsPath) {
    try {
        $raw = Get-Content -Path $SettingsPath -Raw -Encoding UTF8
        $cfg = $raw | ConvertFrom-Json
        if ($null -ne $cfg.PSObject.Properties["AutoStart"] -and -not $cfg.AutoStart) {
            $cfg.AutoStart = $true
            $cfg | ConvertTo-Json -Depth 10 | Set-Content -Path $SettingsPath -Encoding UTF8
            Write-Info "Updated Docker settings-store.json: AutoStart=true"
        }
    }
    catch {
        Write-Info "Warning: could not update Docker settings-store.json ($($_.Exception.Message))"
    }
}

# 2. Optionally install non-interactive per-user Windows Startup script for Docker + Doctor
if ($InstallAutoStart) {
    $StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
    if (-not (Test-Path $StartupDir)) {
        New-Item -ItemType Directory -Path $StartupDir -Force | Out-Null
    }
    $CmdPath = Join-Path $StartupDir "oss-contrib-doctor-autostart.cmd"
    $ScriptPath = (Resolve-Path $PSCommandPath).Path
    $DefaultLog = Join-Path $RepoRoot "logs\doctor-autostart.log"
    $CmdBody = @"
@echo off
powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File "$ScriptPath" -Quiet -LogFile "$DefaultLog"
"@
    Set-Content -Path $CmdPath -Value $CmdBody -Encoding ASCII
    Write-Info "Installed Startup auto-start script at: $CmdPath"
}

function Get-DockerVersionSafe {
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $out = & docker version --format "{{.Server.Version}}" 2>$null
        if ($LASTEXITCODE -eq 0 -and $out) { return "$out".Trim() }
        return ""
    }
    finally {
        $ErrorActionPreference = $prev
    }
}

# 3. Check or start Docker Desktop Linux engine
$verNow = Get-DockerVersionSafe
if (-not $verNow) {
    if (-not (Test-Path $DockerExe)) {
        Write-Info "ERROR: Docker Desktop executable not found at $DockerExe"
        exit 1
    }
    if (-not (Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue)) {
        Write-Info "Starting Docker Desktop..."
        Start-Process -FilePath $DockerExe | Out-Null
    }
    $Deadline = (Get-Date).AddSeconds($TimeoutSec)
    $Ready = $false
    while ((Get-Date) -lt $Deadline) {
        $ver = Get-DockerVersionSafe
        if ($ver) {
            Write-Info "Docker Desktop Linux engine ready (v$ver)"
            $Ready = $true
            break
        }
        Start-Sleep -Seconds 3
    }
    if (-not $Ready) {
        if (Test-Path $DockerCli) {
            $prev = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            & $DockerCli -SwitchLinuxEngine 2>$null | Out-Null
            $ErrorActionPreference = $prev
            Start-Sleep -Seconds 5
            $ver = Get-DockerVersionSafe
            if ($ver) { $Ready = $true }
        }
    }
    if (-not $Ready) {
        Write-Info "ERROR: Docker Desktop Linux engine did not become ready within ${TimeoutSec}s."
        exit 1
    }
}
else {
    Write-Info "Docker Desktop Linux engine already running (v$verNow)"
}

# 4. Ensure hardened offline verification image exists locally
if (-not $SkipImageBuild) {
    $dockerfile = Join-Path $RepoRoot "Dockerfile.sandbox"
    if (Test-Path $dockerfile) {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        $null = & docker image inspect oss-contrib-sandbox:py312 2>$null
        $imgRc = $LASTEXITCODE
        $ErrorActionPreference = $prev
        if ($imgRc -ne 0) {
            Write-Info "Building hardened sandbox image oss-contrib-sandbox:py312..."
            Push-Location $RepoRoot
            try {
                & docker build -t oss-contrib-sandbox:py312 -f Dockerfile.sandbox . | Out-Null
                if ($LASTEXITCODE -ne 0) {
                    Write-Info "WARNING: docker build oss-contrib-sandbox:py312 exited $LASTEXITCODE"
                }
            }
            finally {
                Pop-Location
            }
        }
    }
}

# 5. Run oss-contrib doctor cleanly
if (Test-Path $DoctorExe) {
    $docOut = & $DoctorExe doctor 2>&1 | Out-String
    $docRc = $LASTEXITCODE
    if (-not $Quiet) { Write-Output $docOut }
    if ($LogFile) { Add-Content -Path $LogFile -Value $docOut -Encoding UTF8 }
    exit $docRc
}
else {
    Write-Info "WARNING: $DoctorExe not found; skipping doctor."
    exit 0
}
