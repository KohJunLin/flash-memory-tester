# Builds dist\FlashMemoryTester.exe (a single file that runs without Python installed), plus
# dist\LICENSE and dist\THIRD-PARTY-NOTICES.txt, which are published with every release.
# Usage, from this folder:  powershell -ExecutionPolicy Bypass -File .\build.ps1
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

if (-not (Test-Path .venv)) { python -m venv .venv }
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --quiet --disable-pip-version-check pyinstaller==6.22.3
if (-not (Test-Path assets\icon.ico)) { & $py tools\make_icon.py }

# ssl and decimal aren't used: leaving them out keeps the exe smaller and the notices shorter.
& $py -m PyInstaller --noconfirm --clean --onefile --windowed --noupx `
    --name FlashMemoryTester `
    --icon assets\icon.ico `
    --add-data "assets;assets" `
    --exclude-module ssl --exclude-module _ssl `
    --exclude-module decimal --exclude-module _decimal --exclude-module _pydecimal `
    FlashMemoryTester.pyw
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

# Licence notices for the release: ours, then the bundled third-party software (Python's own list).
$pyLicense = Join-Path (& $py -c "import sys; print(sys.base_prefix)") "LICENSE.txt"
if (-not (Test-Path $pyLicense)) { throw "Python's LICENSE.txt not found at $pyLicense" }
Copy-Item LICENSE dist\LICENSE -Force
(Get-Content tools\notices-header.txt -Raw) + (Get-Content $pyLicense -Raw) |
    Set-Content dist\THIRD-PARTY-NOTICES.txt -Encoding utf8

Get-ChildItem dist | Select-Object Name, Length
