<#
.SYNOPSIS
  claude-runner.ps1 - Native PowerShell shim for running the Claude Code CLI as an autonomous subagent.
.DESCRIPTION
  Delegates verbatim arguments to claude-client.py, which invokes the native claude executable
  in stream-json print mode. Intentionally omits [CmdletBinding()] / param() so PowerShell
  common parameters (-v/-Verbose, -e/-ErrorAction) never intercept or reject subagent flags.
#>

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ClientScript = Join-Path $ScriptDir "claude-client.py"

$PythonExe = $env:PYTHON_BIN
$PrefixArgs = @()

if (-not $PythonExe) {
  $py3 = Get-Command python3 -ErrorAction SilentlyContinue
  if ($py3) {
    $PythonExe = $py3.Source
  } else {
    $py = Get-Command python -ErrorAction SilentlyContinue
    if ($py) {
      $PythonExe = $py.Source
    } else {
      $pyLauncher = Get-Command py -ErrorAction SilentlyContinue
      if ($pyLauncher) {
        $PythonExe = $pyLauncher.Source
        $PrefixArgs = @("-3")
      }
    }
  }
}

if (-not $PythonExe) {
  Write-Error "Python 3.9+ is required to run claude-client.py"
  exit 1
}

& $PythonExe @PrefixArgs -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
if ($LASTEXITCODE -ne 0) {
  Write-Error "Python 3.9+ is required (found '$PythonExe'). Set PYTHON_BIN to a Python 3.9+ interpreter."
  exit 1
}

$prevPythonUtf8 = $env:PYTHONUTF8
$env:PYTHONUTF8 = "1"
try {
  if ($MyInvocation.ExpectingInput) {
    $prevOutEnc = $OutputEncoding
    $OutputEncoding = [System.Text.UTF8Encoding]::new($false)
    try {
      $input | & $PythonExe @PrefixArgs $ClientScript @args
    } finally {
      $OutputEncoding = $prevOutEnc
    }
  } else {
    & $PythonExe @PrefixArgs $ClientScript @args
  }
  exit $LASTEXITCODE
} finally {
  if ($null -eq $prevPythonUtf8) {
    Remove-Item Env:PYTHONUTF8 -ErrorAction SilentlyContinue
  } else {
    $env:PYTHONUTF8 = $prevPythonUtf8
  }
}
