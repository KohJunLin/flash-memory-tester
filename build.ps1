# Builds dist\FlashMemoryTester.exe (a single file that runs without Python installed).
# Usage, from this folder:  powershell -ExecutionPolicy Bypass -File .\build.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path .venv)) { python -m venv .venv }
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --quiet --disable-pip-version-check pyinstaller==6.22.3
if (-not (Test-Path assets\icon.ico)) { & $py tools\make_icon.py }

& $py -m PyInstaller --noconfirm --clean --onefile --windowed --noupx `
    --name FlashMemoryTester `
    --icon assets\icon.ico `
    --add-data "assets;assets" `
    FlashMemoryTester.pyw
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

Get-Item dist\FlashMemoryTester.exe | Select-Object FullName, Length
