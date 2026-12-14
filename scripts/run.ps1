$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

$Py = ".\.venv\Scripts\python.exe"
if (-not (Test-Path $Py)) {
    $Py = "..\mushroom_AI\.venv\Scripts\python.exe"
}
& $Py -m uvicorn app.main:app --host 0.0.0.0 --port 8001 --reload
