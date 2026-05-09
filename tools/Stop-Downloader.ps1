# Stop-Downloader.ps1
# Kills any running dokumen_downloader.py + chromedriver.exe processes.
# Useful when the script is stuck or you want to interrupt without Ctrl+C.
#
# Usage:
#     .\tools\Stop-Downloader.ps1

$ErrorActionPreference = "SilentlyContinue"

$killed = 0

Get-CimInstance Win32_Process -Filter "Name='python.exe'" |
    Where-Object { $_.CommandLine -match "dokumen_downloader\.py" } |
    ForEach-Object {
        Write-Host "killing python.exe PID $($_.ProcessId) (downloader)" -ForegroundColor Yellow
        Stop-Process -Id $_.ProcessId -Force
        $killed++
    }

Get-Process -Name chromedriver -ErrorAction SilentlyContinue | ForEach-Object {
    Write-Host "killing chromedriver.exe PID $($_.Id)" -ForegroundColor Yellow
    Stop-Process -Id $_.Id -Force
    $killed++
}

if ($killed -eq 0) {
    Write-Host "No downloader processes were running." -ForegroundColor Green
} else {
    Write-Host "Stopped $killed process(es)." -ForegroundColor Green
}
