# Repair-State.ps1
# Rebuilds state.json after a crash / corruption / manual intervention:
#   1. Re-syncs downloaded_files with what's actually on disk under pdfs\.
#   2. Optionally moves every URL from `failed` back into the queue (for retry).
#   3. Always writes UTF-8 *without* a BOM (Python rejects BOM-prefixed JSON).
#
# This delegates the actual rewrite to Python, which gets file encoding right
# without ceremony - keeps the recovery logic in one place.
#
# Usage:
#     .\tools\Repair-State.ps1                  # just refresh downloaded_files
#     .\tools\Repair-State.ps1 -RetryFailed     # also requeue the failed list

param(
    [switch]$RetryFailed
)

$ErrorActionPreference = "Stop"

$projectRoot = Split-Path -Parent $PSScriptRoot
$stateFile   = Join-Path $projectRoot "state.json"

if (-not (Test-Path $stateFile)) {
    Write-Host "No state.json to repair." -ForegroundColor Yellow
    exit 0
}

$retry = if ($RetryFailed) { "1" } else { "0" }

$pythonScript = @'
import json, os, sys
from pathlib import Path

retry_failed = sys.argv[1] == "1"
project = Path(sys.argv[2])
sf = project / "state.json"
pdf_dir = project / "pdfs"

raw = sf.read_text(encoding="utf-8-sig")  # tolerate any leftover BOM
s = json.loads(raw)
s.setdefault("processed", [])
s.setdefault("queue", [])
s.setdefault("failed", [])
s.setdefault("downloaded_files", [])

if retry_failed and s["failed"]:
    fails = list(s["failed"])
    s["processed"] = [u for u in s["processed"] if u not in fails]
    s["queue"]     = [u for u in s["queue"]     if u not in fails] + fails
    s["failed"]    = []
    print(f"requeued {len(fails)} failed url(s)")

if pdf_dir.is_dir():
    s["downloaded_files"] = sorted(p.name for p in pdf_dir.glob("*.pdf"))

sf.write_text(json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")
print(f"processed={len(s['processed'])}  queue={len(s['queue'])}  failed={len(s['failed'])}  files={len(s['downloaded_files'])}")
'@

$tmp = New-TemporaryFile
try {
    [System.IO.File]::WriteAllText($tmp.FullName, $pythonScript, (New-Object System.Text.UTF8Encoding $false))
    & python $tmp.FullName $retry $projectRoot
    if ($LASTEXITCODE -ne 0) {
        Write-Host "Python helper failed (exit $LASTEXITCODE)" -ForegroundColor Red
        exit 1
    }
} finally {
    Remove-Item $tmp.FullName -Force -ErrorAction SilentlyContinue
}
