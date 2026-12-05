@echo off
rem Double-clic : lance import-upload.ps1 (memes options)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0import-upload.ps1" %*
set "RC=%ERRORLEVEL%"
rem Garde la fenetre ouverte apres un double-clic depuis l explorateur
echo %cmdcmdline% | find /i "%~0" >nul && pause
exit /b %RC%
