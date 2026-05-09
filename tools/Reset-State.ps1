# Reset-State.ps1
# Selectively wipes parts of the project state so you can start fresh or retry.
# Default behaviour archives the current state.json (with a timestamp) before
# clearing - never destructive on first call.
#
# Usage:
#     .\tools\Reset-State.ps1                # archive + remove state.json
#     .\tools\Reset-State.ps1 -ClearQueue    # keep processed list, just clear queue
#     .\tools\Reset-State.ps1 -ClearFailed   # move failed URLs back into the queue
#     .\tools\Reset-State.ps1 -DeletePdfs    # ALSO delete every file under pdfs\

param(
    [switch]$ClearQueue,
    [switch]$ClearFailed,
    [switch]$DeletePdfs
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$stateFile   = Join-Path $projectRoot "state.json"
$pdfDir      = Join-Path $projectRoot "pdfs"

# IMPORTANT: PowerShell 5.1's "Set-Content -Encoding UTF8" prepends a BOM, which
# the Python downloader rejects (treats the file as unreadable and starts fresh).
# Write through .NET so we get UTF-8 *without* a BOM.
function Save-StateFile {
    param([Parameter(Mandatory)] $State, [Parameter(Mandatory)][string] $Path)
    $json = $State | ConvertTo-Json -Depth 10
    [System.IO.File]::WriteAllText($Path, $json, (New-Object System.Text.UTF8Encoding $false))
}

if (-not (Test-Path $stateFile)) {
    Write-Host "No state.json to reset." -ForegroundColor Yellow
} else {
    if ($ClearQueue -or $ClearFailed) {
        $state = Get-Content -LiteralPath $stateFile -Raw -Encoding UTF8 | ConvertFrom-Json

        if ($ClearFailed) {
            $movedBack = @($state.failed)
            if ($movedBack.Count -gt 0) {
                $state.queue = @($state.queue) + $movedBack
                $state.failed = @()
                # also drop them from processed so they get retried
                $state.processed = @($state.processed | Where-Object { $movedBack -notcontains $_ })
                Write-Host ("Moved {0} failed URLs back into the queue." -f $movedBack.Count) -ForegroundColor Green
            } else {
                Write-Host "No failed URLs to requeue." -ForegroundColor Yellow
            }
        }

        if ($ClearQueue) {
            $cleared = @($state.queue).Count
            $state.queue = @()
            Write-Host ("Cleared {0} queued URLs." -f $cleared) -ForegroundColor Green
        }

        Save-StateFile -State $state -Path $stateFile
    } else {
        $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
        $bak   = Join-Path $projectRoot ("state.{0}.bak.json" -f $stamp)
        Copy-Item -LiteralPath $stateFile -Destination $bak
        Remove-Item -LiteralPath $stateFile -Force
        Write-Host ("Archived state.json -> {0}" -f $bak) -ForegroundColor Green
        Write-Host "state.json removed; the next run will start from scratch." -ForegroundColor Green
    }
}

if ($DeletePdfs) {
    if (Test-Path $pdfDir) {
        $pdfs = Get-ChildItem -LiteralPath $pdfDir -Filter *.pdf -ErrorAction SilentlyContinue
        $count = @($pdfs).Count
        if ($count -gt 0) {
            $pdfs | Remove-Item -Force
            Write-Host ("Deleted {0} PDF file(s) from {1}" -f $count, $pdfDir) -ForegroundColor Green
        } else {
            Write-Host "No PDF files to delete." -ForegroundColor Yellow
        }
    }
}
