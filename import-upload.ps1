# Import du vol, puis (apres appui sur Entree) montage et upload YouTube.
# Les options sont passees a l'upload, ex. .\import-upload.ps1 --unlisted
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader import
if ($LASTEXITCODE -ne 0) {
    Write-Host ""
    Write-Host "Import failed: nothing will be uploaded." -ForegroundColor Red
    exit $LASTEXITCODE
}

Write-Host ""
Write-Host "Import done. You can unplug the drone and remove the SD card." -ForegroundColor Green
Read-Host "Press Enter to start the edit and the YouTube upload (Ctrl+C to stop here)" | Out-Null

uv run fpv-uploader run @args
exit $LASTEXITCODE
