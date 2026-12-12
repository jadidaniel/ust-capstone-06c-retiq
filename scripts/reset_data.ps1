# Reset all RetiQ demo data to a fresh start (no Docker).
#   .\scripts\reset_data.ps1              # stop API/UI, rebuild the database from the seed, clear logs + RAG index
#   .\scripts\reset_data.ps1 -KeepLogs    # same, but keep the audit logs
#   .\scripts\start_all.ps1 -Reset        # reset, then start API + UI
#
# What is reset: orders, stock, refund requests, supervisor decisions and bot memory (database rebuilt from
# data\seed_data.json, dates relative to today), audit / security logs, the Chroma policy index (rebuilt on
# next start). Chat context is in API memory and is cleared because the API is stopped.
# Not touched: .env, data\seed_data.json, data\policies\*.md, policies\*.cedar, Ollama models.
param([switch]$KeepLogs)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)
if (Test-Path .venv\Scripts\Activate.ps1) { . .\.venv\Scripts\Activate.ps1 }

# 1. Stop this project's API and UI (only processes started by run_api.ps1 / run_ui.ps1) so the files are not locked.
$ours = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
    Where-Object { $_.CommandLine -match 'uvicorn\s+app\.main:app|streamlit\s+run\s+ui[\\/]streamlit_app\.py' }
foreach ($p in $ours) {
    Write-Host "Stopping running RetiQ process $($p.ProcessId)"
    Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue
}
if ($ours) { Start-Sleep -Seconds 2 }

# 2. Resolve the data locations the app really uses (.env / environment overrides included).
$paths = python -c "from app.config import get_settings; s = get_settings(); print(s.db_path); print(s.log_dir); print(s.chroma_dir)"
if ($LASTEXITCODE -ne 0) { throw "Could not read the app settings - run .\scripts\setup.ps1 first." }
$dbPath, $logDir, $chromaDir = $paths

# 3. Remove the database, then rebuild it from the synthetic seed.
foreach ($f in @($dbPath, "$dbPath-wal", "$dbPath-shm", "$dbPath-journal")) {
    if (Test-Path $f) { Remove-Item -Force $f }
}
python -m app.seed
if ($LASTEXITCODE -ne 0) { throw "Seeding the database failed." }

# 4. Clear the Chroma policy index (rebuilt from data\policies on the next API start, if Ollama is running).
if (Test-Path $chromaDir) { Remove-Item -Recurse -Force $chromaDir; Write-Host "Cleared RAG index $chromaDir" }

# 5. Clear the audit and security logs (a new hash chain starts).
if (-not $KeepLogs -and (Test-Path $logDir)) { Remove-Item -Recurse -Force $logDir; Write-Host "Cleared logs $logDir" }

Write-Host "Reset done. Sign out in the browser (or refresh the page) before chatting again."
