<#
.SYNOPSIS
  wave-launch.ps1 - detached parallel subagent launch (Windows / PowerShell port).
.DESCRIPTION
  Standalone by default (requires only the sibling *-runner.ps1 scripts).
  Optionally integrates with the companion `agent-telemetry` skill when enabled
  (--telemetry, SUBAGENTS_TELEMETRY=1, or auto-detected when --context is provided).

  There is no silent permission default: pass either legacy --permission MODE or a
  normalized --security-profile/--security-json. Cancellation records cancel_requested,
  touches <export>.cancel, and reports confirmation honestly instead of equating local
  process exit with remote execution termination.
#>
Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptPath = $MyInvocation.MyCommand.Path
$Item = Get-Item -LiteralPath $ScriptPath -ErrorAction SilentlyContinue
if ($Item -and $Item.LinkType -and $Item.Target) {
  $Target = if ($Item.Target -is [array]) { $Item.Target[0] } else { $Item.Target }
  if (-not [System.IO.Path]::IsPathRooted($Target)) {
    $Target = Join-Path (Split-Path -Parent $ScriptPath) $Target
  }
  $ScriptPath = (Resolve-Path -LiteralPath $Target).Path
}
$ScriptDir = Split-Path -Parent $ScriptPath

if ($args -contains "--wait-any" -or $args -contains "--wait-all" -or $args -contains "--status") {
  $pyexe = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
  if (-not $pyexe) { $pyexe = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source) }
  if (-not $pyexe) { Write-Error "Python 3.9+ is required for wave-status"; exit 1 }
  & $pyexe (Join-Path $ScriptDir "wave-status") @args
  exit $LASTEXITCODE
}

# Manual arg parsing avoids param() intercepting subagent-style flags.
$ENGINE=""; $MODEL=""; $EFFORT=""; $WT=""; $TAG=""; $BRIEF=""
$ROLE="other"; $CAT="chore"; $CX="medium"; $CONTEXT=""
$PERM=""; $PERM_SET=$false; $SECPROFILE=""; $SECEXEC=""; $SECJSON=""
$SECPROFILE_SET=$false; $SECEXEC_SET=$false; $SECJSON_SET=$false
$DRY=$false; $TIMEOUT=""; $TELEMETRY_MODE=""

$i = 0
while ($i -lt $args.Count) {
  switch ($args[$i]) {
    "--engine"        { $ENGINE=$args[$i+1];  $i+=2; continue }
    "--model"         { $MODEL=$args[$i+1];   $i+=2; continue }
    "--effort"        { $EFFORT=$args[$i+1];  $i+=2; continue }
    "--worktree"      { $WT=$args[$i+1];      $i+=2; continue }
    "--tag"           { $TAG=$args[$i+1];     $i+=2; continue }
    "--brief"         { $BRIEF=$args[$i+1];   $i+=2; continue }
    "--role"          { $ROLE=$args[$i+1];    $i+=2; continue }
    "--task-category" { $CAT=$args[$i+1];     $i+=2; continue }
    "--complexity"    { $CX=$args[$i+1];      $i+=2; continue }
    "--context"       { $CONTEXT=$args[$i+1]; $i+=2; continue }
    "--permission"    { $PERM=$args[$i+1]; $PERM_SET=$true; $i+=2; continue }
    "--security-profile" { $SECPROFILE=$args[$i+1]; $SECPROFILE_SET=$true; $i+=2; continue }
    "--security-execution" { $SECEXEC=$args[$i+1]; $SECEXEC_SET=$true; $i+=2; continue }
    "--security-json" { $SECJSON=$args[$i+1]; $SECJSON_SET=$true; $i+=2; continue }
    "--timeout"       { $TIMEOUT=$args[$i+1]; $i+=2; continue }
    "--telemetry"     { $TELEMETRY_MODE="on"; $i+=1; continue }
    "--no-telemetry"  { $TELEMETRY_MODE="off";$i+=1; continue }
    "--dry-run"       { $DRY=$true;           $i+=1; continue }
    "-h"              { Get-Help $MyInvocation.MyCommand.Path; exit 0 }
    "--help"          { Get-Help $MyInvocation.MyCommand.Path; exit 0 }
    default           { Write-Error "unknown flag: $($args[$i])"; exit 2 }
  }
}

