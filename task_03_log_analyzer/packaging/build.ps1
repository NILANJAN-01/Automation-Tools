# Build the Windows package: dist\LogAnalyzer\ (LogAnalyzer.exe, lca.exe, remem.exe inside) and a zip.
#
#   powershell -ExecutionPolicy Bypass -File packaging\build.ps1            # from task_03_log_analyzer
#   powershell -ExecutionPolicy Bypass -File packaging\build.ps1 -NoRust    # Python memory engine only
#
# Needs: Python 3.11+ (the task's .venv is created if missing) and, for remem.exe, Rust (rustup.rs).
# The result runs on a PC with nothing installed. Unsigned exes are blocked by Smart App Control
# and by many company policies: sign them (signtool) before handing them out.
param([switch]$NoRust)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path -Parent $PSScriptRoot)

if (-not (Test-Path .venv)) { py -3 -m venv .venv }
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --disable-pip-version-check -q -r requirements.txt pyinstaller
if ($LASTEXITCODE) { throw "pip install failed" }

if (-not $NoRust) {
    Push-Location remem
    cargo build --release
    if ($LASTEXITCODE) { Pop-Location; throw "cargo build failed (use -NoRust to package without it)" }
    Pop-Location
}

& $py -m PyInstaller --noconfirm --clean --distpath dist --workpath build packaging\LogAnalyzer.spec
if ($LASTEXITCODE) { throw "PyInstaller failed" }

$version = (& $py -c "from lca.analyze import VERSION; print(VERSION)").Trim()
$zip = "dist\LogAnalyzer-$version-windows-x64.zip"
if (Test-Path $zip) { Remove-Item $zip }
Compress-Archive -Path dist\LogAnalyzer -DestinationPath $zip
Write-Host "Built dist\LogAnalyzer\ and $zip"
