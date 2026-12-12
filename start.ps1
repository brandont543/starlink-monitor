$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Invoke-Python {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$PythonArgs)
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 @PythonArgs
    } else {
        & python @PythonArgs
    }
}

Invoke-Python -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'
if ($LASTEXITCODE -ne 0) {
    throw "Python 3.11 or newer is required. Install it from https://www.python.org/downloads/ and add it to PATH."
}

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "Creating virtual environment..."
    Invoke-Python -m venv (Join-Path $PSScriptRoot ".venv")
}

& $venvPython -m pip install --upgrade pip
& $venvPython -m pip install -r (Join-Path $PSScriptRoot "requirements.txt")
& $venvPython -c 'import app.__main__, grpc, PIL'

$data = Join-Path $PSScriptRoot "data"
if (-not (Test-Path $data)) {
    New-Item -ItemType Directory -Path $data | Out-Null
}

$pythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
    $pythonw = $venvPython
}

Start-Process -FilePath $pythonw -ArgumentList @("-m", "app") -WorkingDirectory $PSScriptRoot
Write-Host "Starlink Monitor is starting. Logs: data\monitor.log"
