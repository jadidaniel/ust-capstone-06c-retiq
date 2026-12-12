# Start API + UI in two new PowerShell windows (no Docker). Ollama, if installed, runs as its own service.
Set-Location (Split-Path $PSScriptRoot -Parent)
Start-Process powershell -ArgumentList "-NoExit", "-File", "$PSScriptRoot\run_api.ps1"
Start-Sleep -Seconds 3
Start-Process powershell -ArgumentList "-NoExit", "-File", "$PSScriptRoot\run_ui.ps1"
Write-Host "API: http://127.0.0.1:8000/docs   UI: http://127.0.0.1:8501"
