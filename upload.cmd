@echo off
rem Double-clic : lance upload.ps1 (memes options, ex. upload.cmd --dry-run)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0upload.ps1" %*
set "RC=%ERRORLEVEL%"
rem Garde la fenetre ouverte apres un double-clic depuis l explorateur
echo %cmdcmdline% | find /i "%~0" >nul && pause
exit /b %RC%
