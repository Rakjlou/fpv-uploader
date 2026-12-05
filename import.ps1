# Import blackbox logs over USB and the SD card video into videos/flight_<timestamp>.
# Examples  .\import.ps1          (import, then delete the SD card video and erase the drone's blackbox flash)
#           .\import.ps1 --keep   (preserve both originals)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader import @args
exit $LASTEXITCODE
