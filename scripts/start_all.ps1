# Start API + UI in two new PowerShell windows (no Docker). Ollama, if installed, runs as its own service.
#   .\scripts\start_all.ps1           # start with the existing data
#   .\scripts\start_all.ps1 -Reset    # wipe all demo data first (see reset_data.ps1), then start fresh
param([switch]$Reset)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if ($Reset) { & "$PSScriptRoot\reset_data.ps1" }
Start-Process powershell -ArgumentList "-NoExit", "-File", "$PSScriptRoot\run_api.ps1"
Start-Sleep -Seconds 3
Start-Process powershell -ArgumentList "-NoExit", "-File", "$PSScriptRoot\run_ui.ps1"
Write-Host "API: http://127.0.0.1:8000/docs   UI: http://127.0.0.1:8501"
