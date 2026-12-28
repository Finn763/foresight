# Project-local interactive entry point. No global Pi profile or automatic installation.
$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv/Scripts/python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Run uv sync --frozen before opening Foresight.'
}
Push-Location -LiteralPath $PSScriptRoot
try {
    & $python -I -X utf8 (Join-Path $PSScriptRoot 'scripts/pi_agent.py') @args
    $status = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $status
