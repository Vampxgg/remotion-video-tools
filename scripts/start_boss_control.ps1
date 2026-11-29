param([string]$PythonPath = "", [switch]$Migrate)
$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
if (-not $PythonPath) {
    $candidates = @(
        (Join-Path $projectRoot ".venv\Scripts\python.exe"),
        "G:\software\miniconda\envs\script_tools\python.exe"
    )
    $PythonPath = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
    if (-not $PythonPath) { $PythonPath = (Get-Command python).Source }
}
Push-Location $projectRoot
try {
    if ($Migrate) {
        & $PythonPath -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw "Database migration failed. Check the existing DB_* configuration." }
    }
    & $PythonPath scripts\launch_boss_control.py
    if ($LASTEXITCODE -ne 0) { throw "Control panel startup failed." }
} finally { Pop-Location }
