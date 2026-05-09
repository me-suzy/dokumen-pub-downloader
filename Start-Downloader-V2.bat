@echo off
REM Double-click this file to launch the V2 downloader (compress mirror with
REM 6-min timeout + dokumen.pub-direct fallback that needs you to tick the
REM captcha in the open Chrome window when the primary path stalls).

cd /d "%~dp0"

title dokumen.pub downloader (V2)

echo.
echo === dokumen.pub downloader (V2 - with captcha fallback) ===
echo project : %CD%
echo.
echo If a book gets stuck for 6 minutes on the compress mirror, the script
echo will fall back to dokumen.pub's own download page and pause for you to
echo tick "I'm not a robot" + click DOWNLOAD ORIGINAL PDF in Chrome.
echo.

python -u dokumen_downloader-V2.py %*
set "RC=%ERRORLEVEL%"

echo.
if "%RC%"=="0" (
    echo === finished cleanly ===
) else (
    echo === exited with code %RC% ===
)
echo.
pause
