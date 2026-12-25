$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1)
if (-not $Py) { $Py = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -First 1) }
if (-not $Py) { Write-Error "Python 3.9+ is required to run junie-acp-client.py"; exit 1 }
& $Py (Join-Path $ScriptDir "junie-acp-client.py") @args
exit $LASTEXITCODE
