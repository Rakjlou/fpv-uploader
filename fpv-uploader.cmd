@echo off
rem Double-click to run fpv-uploader.ps1. Command-line options are forwarded.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0fpv-uploader.ps1" %*
set "RC=%ERRORLEVEL%"
rem Keep the window open after a failed launch from File Explorer.
if "%RC%"=="0" exit /b %RC%
echo %cmdcmdline% | find /i "%~0" >nul && pause
exit /b %RC%
