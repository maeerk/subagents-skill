# capy-runner.ps1 - Windows wrapper for capy-client.py
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } elseif (Get-Command python3 -ErrorAction SilentlyContinue) { 'python3' } elseif (Get-Command python -ErrorAction SilentlyContinue) { 'python' } else { throw 'Python 3.9+ is required' }
& $python (Join-Path $scriptDir 'capy-client.py') @args
exit $LASTEXITCODE
