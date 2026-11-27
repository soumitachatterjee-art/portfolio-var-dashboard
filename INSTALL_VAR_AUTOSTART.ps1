$ErrorActionPreference = 'Stop'
$pythonExecutable = (& python -c 'import sys; print(sys.executable)').Trim()
$powershellExecutable = (Get-Command powershell.exe).Source
$watcher = Join-Path $PSScriptRoot 'WATCH_VAR_WRITERS.ps1'
if (-not (Test-Path -LiteralPath $pythonExecutable -PathType Leaf)) {
    throw 'Python executable is unavailable'
}
if (-not (Test-Path -LiteralPath $watcher -PathType Leaf)) {
    throw 'VAR supervisor script is unavailable'
}
$arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}" -PythonExecutable "{1}"' -f $watcher, $pythonExecutable
$startupFolder = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startupFolder 'VAR Writers.lnk'
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($shortcutPath)
$shortcut.TargetPath = $powershellExecutable
$shortcut.Arguments = $arguments
$shortcut.WorkingDirectory = $PSScriptRoot
$shortcut.Description = 'Start and monitor Fed Funds and inter-product VaR writers'
$shortcut.WindowStyle = 7
$shortcut.Save()
Start-Process -FilePath $powershellExecutable -ArgumentList $arguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden
Write-Output ('Installed Windows sign-in startup: ' + $shortcutPath)
