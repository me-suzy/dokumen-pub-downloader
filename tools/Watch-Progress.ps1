# Watch-Progress.ps1
# Live tail of the project state. Refreshes every $RefreshSec seconds and
# prints a fresh snapshot (state counts + most recent downloads). Press Ctrl+C
# to stop. Useful while Start-Downloader.ps1 is running in another window.
#
# Usage:
#     .\tools\Watch-Progress.ps1
#     .\tools\Watch-Progress.ps1 -RefreshSec 10

param(
    [int]$RefreshSec = 5
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$stateFile   = Join-Path $projectRoot "state.json"
$pdfDir      = Join-Path $projectRoot "pdfs"

while ($true) {
    Clear-Host
    Write-Host ("dokumen.pub downloader  -  {0:yyyy-MM-dd HH:mm:ss}" -f (Get-Date)) -ForegroundColor Cyan
    Write-Host ("project: {0}" -f $projectRoot) -ForegroundColor DarkGray
    Write-Host ""

    if (Test-Path $stateFile) {
        try {
            $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
            Write-Host ("processed: {0,4}   queue: {1,4}   failed: {2,4}" -f `
                @($state.processed).Count, @($state.queue).Count, @($state.failed).Count) -ForegroundColor Green

            if (@($state.queue).Count -gt 0) {
                Write-Host ""
                Write-Host "next in queue:" -ForegroundColor Yellow
                $state.queue | Select-Object -First 3 | ForEach-Object { "  $_" }
            }
        } catch {
            Write-Host "(state.json is being written - retry in $RefreshSec sec)" -ForegroundColor DarkYellow
        }
    } else {
        Write-Host "(no state.json yet)" -ForegroundColor DarkYellow
    }

    if (Test-Path $pdfDir) {
        $pdfs    = @(Get-ChildItem -LiteralPath $pdfDir -Filter *.pdf -ErrorAction SilentlyContinue)
        $pending = @(Get-ChildItem -LiteralPath $pdfDir -Filter *.crdownload -ErrorAction SilentlyContinue)

        Write-Host ""
        Write-Host ("PDFs on disk: {0}" -f $pdfs.Count) -ForegroundColor Cyan
        $pdfs | Sort-Object LastWriteTime -Descending | Select-Object -First 5 | ForEach-Object {
            $sizeMb = [math]::Round($_.Length / 1MB, 1)
            "  {0,8} MB   {1:HH:mm:ss}   {2}" -f $sizeMb, $_.LastWriteTime, $_.Name
        }

        if ($pending.Count -gt 0) {
            Write-Host ""
            Write-Host "downloading now:" -ForegroundColor Yellow
            $pending | ForEach-Object {
                $sizeMb = [math]::Round($_.Length / 1MB, 1)
                "  {0,8} MB   {1}" -f $sizeMb, $_.Name
            }
        }
    }

    Write-Host ""
    Write-Host "(refreshing every $RefreshSec sec - Ctrl+C to stop)" -ForegroundColor DarkGray
    Start-Sleep -Seconds $RefreshSec
}
