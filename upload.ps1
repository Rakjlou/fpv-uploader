# Lance fpv-uploader sur les vidéos de videos/.
# Exemples :  .\upload.ps1            (upload réel, public)
#             .\upload.ps1 --dry-run  (montage local seulement)
#             .\upload.ps1 --unlisted
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader run @args
exit $LASTEXITCODE
