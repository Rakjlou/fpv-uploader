# Open the fpv-uploader interactive menu.
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = 'utf-8'

uv run fpv-uploader tui @args
exit $LASTEXITCODE
