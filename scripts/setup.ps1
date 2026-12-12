# One-time local setup without Docker (Windows PowerShell).
#   .\scripts\setup.ps1            # uses the current Python
#   .\scripts\setup.ps1 -Venv      # creates .venv first (if your machine allows it)
param([switch]$Venv)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

if ($Venv) {
    if (-not (Test-Path .venv)) { python -m venv .venv }
    . .\.venv\Scripts\Activate.ps1
}

python -m pip install -r requirements.txt

if (-not (Test-Path .env)) {
    Copy-Item .env.example .env
    # Generate local signing keys (random, never printed).
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    function New-Key([int]$bytes) { $b = New-Object byte[] $bytes; $rng.GetBytes($b); [Convert]::ToBase64String($b) }
    (Get-Content .env) `
        -replace '^SESSION_SIGNING_KEY=$', "SESSION_SIGNING_KEY=$(New-Key 48)" `
        -replace '^OBO_SIGNING_KEY=$', "OBO_SIGNING_KEY=$(New-Key 32)" |
        Set-Content -Encoding utf8 .env
    Write-Host "Created .env with generated signing keys. Add ANTHROPIC_API_KEY and ANTHROPIC_MODEL yourself."
}

python -m app.seed
python -m pytest -q
Write-Host "Setup done. Start with .\scripts\start_all.ps1"
