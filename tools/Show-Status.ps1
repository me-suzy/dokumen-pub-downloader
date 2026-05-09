# Show-Status.ps1
# Prints a one-shot status report: counts from state.json + list of downloaded PDFs
# with their sizes. Use this any time to see how the project is progressing.
#
# Usage:
#     .\tools\Show-Status.ps1

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$stateFile   = Join-Path $projectRoot "state.json"
$pdfDir      = Join-Path $projectRoot "pdfs"

Write-Host ""
Write-Host "Project : $projectRoot" -ForegroundColor Cyan
Write-Host "PDFs    : $pdfDir" -ForegroundColor Cyan
Write-Host ""

if (Test-Path $stateFile) {
    $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json
    $processed = @($state.processed).Count
    $queue     = @($state.queue).Count
    $failed    = @($state.failed).Count
    $files     = @($state.downloaded_files).Count

    Write-Host ("State   : processed={0}  queue={1}  failed={2}  files_recorded={3}" -f $processed, $queue, $failed, $files) -ForegroundColor Green

    if ($failed -gt 0) {
        Write-Host ""
        Write-Host "Failed URLs:" -ForegroundColor Red
        $state.failed | ForEach-Object { Write-Host "  $_" }
    }
} else {
    Write-Host "No state.json yet (downloader has not run)." -ForegroundColor Yellow
}

if (Test-Path $pdfDir) {
    $pdfs = Get-ChildItem -LiteralPath $pdfDir -Filter *.pdf -ErrorAction SilentlyContinue
    Write-Host ""
    Write-Host ("Downloaded PDFs on disk: {0}" -f $pdfs.Count) -ForegroundColor Cyan
    if ($pdfs.Count -gt 0) {
        $totalMb = [math]::Round((($pdfs | Measure-Object -Property Length -Sum).Sum / 1MB), 1)
        Write-Host ("Total size            : {0} MB" -f $totalMb) -ForegroundColor Cyan
        Write-Host ""
        $pdfs | Sort-Object LastWriteTime -Descending | ForEach-Object {
            $sizeMb = [math]::Round($_.Length / 1MB, 1)
            "{0,8} MB   {1:yyyy-MM-dd HH:mm}   {2}" -f $sizeMb, $_.LastWriteTime, $_.Name
        }
    }
} else {
    Write-Host "No pdfs/ folder yet." -ForegroundColor Yellow
}

# Pending Chrome download (.crdownload) hint
if (Test-Path $pdfDir) {
    $pending = Get-ChildItem -LiteralPath $pdfDir -Filter *.crdownload -ErrorAction SilentlyContinue
    if ($pending) {
        Write-Host ""
        Write-Host "In-progress downloads:" -ForegroundColor Yellow
        $pending | ForEach-Object { "  {0,8} MB   {1}" -f ([math]::Round($_.Length / 1MB, 1)), $_.Name }
    }
}
