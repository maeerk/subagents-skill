# opencode-runner.ps1 - Windows wrapper for opencode-client.py
$ErrorActionPreference = 'Stop'
$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } elseif (Get-Command python3 -ErrorAction SilentlyContinue) { 'python3' } elseif (Get-Command python -ErrorAction SilentlyContinue) { 'python' } else { throw 'Python 3.9+ is required' }
& $python (Join-Path $scriptDir 'opencode-client.py') @args
exit $LASTEXITCODE
