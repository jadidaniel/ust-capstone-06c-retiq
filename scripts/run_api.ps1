# Start the FastAPI backend without Docker.
param([int]$Port = 8000)
Set-Location (Split-Path $PSScriptRoot -Parent)
if (Test-Path .venv\Scripts\Activate.ps1) { . .\.venv\Scripts\Activate.ps1 }
python -m uvicorn app.main:app --host 127.0.0.1 --port $Port
