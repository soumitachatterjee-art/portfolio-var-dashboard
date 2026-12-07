param(
    [string]$PythonExecutable = '',
    [switch]$Once
)

$ErrorActionPreference = 'Stop'
$supervisorLog = Join-Path $PSScriptRoot 'var_autostart.log'
$supervisorMutex = New-Object System.Threading.Mutex($false, 'Local\Axxela_VAR_WriterSupervisor')
$ownsMutex = $false

function Write-SupervisorLog([string]$Message) {
    Add-Content -LiteralPath $supervisorLog -Value ('[{0}] {1}' -f (Get-Date -Format o), $Message)
}

try {
    try { $ownsMutex = $supervisorMutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $ownsMutex = $true }
    if (-not $ownsMutex) { return }

    if (-not $PythonExecutable) {
        $PythonExecutable = (& python -c 'import sys; print(sys.executable)').Trim()
    }
    if (-not (Test-Path -LiteralPath $PythonExecutable -PathType Leaf)) {
        throw 'Configured Python executable is unavailable'
    }
    $writers = @(
        @{ Script = 'var_live_daemon.py'; Arguments = @(); Log = 'var_daemon' },
        @{ Script = 'cross_product_var.py'; Arguments = @('--publish', '--loop'); Log = 'cross_product_var' },
        @{ Script = 'account_var_db.py'; Arguments = @('--apply', '--loop'); Log = 'account_var_db';
           RequiredFiles = @('var_results_db.local.json', 'reports/account_var/publication.json') }
    )
    Write-SupervisorLog ('Supervisor started. PID: {0}' -f $PID)
    do {
        foreach ($writer in $writers) {
            try {
                $scriptName = $writer.Script
                # The DB writer is enabled only after an explicit successful
                # first publication has created its receipt on this machine.
                if ($writer.RequiredFiles) {
                    $missingFiles = @($writer.RequiredFiles | Where-Object {
                        -not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $_) -PathType Leaf)
                    })
                    if ($missingFiles.Count) { continue }
                }
                $running = Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" |
                    Where-Object { $_.CommandLine -match ('(?i)(?:[\\/\s\x22]|^)' + [regex]::Escape($scriptName) + '(?:[\s\x22]|$)') }
                if ($running) { continue }

                $scriptPath = Join-Path $PSScriptRoot $scriptName
                if (-not (Test-Path -LiteralPath $scriptPath -PathType Leaf)) {
                    throw ('Writer script is unavailable: ' + $scriptName)
                }
                # Keep the previous run's logs before Start-Process replaces them.
                foreach ($suffix in @('stdout', 'stderr')) {
                    $logPath = Join-Path $PSScriptRoot ($writer.Log + '.' + $suffix + '.log')
                    if (Test-Path -LiteralPath $logPath) {
                        Copy-Item -LiteralPath $logPath -Destination ($logPath + '.previous') -Force
                    }
                }
                $launchArguments = @('-u', ('"{0}"' -f $scriptPath)) + $writer.Arguments
                $worker = Start-Process -FilePath $PythonExecutable -ArgumentList $launchArguments `
                    -WorkingDirectory $PSScriptRoot -WindowStyle Hidden `
                    -RedirectStandardOutput (Join-Path $PSScriptRoot ($writer.Log + '.stdout.log')) `
                    -RedirectStandardError (Join-Path $PSScriptRoot ($writer.Log + '.stderr.log')) -PassThru
                Write-SupervisorLog ('Started {0}. PID: {1}' -f $scriptName, $worker.Id)
            }
            catch {
                Write-SupervisorLog ('Writer start failed: {0} ({1}); retrying next check' -f $writer.Script, $_.Exception.GetType().Name)
            }
        }
        if (-not $Once) { Start-Sleep -Seconds 30 }
    } while (-not $Once)
}
finally {
    if ($ownsMutex) { $supervisorMutex.ReleaseMutex() }
    $supervisorMutex.Dispose()
}
