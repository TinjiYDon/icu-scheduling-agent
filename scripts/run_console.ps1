# Start the V1 console with the legacy PowerShell port preference.
param(
    [int]$Port = 8502
)
$ErrorActionPreference = "Stop"
$root = Split-Path $PSScriptRoot -Parent
Set-Location $root

# Do not inherit zhixue / other project DATABASE_URL
Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue
Remove-Item Env:SQLALCHEMY_DATABASE_URI -ErrorAction SilentlyContinue

$env:PYTHONPATH = $root
$py = $env:ICU_V1_PYTHON
if (-not $py -and (Test-Path -LiteralPath ".venv\Scripts\python.exe")) {
    $py = Join-Path $root ".venv\Scripts\python.exe"
}
if (-not $py) { $py = (Get-Command python -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source }
if (-not (Test-Path -LiteralPath $py)) { throw "Set ICU_V1_PYTHON to the Python executable." }
& $py -B (Join-Path $root "scripts\start_v1.py") --port $Port --headless
