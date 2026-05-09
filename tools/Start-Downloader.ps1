# Start-Downloader.ps1
# Launches dokumen_downloader.py in a new visible PowerShell window so you can
# watch the live log while it runs. Pass an optional seed URL as the first arg.
#
# Usage:
#     .\tools\Start-Downloader.ps1
#     .\tools\Start-Downloader.ps1 "https://dokumen.pub/some-book.html"

param(
    [string]$SeedUrl = ""
)

$ErrorActionPreference = "Stop"

# Resolve the project root regardless of where this script is invoked from
$projectRoot = Split-Path -Parent $PSScriptRoot
$script     = Join-Path $projectRoot "dokumen_downloader.py"

if (-not (Test-Path $script)) {
    Write-Host "ERROR: dokumen_downloader.py not found at $script" -ForegroundColor Red
    exit 1
}

$argList = @("-u", "`"$script`"")
if ($SeedUrl) {
    $argList += "`"$SeedUrl`""
}

Write-Host "Launching downloader from: $projectRoot" -ForegroundColor Cyan
if ($SeedUrl) { Write-Host "Seed URL : $SeedUrl" -ForegroundColor Cyan }

Start-Process -FilePath "python" `
    -ArgumentList $argList `
    -WorkingDirectory $projectRoot `
    -WindowStyle Normal
