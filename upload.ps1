# Run fpv-uploader on the videos in videos/.
# Examples  .\upload.ps1            (upload publicly)
#           .\upload.ps1 --dry-run  (render locally)
#           .\upload.ps1 --unlisted
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader run @args
exit $LASTEXITCODE
