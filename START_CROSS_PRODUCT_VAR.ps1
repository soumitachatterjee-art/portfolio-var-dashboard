$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot 'cross_product_var.py'
$alreadyRunning = Get-CimInstance Win32_Process | Where-Object {
    $_.Name -match '^python' -and $_.CommandLine -like '*cross_product_var.py*'
}
if ($alreadyRunning) {
    Write-Output ('Cross-product VaR writer is already running: ' + ($alreadyRunning.ProcessId -join ', '))
    return
}
$pythonExecutable = (& python -c 'import sys; print(sys.executable)').Trim()
$worker = Start-Process -FilePath $pythonExecutable `
    -ArgumentList @('-u', ('"{0}"' -f $scriptPath), '--publish', '--loop') `
    -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
    -RedirectStandardOutput (Join-Path $PSScriptRoot 'cross_product_var.stdout.log') `
    -RedirectStandardError (Join-Path $PSScriptRoot 'cross_product_var.stderr.log') -PassThru
Write-Output ('Cross-product VaR writer started. PID: ' + $worker.Id)
