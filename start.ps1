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
$urlFile = Join-Path $data "dashboard.url"
if (Test-Path $urlFile) {
    Remove-Item $urlFile
}

$pythonw = Join-Path $PSScriptRoot ".venv\Scripts\pythonw.exe"
if (-not (Test-Path $pythonw)) {
    $pythonw = $venvPython
}

Write-Host "Starting the dashboard..."
Start-Process -FilePath $pythonw -ArgumentList @("-m", "app") -WorkingDirectory $PSScriptRoot

$ready = $false
for ($try = 0; $try -lt 30; $try++) {
    Start-Sleep -Seconds 1
    if (-not (Test-Path $urlFile)) {
        continue
    }
    $url = (Get-Content -LiteralPath $urlFile -Raw).Trim()
    try {
        $response = Invoke-WebRequest -UseBasicParsing -Uri ($url + "api/health") -TimeoutSec 2
        if ($response.StatusCode -eq 200) {
            $ready = $true
            break
        }
    } catch {
        continue
    }
}

if (-not $ready) {
    $log = Join-Path $data "monitor.log"
    if (Test-Path $log) {
        Write-Host "----- data\monitor.log -----"
        Get-Content -LiteralPath $log -Tail 40
    }
    throw "The dashboard did not open. See data\monitor.log"
}

Write-Host "The dashboard is open. You can close this window."
Write-Host "Starlink Monitor keeps running in the system tray."
