@echo off
rem Double-click to run import-upload.ps1. Command-line options are forwarded.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0import-upload.ps1" %*
set "RC=%ERRORLEVEL%"
rem Keep the window open after a double-click in File Explorer
echo %cmdcmdline% | find /i "%~0" >nul && pause
exit /b %RC%
