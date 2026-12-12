# Builds dist\KaggleBridgeSetup.exe (single-file Windows installer wizard).
$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
Set-Location $root

Write-Host "Installing PyInstaller..."
python -m pip install --quiet --upgrade pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install pyinstaller failed" }

Write-Host "Building exe..."
$data = @(
  "bridge_daemon.py",
  "kaggle_bridge.py",
  "quota_tool.py",
  "proxy_client.py",
  "chat.py",
  "setup_agent.py",
  "auto_update_models.py",
  "netfix.py",
  "sitecustomize.py",
  "opencode.json",
  ".env.example",
  "requirements-bridge.txt"
)
$addData = @()
foreach ($name in $data) { $addData += @("--add-data", "$root\$name;.") }

python -m PyInstaller --noconfirm --clean --onefile --windowed `
  --name KaggleBridgeSetup `
  --distpath "$root\dist" `
  --workpath "$root\build\installer" `
  --specpath "$root\build\installer" `
  @addData `
  "$root\installer\setup_bridge.py"
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

$exe = Join-Path $root "dist\KaggleBridgeSetup.exe"
$size = [math]::Round((Get-Item $exe).Length / 1MB, 1)
Write-Host ""
Write-Host "Done: $exe ($size MB)"
