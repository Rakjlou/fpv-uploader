# Importe un vol : blackbox du drone (USB) + video de la carte SD, dans videos/vol_...
# Exemples :  .\import.ps1          (import, puis efface la carte SD et la flash du drone)
#             .\import.ps1 --keep   (n'efface rien)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader import @args
exit $LASTEXITCODE
