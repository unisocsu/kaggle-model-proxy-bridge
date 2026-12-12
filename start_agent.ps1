# Start the Kaggle bridge (if needed) and run OpenCode on Kaggle models.
#
#   .\start_agent.ps1                         # agent works in this folder
#   .\start_agent.ps1 -Project C:\code\app    # agent works in your project
#
# Extra arguments are passed to `opencode run`; with no arguments the TUI opens.

param(
    [string]$Project = ".",
    [int]$Port = 8766,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$Rest
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path

$py = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $py)) { $py = "python" }

if (-not (Get-Command opencode -ErrorAction SilentlyContinue)) {
    Write-Host "OpenCode CLI is not installed." -ForegroundColor Yellow
    Write-Host "Install it once with:  npm install -g @opencode/cli"
    exit 1
}

$env:KAGGLE_BRIDGE_KEY = "local"
$env:KAGGLE_BRIDGE_PORT = "$Port"
$env:KAGGLE_BRIDGE_URL = "http://127.0.0.1:$Port/v1"

# Register the provider globally so the agent works in any project folder.
& $py (Join-Path $root "setup_agent.py")
if ($LASTEXITCODE -ne 0) {
    Write-Host "Could not register the provider. See the message above." -ForegroundColor Yellow
}

$bridge = $null
$alive = $false
try {
    Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2 | Out-Null
    $alive = $true
} catch { }

if (-not $alive) {
    Write-Host "Starting Kaggle bridge on port $Port ..."
    $bridge = Start-Process -FilePath $py `
        -ArgumentList @("`"$(Join-Path $root 'kaggle_bridge.py')`"", "--port", "$Port") `
        -WindowStyle Hidden -PassThru

    for ($i = 0; $i -lt 60; $i++) {
        try {
            Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 2 | Out-Null
            $alive = $true
            break
        } catch {
            Start-Sleep -Milliseconds 500
        }
    }
}

if (-not $alive) {
    Write-Host "The bridge did not start. Run this to see the error:" -ForegroundColor Red
    Write-Host "  $py `"$(Join-Path $root 'kaggle_bridge.py')`" --check"
    if ($bridge -and -not $bridge.HasExited) { Stop-Process -Id $bridge.Id -Force }
    exit 1
}

# Keep re-probing models and refreshing the global opencode.json for as long as
# this OpenCode session runs. We drive it with this script's own lifetime
# (it already blocks on `opencode` below) instead of trying to detect the
# OpenCode process by name, which is unreliable.
Write-Host "Starting background model refresh (every 30s) ..."
$env:KAGGLE_MODEL_REFRESH_IGNORE_RUNNING = "1"
$refresh = Start-Process -FilePath $py `
    -ArgumentList @("-u", "`"$(Join-Path $root 'auto_update_models.py')`"") `
    -WindowStyle Hidden -PassThru

$target = (Resolve-Path $Project).Path
Push-Location $target
try {
    if ($Rest -and $Rest.Count -gt 0) {
        & opencode @Rest
    } else {
        & opencode
    }
} finally {
    Pop-Location
    if ($refresh -and -not $refresh.HasExited) {
        Stop-Process -Id $refresh.Id -Force
    }
    if ($bridge -and -not $bridge.HasExited) {
        Stop-Process -Id $bridge.Id -Force
    }
}
