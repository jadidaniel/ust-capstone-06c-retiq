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
    Write-Host "Created .env from .env.example. Add ANTHROPIC_API_KEY and ANTHROPIC_MODEL yourself."
}

# Generate local signing keys (random, never printed) when they are blank or missing,
# also for a .env written by hand. Existing values are kept.
$rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
function New-Key([int]$bytes) { $b = New-Object byte[] $bytes; $rng.GetBytes($b); [Convert]::ToBase64String($b) }
$lines = [System.Collections.Generic.List[string]]@(Get-Content .env)
$changed = $false
foreach ($k in @(@('SESSION_SIGNING_KEY', 48), @('OBO_SIGNING_KEY', 32))) {
    $name = $k[0]
    $i = $lines.FindIndex([Predicate[string]] { param($l) $l -match "^\s*$name\s*=" })
    if ($i -lt 0) { $lines.Add("$name=$(New-Key $k[1])"); $changed = $true }
    elseif ($lines[$i] -match '=\s*$') { $lines[$i] = "$name=$(New-Key $k[1])"; $changed = $true }
}
if ($changed) {
    # UTF-8 without BOM, so python-dotenv reads the first line correctly
    [System.IO.File]::WriteAllLines((Resolve-Path .env), $lines, (New-Object System.Text.UTF8Encoding $false))
    Write-Host "Generated SESSION_SIGNING_KEY / OBO_SIGNING_KEY in .env."
}

python -m app.seed
python -m pytest -q
Write-Host "Setup done. Start with .\scripts\start_all.ps1"