foreach ($req in @(
  @("--engine", $ENGINE),
  @("--model", $MODEL),
  @("--worktree", $WT),
  @("--tag", $TAG),
  @("--brief", $BRIEF)
)) {
  if (-not $req[1]) { Write-Error "missing required $($req[0])"; exit 2 }
}
if ($TAG -notmatch '^[a-zA-Z0-9._-]+$') { Write-Error "tag must be filesystem-safe ([a-zA-Z0-9._-]+)"; exit 2 }
if (-not (Test-Path -PathType Container $WT)) { Write-Error "worktree missing: $WT"; exit 2 }
if (-not (Test-Path -PathType Leaf $BRIEF)) { Write-Error "brief missing: $BRIEF"; exit 2 }
if ($TIMEOUT -and ($TIMEOUT -notmatch '^[0-9]+$')) { Write-Error "--timeout must be a positive integer (seconds)"; exit 2 }
if ($SECPROFILE_SET -and -not $SECPROFILE) { Write-Error "--security-profile requires a non-empty value"; exit 2 }
if ($SECEXEC_SET -and -not $SECEXEC) { Write-Error "--security-execution requires a non-empty value"; exit 2 }
if ($SECJSON_SET -and -not $SECJSON) { Write-Error "--security-json requires a non-empty value"; exit 2 }
if ($SECEXEC -and -not $SECPROFILE -and -not $SECJSON) { Write-Error "--security-execution requires --security-profile or --security-json"; exit 2 }
if ($SECPROFILE -and $SECJSON) { Write-Error "--security-profile and --security-json are mutually exclusive"; exit 2 }
if (($SECPROFILE -or $SECJSON) -and $PERM_SET) { Write-Error "ambiguous security configuration: pass either --permission or --security-profile/--security-json, not both"; exit 2 }
if (-not $PERM_SET -and -not $SECPROFILE -and -not $SECJSON) { Write-Error "missing explicit security configuration: pass --permission MODE for legacy provider semantics or --security-profile PROFILE"; exit 2 }
if ($PERM_SET -and -not $PERM) { Write-Error "--permission requires a non-empty mode"; exit 2 }

$RunnerDir = if ($env:SUBAGENTS_RUNNER_DIR) { $env:SUBAGENTS_RUNNER_DIR } else { $ScriptDir }
$RUNNER = Join-Path $RunnerDir "$ENGINE-runner.ps1"
if (-not (Test-Path $RUNNER)) { Write-Error "runner missing: $RUNNER"; exit 2 }

$pyexe = (Get-Command python3 -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source)
if (-not $pyexe) { $pyexe = (Get-Command python -ErrorAction SilentlyContinue | Select-Object -First 1 -ExpandProperty Source) }
if (-not $pyexe) { Write-Error "Python 3.9+ is required for security preflight and lifecycle journaling"; exit 2 }
& $pyexe -I -c "import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)" 2>$null
if ($LASTEXITCODE -ne 0) { Write-Error "Python 3.9+ is required for security preflight and lifecycle journaling"; exit 2 }

