@echo off
REM Double-click this file to launch the dokumen.pub downloader.
REM It runs dokumen_downloader.py from this folder and keeps the window
REM open at the end so you can read the final summary.

REM Anchor the working directory to wherever this .bat lives, regardless of
REM where it is invoked from (Explorer, shortcut, scheduled task, ...).
cd /d "%~dp0"

title dokumen.pub downloader

echo.
echo === dokumen.pub downloader ===
echo project : %CD%
echo.

REM -u disables stdout buffering so progress lines appear in real time.
REM Pass an optional seed URL as the first argument:
REM     Start-Downloader.bat "https://dokumen.pub/some-book.html"
python -u dokumen_downloader.py %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo === finished cleanly ===
) else (
    echo === exited with code %RC% ===
)
echo.
pause
