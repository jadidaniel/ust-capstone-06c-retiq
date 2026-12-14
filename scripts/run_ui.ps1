# Start the Streamlit UI without Docker.
param([int]$Port = 8501, [string]$Api = "http://127.0.0.1:8000")
Set-Location (Split-Path $PSScriptRoot -Parent)
if (Test-Path .venv\Scripts\Activate.ps1) { . .\.venv\Scripts\Activate.ps1 }
$env:API_BASE_URL = $Api
python -m streamlit run ui/streamlit_app.py --server.port $Port --server.address 127.0.0.1 --server.headless true --browser.gatherUsageStats false --client.toolbarMode viewer
