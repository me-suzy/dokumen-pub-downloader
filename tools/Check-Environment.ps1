# Check-Environment.ps1
# Verifies that everything the downloader needs is installed and reachable:
# Python version, the selenium package, Chrome browser, and the project layout.
# Run this once before the first launch on a new machine.
#
# Usage:
#     .\tools\Check-Environment.ps1

$ErrorActionPreference = "Continue"

$projectRoot = Split-Path -Parent $PSScriptRoot
$ok = $true

function Section($name) {
    Write-Host ""
    Write-Host "== $name ==" -ForegroundColor Cyan
}

Section "Python"
try {
    $py = & python --version 2>&1
    Write-Host $py -ForegroundColor Green
} catch {
    Write-Host "python.exe not found on PATH" -ForegroundColor Red
    $ok = $false
}

Section "Selenium package"
$sel = & python -c "import selenium, sys; print('selenium', selenium.__version__)" 2>&1
if ($LASTEXITCODE -eq 0) {
    Write-Host $sel -ForegroundColor Green
} else {
    Write-Host "selenium not installed - run:  pip install selenium" -ForegroundColor Red
    $ok = $false
}

Section "Chrome browser"
$chromePaths = @(
    "$env:ProgramFiles\Google\Chrome\Application\chrome.exe",
    "${env:ProgramFiles(x86)}\Google\Chrome\Application\chrome.exe",
    "$env:LOCALAPPDATA\Google\Chrome\Application\chrome.exe"
)
$chrome = $chromePaths | Where-Object { Test-Path $_ } | Select-Object -First 1
if ($chrome) {
    $ver = (Get-Item $chrome).VersionInfo.ProductVersion
    Write-Host "found Chrome $ver at $chrome" -ForegroundColor Green
} else {
    Write-Host "Chrome not found in standard locations" -ForegroundColor Red
    $ok = $false
}

Section "Project layout"
$expected = @(
    "dokumen_downloader.py",
    "tools\Start-Downloader.ps1",
    "tools\Stop-Downloader.ps1",
    "tools\Show-Status.ps1",
    "tools\Watch-Progress.ps1",
    "tools\Reset-State.ps1"
)
foreach ($rel in $expected) {
    $abs = Join-Path $projectRoot $rel
    if (Test-Path $abs) {
        Write-Host ("  OK  {0}" -f $rel) -ForegroundColor Green
    } else {
        Write-Host ("  -- {0}" -f $rel) -ForegroundColor Red
        $ok = $false
    }
}

# pdfs/ is created on demand
$pdfDir = Join-Path $projectRoot "pdfs"
if (-not (Test-Path $pdfDir)) {
    Write-Host "  (pdfs\ folder missing - will be created on first run)" -ForegroundColor DarkYellow
} else {
    Write-Host ("  OK  pdfs\  ({0} pdf files)" -f @(Get-ChildItem -LiteralPath $pdfDir -Filter *.pdf).Count) -ForegroundColor Green
}

Write-Host ""
if ($ok) {
    Write-Host "Environment is ready. Run:  .\tools\Start-Downloader.ps1" -ForegroundColor Green
} else {
    Write-Host "Environment has issues - fix the items in red above." -ForegroundColor Red
    exit 1
}
