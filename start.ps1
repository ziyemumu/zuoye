param(
    [int]$Port = 8765,
    [switch]$NoOpen
)

$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot

$python = Get-Command python -ErrorAction SilentlyContinue
if (-not $python) {
    Write-Host '[SlowQuery Lab] 未找到 python，请安装 Python 3.9 或更高版本并加入 PATH。' -ForegroundColor Red
    exit 1
}

$env:PYTHONIOENCODING = 'utf-8'
$pyArgs = @('app.py', '--port', "$Port")
if (-not $NoOpen) { $pyArgs += '--open' }
& $python.Source @pyArgs
