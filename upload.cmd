@echo off
rem Double-click to run upload.ps1. Options are forwarded, as in upload.cmd --dry-run.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0upload.ps1" %*
set "RC=%ERRORLEVEL%"
rem Keep the window open after a double-click in File Explorer
echo %cmdcmdline% | find /i "%~0" >nul && pause
exit /b %RC%
