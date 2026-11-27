param(
    [string]$Resume = '',
    [switch]$Preview,
    [string[]]$Products = @()
)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$historyPython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
if (-not (Test-Path -LiteralPath $historyPython)) {
    $historyPython = (Get-Command python -ErrorAction Stop).Source
}
$historyDependencyPaths = @(
    (Join-Path $PSScriptRoot '.cache\provider_deps'),
    (Join-Path $PSScriptRoot '.cache\cleaning_deps')
)
if ($env:PYTHONPATH) { $historyDependencyPaths += $env:PYTHONPATH }
$env:PYTHONPATH = $historyDependencyPaths -join ';'
if (-not (Test-Path -LiteralPath 'refinitiv_refresh.local.json')) {
    Copy-Item -LiteralPath 'refinitiv_refresh.example.json' -Destination 'refinitiv_refresh.local.json'
}
$historyArguments = @('-u', (Join-Path $PSScriptRoot 'refresh_refinitiv_history.py'))
if (-not $Preview) { $historyArguments += '--apply' }
if ($Resume) { $historyArguments += @('--resume', $Resume) }
if ($Products.Count) { $historyArguments += '--products'; $historyArguments += $Products }
& $historyPython @historyArguments
exit $LASTEXITCODE