$IsWin = $env:OS -eq "Windows_NT" -or [System.IO.Path]::DirectorySeparatorChar -eq '\'
$HOME_DIR = if ($IsWin) { $env:USERPROFILE } else { $env:HOME }
$TMP = if ($env:SUBAGENTS_STAGE_DIR) { $env:SUBAGENTS_STAGE_DIR.TrimEnd('\','/') } else { [System.IO.Path]::GetTempPath().TrimEnd('\','/') }
if (-not (Test-Path -PathType Container $TMP)) { New-Item -ItemType Directory -Force -Path $TMP | Out-Null }

# Normalized security preflight is synchronous: failure means no worker process/thread is created.
if ($SECPROFILE -or $SECJSON) {
  $secArgs = @("check","--engine",$ENGINE,"--cwd",$WT)
  if ($SECPROFILE) { $secArgs += @("--profile",$SECPROFILE) }
  if ($SECEXEC) { $secArgs += @("--execution",$SECEXEC) }
  if ($SECJSON) { $secArgs += @("--security-json",$SECJSON) }
  $secErr = Join-Path $TMP "security-preflight-$([guid]::NewGuid().ToString('N')).tmp"
  & $pyexe (Join-Path $ScriptDir "security_policy.py") @secArgs 2>$secErr | Out-Null
  if ($LASTEXITCODE -ne 0) {
    if (Test-Path $secErr) { Get-Content -LiteralPath $secErr -Raw | Write-Host -ForegroundColor Red }
    Remove-Item -Force -ErrorAction SilentlyContinue $secErr
    Write-Error "security preflight failed; worker was not launched"
    exit 2
  }
  Remove-Item -Force -ErrorAction SilentlyContinue $secErr
}

function Find-TelemetryRunner {
  if ($env:AGENT_TELEMETRY_RUNNER -and (Test-Path -PathType Leaf $env:AGENT_TELEMETRY_RUNNER)) {
    return $env:AGENT_TELEMETRY_RUNNER
  }
  $candidates = @(
    (Join-Path $ScriptDir "../../agent-telemetry/scripts/agent-telemetry-runner.ps1"),
    (Join-Path $HOME_DIR ".agents/skills/agent-telemetry/scripts/agent-telemetry-runner.ps1")
  )
  foreach ($cand in $candidates) {
    if (Test-Path -PathType Leaf $cand) { return (Resolve-Path $cand).Path }
  }
  $cmd = Get-Command "agent-telemetry" -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($cmd) { return $cmd.Source }
  return $null
}

if (-not $TELEMETRY_MODE) {
  switch ($env:SUBAGENTS_TELEMETRY) {
    { $_ -in @("1","true","yes","on") }  { $TELEMETRY_MODE = "on" }
    { $_ -in @("0","false","no","off") } { $TELEMETRY_MODE = "off" }
    ""                                   { $TELEMETRY_MODE = "auto" }
    $null                                { $TELEMETRY_MODE = "auto" }
    default { Write-Error "invalid SUBAGENTS_TELEMETRY value: $($env:SUBAGENTS_TELEMETRY) (use 0 or 1)"; exit 2 }
  }
}

$SR = $null
$USE_TELEMETRY = $false
switch ($TELEMETRY_MODE) {
  "on" {
    $SR = Find-TelemetryRunner
    if (-not $SR) { Write-Error "telemetry requested but agent-telemetry runner not found (set AGENT_TELEMETRY_RUNNER or pass --no-telemetry)"; exit 2 }
    if (-not $CONTEXT) { Write-Error "missing required --context when telemetry is enabled"; exit 2 }
    $USE_TELEMETRY = $true
  }
  "off" {
    $USE_TELEMETRY = $false
  }
  "auto" {
    if ($CONTEXT) {
      $SR = Find-TelemetryRunner
      if ($SR) { $USE_TELEMETRY = $true }
    }
  }
}

# devin takes its effort from the model name; its runner rejects -E.
$PASS_EFFORT = ""
$RECORDED_EFFORT = if ($EFFORT) { $EFFORT } else { "default" }
if ($ENGINE -eq "devin") {
  $PASS_EFFORT = ""
  $EMBEDDED = ""
  if ($MODEL -match "@([a-z]+)$" -and @("low","medium","high","xhigh","max") -contains $Matches[1]) {
    $EMBEDDED = $Matches[1]
  }
  if (-not $EMBEDDED) {
    foreach ($e in @("xhigh","high","medium","low","max")) {
      if ($MODEL.EndsWith("-$e")) { $EMBEDDED = $e; break }
    }
  }
  $RECORDED_EFFORT = if ($EMBEDDED) { $EMBEDDED } else { "embedded" }
} elseif ($EFFORT) {
  $PASS_EFFORT = $EFFORT
}

$STAGE = Join-Path $TMP "subagent-$TAG"
$REPORT = "$STAGE.report.md"
$WAVE_INDEX = if ($env:WAVE_INDEX) { $env:WAVE_INDEX } else { Join-Path $TMP "subagent-wave-index.tsv" }

if ($USE_TELEMETRY) {
  $RID = (& $SR begin --provider $ENGINE --model $MODEL --effort $RECORDED_EFFORT --session-mode ephemeral --role $ROLE --task-category $CAT --complexity $CX --context $CONTEXT -C $WT | Select-Object -First 1).Trim()
  if (-not $RID) { Write-Error "telemetry begin returned no rid"; exit 2 }
} else {
  $stamp = [DateTime]::UtcNow.ToString("yyyyMMddTHHmmssZ")
  $hex = "{0:x4}" -f (Get-Random -Minimum 0 -Maximum 65536)
  $RID = "r-$stamp-$hex"
}

# Acquire the atomic per-tag dispatch lock before touching shared report/meta files.
if (-not $DRY) {
  $acqArgs = @("acquire","--stage-dir",$TMP,"--tag",$TAG,"--engine",$ENGINE,"--rid",$RID)
  if ($USE_TELEMETRY) { $acqArgs += "--no-reuse" }
  $acqOut = & $pyexe (Join-Path $ScriptDir "wave-lifecycle") @acqArgs
  if ($LASTEXITCODE -ne 0) {
    Write-Host ($acqOut -join "`n")
    Write-Host "once you know the worker is gone: wave-lifecycle release --stage-dir '$TMP' --tag '$TAG'"
    Write-Error "could not acquire the lane lock for '$TAG' (active or uncertain worker, or the error above); refusing dispatch"
    if ($USE_TELEMETRY) { & $SR abandon --id $RID *>$null }
    exit 2
  }
  try {
    $acq = $acqOut | ConvertFrom-Json
    if ($acq.rid) { $RID = [string]$acq.rid }
  } catch {}
}

$EXPORT = "$STAGE-$RID.export.json"
$LOG = "$STAGE-$RID.runner.log"
$DONE = "$STAGE-$RID.done"
$TMARK = "$STAGE-$RID.timeout"
$CLOSEOUT = "$STAGE-$RID.closeout.ps1"
if (-not $DRY) {
  Remove-Item -Force -ErrorAction SilentlyContinue $EXPORT,"$EXPORT.dispatched",$LOG,$DONE,$REPORT,$TMARK
}

$INBAND_TIMEOUT = ""
$WATCHDOG = ""
if ($TIMEOUT) {
  if ($ENGINE -eq "junie") {
    $INBAND_TIMEOUT = $TIMEOUT
    $WATCHDOG = [string]([int]$TIMEOUT + 120)
  } else {
    $WATCHDOG = $TIMEOUT
  }
}

function Sq([string]$s) {
  if ($null -eq $s) { return "''" }
  return "'" + ($s -replace "'", "''") + "'"
}

$useTelLiteral = if ($USE_TELEMETRY) { '$true' } else { '$false' }
$srLiteral = Sq ([string]$SR)

$argLines = @(
  "`$runnerArgs = @('ephemeral','-m',$(Sq $MODEL))"
)
if ($PASS_EFFORT) {
  $argLines += "`$runnerArgs += @('-E',$(Sq $PASS_EFFORT))"
}
if ($INBAND_TIMEOUT) {
  $argLines += "`$runnerArgs += @('--timeout',$(Sq $INBAND_TIMEOUT))"
}
if ($SECPROFILE -or $SECJSON) {
  if ($SECPROFILE) { $argLines += "`$runnerArgs += @('--security-profile',$(Sq $SECPROFILE))" }
  if ($SECEXEC) { $argLines += "`$runnerArgs += @('--security-execution',$(Sq $SECEXEC))" }
  if ($SECJSON) { $argLines += "`$runnerArgs += @('--security-json',$(Sq $SECJSON))" }
} else {
  $argLines += "`$runnerArgs += @('-p',$(Sq $PERM))"
}
$argLines += "`$runnerArgs += @('-C',$(Sq $WT),'-f',$(Sq $BRIEF),'--export=' + `$EXPORT)"
$verbosityVar = switch ($ENGINE) {
  { $_ -in @("claude","gemini","capy","opencode") } { "$($ENGINE.ToUpperInvariant())_SUBAGENT_VERBOSITY" }
  { $_ -in @("codex","devin","junie") }             { "$($ENGINE.ToUpperInvariant())_VERBOSITY" }
}
if ($verbosityVar) {
  $argLines += "if (-not `$env:$verbosityVar) { `$env:$verbosityVar = '1' }"
}
$argBlock = $argLines -join "`n"

$closeoutBody = @"
`$ErrorActionPreference = 'Continue'
`$rc = 0
`$RUNNER = $(Sq $RUNNER)
`$WT = $(Sq $WT)
`$TAG = $(Sq $TAG)
`$RID = $(Sq $RID)
`$ENGINE = $(Sq $ENGINE)
`$EXPORT = $(Sq $EXPORT)
`$REPORT = $(Sq $REPORT)
`$LOG = $(Sq $LOG)
`$DONE = $(Sq $DONE)
`$TMARK = $(Sq $TMARK)
`$WATCHDOG = $(Sq $WATCHDOG)
`$USE_TELEMETRY = $useTelLiteral
`$SR = $srLiteral
`$STAGE_DIR = $(Sq $TMP)
`$PYLIFE = $(Sq $pyexe)
`$LIFECYCLE = $(Sq (Join-Path $ScriptDir "wave-lifecycle"))
`$env:SUBAGENT_DISPATCH_ID = `$RID

# Terminal sentinels make closeout non-reentrant; re-running a completed script must
# not spawn a duplicate worker.
if ((Test-Path `$DONE) -and ((Get-Content -LiteralPath `$DONE -Raw -ErrorAction SilentlyContinue) -match '(?m)^rc=')) { exit 0 }

function Life-Record {
  & `$PYLIFE `$LIFECYCLE record --stage-dir `$STAGE_DIR --tag `$TAG --engine `$ENGINE --rid `$RID @args >`$null 2>&1
}
function Life-Release {
  & `$PYLIFE `$LIFECYCLE release --stage-dir `$STAGE_DIR --tag `$TAG --engine `$ENGINE --rid `$RID >`$null 2>&1
}
# Claiming the prepared journal is single-use; re-executing a crashed closeout must
# never spawn a duplicate worker.
& `$PYLIFE `$LIFECYCLE claim --stage-dir `$STAGE_DIR --tag `$TAG --engine `$ENGINE --rid `$RID --closeout-pid `$PID >`$null 2>&1
if (`$LASTEXITCODE -ne 0) { exit 0 }
$argBlock

Remove-Item -Force -ErrorAction SilentlyContinue `$TMARK
`$psExe = (Get-Process -Id `$PID).Path
`$spParams = @{
  FilePath = `$psExe
  ArgumentList = (@('-NoProfile','-ExecutionPolicy','Bypass','-File',`$RUNNER) + `$runnerArgs)
  PassThru = `$true
  RedirectStandardOutput = `$LOG
  RedirectStandardError = "`$LOG.err"
}
if (`$env:OS -eq 'Windows_NT') { `$spParams['WindowStyle'] = 'Hidden' }
`$proc = Start-Process @spParams
Life-Record --state running --runner-pid `$proc.Id --export `$EXPORT --done `$DONE

`$wdog = `$null
if (`$WATCHDOG) {
  `$wdog = Start-Job -ScriptBlock {
    param(`$pid2, `$tmark2, `$cancel2, `$secs, `$pylife2, `$lifecycle2, `$stage2, `$tag2, `$engine2, `$rid2)
    Start-Sleep -Seconds `$secs
    New-Item -ItemType File -Force -Path `$tmark2 | Out-Null
    & `$pylife2 `$lifecycle2 record --stage-dir `$stage2 --tag `$tag2 --engine `$engine2 --rid `$rid2 --cancellation cancel_requested >`$null 2>&1
    New-Item -ItemType File -Force -Path `$cancel2 | Out-Null
    Start-Sleep -Seconds 20
    `$still = Get-Process -Id `$pid2 -ErrorAction SilentlyContinue
    if (`$still) {
      if (`$env:OS -eq 'Windows_NT') { & taskkill /PID `$pid2 /T /F 2>`$null | Out-Null }
      else { Stop-Process -Id `$pid2 -Force -ErrorAction SilentlyContinue }
    }
  } -ArgumentList `$proc.Id, `$TMARK, "`$EXPORT.cancel", ([int]`$WATCHDOG), `$PYLIFE, `$LIFECYCLE, `$STAGE_DIR, `$TAG, `$ENGINE, `$RID
}

`$proc.WaitForExit()
`$rc = `$proc.ExitCode
if (`$wdog) {
  Stop-Job `$wdog -ErrorAction SilentlyContinue
  Remove-Job `$wdog -Force -ErrorAction SilentlyContinue
}
if (Test-Path "`$LOG.err") {
  Get-Content -LiteralPath "`$LOG.err" -Raw -ErrorAction SilentlyContinue | Add-Content -LiteralPath `$LOG -Encoding utf8
  Remove-Item -Force -ErrorAction SilentlyContinue "`$LOG.err"
}

`$cancel_requested = 'no'
if ((Test-Path `$TMARK) -or (Test-Path "`$EXPORT.cancel")) { `$cancel_requested = 'yes' }
`$interrupted = 'no'
`$remote_status = 'not_applicable'
if ((Test-Path `$EXPORT) -and (Get-Item `$EXPORT).Length -gt 0) {
  try {
    `$exp = Get-Content -LiteralPath `$EXPORT -Raw | ConvertFrom-Json
    if (`$exp.interrupted) { `$interrupted = 'yes' }
    if (`$ENGINE -eq 'capy') {
      `$remote_status = 'unknown'
      if (`$exp.provider_meta -and `$exp.provider_meta.status) { `$remote_status = [string]`$exp.provider_meta.status }
    }
  } catch {}
}
if (`$ENGINE -eq 'capy') {
  # The thread runs in the cloud, so only its own status (or never dispatching) proves it stopped.
  if (`$remote_status -in @('idle','archived')) { `$execution_state = 'stopped' }
  elseif (`$remote_status -in @('running','working','active')) { `$execution_state = 'running' }
  elseif (-not (Test-Path "`$EXPORT.dispatched") -and -not (Test-Path `$EXPORT)) { `$execution_state = 'stopped' }
  else { `$execution_state = 'unknown' }
  if (`$cancel_requested -eq 'no') { `$cancellation = 'not_requested' }
  elseif (`$execution_state -eq 'stopped') { `$cancellation = 'cancellation_confirmed' }
  else { `$cancellation = 'cancellation_failed' }
} elseif (`$cancel_requested -eq 'no') {
  `$cancellation = 'not_requested'
  `$execution_state = 'stopped'
} elseif (`$interrupted -eq 'yes') {
  `$cancellation = 'cancellation_confirmed'
  `$execution_state = 'stopped'
} else {
  `$cancellation = 'cancellation_failed'
  `$execution_state = 'unknown'
}

`$report_source = 'none'
if ((Test-Path `$REPORT) -and (Get-Item `$REPORT).Length -gt 0) {
  `$report_source = 'worker'
} elseif (`$rc -eq 0 -and (Test-Path `$EXPORT) -and (Get-Item `$EXPORT).Length -gt 0) {
  `$pycode = @'
import json, os, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
text = d.get("text") or ""
if d.get("isError") or not text.strip():
    sys.exit(1)
with os.fdopen(os.open(sys.argv[2], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
    f.write(text)
'@
  `$tmpcode = [System.IO.Path]::GetTempFileName() + '.py'
  Set-Content -Path `$tmpcode -Value `$pycode -Encoding ascii
  & `$PYLIFE -I `$tmpcode `$EXPORT `$REPORT 2>>`$LOG
  if (`$LASTEXITCODE -eq 0) { `$report_source = 'final-answer' }
  Remove-Item -Force -ErrorAction SilentlyContinue `$tmpcode
}

`$quota_refused = 'no'
`$QUOTA = @()
if (`$rc -eq 75) {
  `$quota_refused = 'yes'
  `$QUOTA = @('--quota-refused')
}

if (`$USE_TELEMETRY) {
  if ((Test-Path `$EXPORT) -and (Get-Item `$EXPORT).Length -gt 0) {
    `$FROM_REPORT = @()
    if ((Test-Path `$REPORT) -and (Get-Item `$REPORT).Length -gt 0) { `$FROM_REPORT = @('--from-report', `$REPORT) }
    & `$SR finish --id `$RID -C `$WT --export="`$EXPORT" @FROM_REPORT @QUOTA *>>`$LOG
    if (`$LASTEXITCODE -eq 0) { `$closeout = 'finished' } else { `$closeout = 'finish_failed' }
  } else {
    & `$SR abandon --id `$RID @QUOTA *>>`$LOG
    if (`$LASTEXITCODE -eq 0) { `$closeout = 'abandoned' } else { `$closeout = 'abandon_failed' }
  }
} else {
  `$closeout = 'standalone'
}

`$thit = 'no'
if ((Test-Path `$TMARK) -or `$rc -eq 124) { `$thit = 'yes' }
`$execution_scope = 'local'
if (`$ENGINE -eq 'capy') { `$execution_scope = 'remote' }
`$final_state = 'completed'
if (`$execution_state -ne 'stopped') { `$final_state = 'remote_unknown' }
Life-Record --state `$final_state --cancellation `$cancellation --execution `$execution_state --remote-status `$remote_status --execution-scope `$execution_scope --local-observer-exited yes
`$sentinel = "rid=`$RID`ntag=`$TAG`nrc=`$rc`ncloseout=`$closeout`ntimeout_hit=`$thit`nquota_refused=`$quota_refused`nexport=`$EXPORT`nreport=`$REPORT`nreport_source=`$report_source`nlog=`$LOG`ncancellation=`$cancellation`nexecution_state=`$execution_state`nremote_status=`$remote_status`nexecution_scope=`$execution_scope`nlocal_observer_exited=yes`n"
Set-Content -Path "`$DONE.tmp" -Value `$sentinel -Encoding ascii
Move-Item -Force -LiteralPath "`$DONE.tmp" -Destination `$DONE
if (`$final_state -eq 'completed') { Life-Release }
else { Add-Content -LiteralPath `$LOG -Value "capy thread state is `$execution_state; lane lock kept. Once it is gone: wave-lifecycle release --stage-dir '`$STAGE_DIR' --tag '`$TAG'" }
"@
Set-Content -Path $CLOSEOUT -Value $closeoutBody -Encoding ascii

$MODE_LABEL = if ($USE_TELEMETRY) { "telemetry" } else { "standalone" }

if ($DRY) {
  Write-Output "dry run: rid=$RID mode=$MODE_LABEL closeout=$CLOSEOUT"
  if ($USE_TELEMETRY) {
    Write-Output "NOTE: rid $RID is pending - close it: $SR abandon --id $RID"
  }
  exit 0
}

$metaObj = [ordered]@{
  rid              = $RID
  tag              = $TAG
  engine           = $ENGINE
  model            = $MODEL
  effort           = $RECORDED_EFFORT
  permission       = if ($PERM) { $PERM } else { $null }
  securityProfile  = if ($SECPROFILE) { $SECPROFILE } else { $null }
  securityExecution= if ($SECEXEC) { $SECEXEC } else { $null }
  securityJson     = if ($SECJSON) { $SECJSON } else { $null }
  worktree         = $WT
  startedAtUnix    = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
  export           = $EXPORT
  report           = $REPORT
  log              = $LOG
  done             = $DONE
  dispatchState    = "prepared"
}
$metaJson = $metaObj | ConvertTo-Json -Depth 4
Set-Content -Path "$STAGE-$RID.meta.json" -Value $metaJson -Encoding utf8
Set-Content -Path "$STAGE.meta.json" -Value $metaJson -Encoding utf8

# Write-ahead index before spawning; the lifecycle journal makes an interrupted launch visible.
Add-Content -Path $WAVE_INDEX -Value "$RID`t$TAG`t$DONE`t$WT"

# Detached launch: callers piping our output must not block on the worker.
$psExeOuter = (Get-Process -Id $PID).Path
$outerParams = @{ FilePath = $psExeOuter; ArgumentList = @("-NoProfile","-ExecutionPolicy","Bypass","-File",$CLOSEOUT) }
if ($env:OS -eq "Windows_NT") { $outerParams["WindowStyle"] = "Hidden" }
Start-Process @outerParams | Out-Null
Write-Output "launched rid=$RID mode=$MODE_LABEL tag=$TAG done=$DONE"
