<#
.SYNOPSIS
    Set up live-dictation: virtualenv, dependencies, model, and an optional logon task.

.DESCRIPTION
    Run from the repo folder. Creates .venv, installs the streaming engine, downloads the model
    (about 1.2 GB) so the first hotkey press is instant, and optionally registers a scheduled task
    so the daemon is always running.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File install.ps1
    powershell -ExecutionPolicy Bypass -File install.ps1 -NoTask
    powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall
#>
param(
    [switch]$NoTask,        # set up the virtualenv but do not register the scheduled task
    [switch]$Uninstall,     # remove the scheduled task (leaves the virtualenv and the model)
    [string]$TaskName = 'Live Dictation'
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$venv = Join-Path $root '.venv'
$py   = Join-Path $venv 'Scripts\python.exe'
$pyw  = Join-Path $venv 'Scripts\pythonw.exe'

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Warn($text) { Write-Host "    $text" -ForegroundColor Yellow }

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Step "Removing the '$TaskName' scheduled task"
        Stop-ScheduledTask   -TaskName $TaskName -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    } else {
        Warn "No '$TaskName' task registered."
    }
    if (Test-Path $py) { & $py (Join-Path $root 'live.py') --quit 2>$null }
    Write-Host "Done. The virtualenv and the downloaded model were left in place." -ForegroundColor Green
    return
}

# ---- prerequisites --------------------------------------------------------
Step 'Checking prerequisites'
$python = (Get-Command python -ErrorAction SilentlyContinue).Source
if (-not $python) { throw "Python 3.10+ is required and 'python' is not on PATH." }
$version = & python -c "import sys; print('%d.%d' % sys.version_info[:2])"
if ([version]$version -lt [version]'3.10') { throw "Python $version found; 3.10 or newer is required." }
Write-Host "    Python $version"

if (-not (Get-Command ffmpeg -ErrorAction SilentlyContinue)) {
    throw "ffmpeg is required and is not on PATH. Install it (winget install Gyan.FFmpeg) and reopen the terminal."
}
Write-Host '    ffmpeg found'

# ---- virtualenv -----------------------------------------------------------
if (-not (Test-Path $py)) {
    Step 'Creating the virtualenv'
    & python -m venv $venv
} else {
    Step 'Virtualenv already exists'
}

Step 'Installing dependencies'
& $py -m pip install --disable-pip-version-check --quiet --upgrade pip
& $py -m pip install --disable-pip-version-check -r (Join-Path $root 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }

# ---- model ----------------------------------------------------------------
Step 'Downloading the streaming model (about 1.2 GB, once)'
& $py -c @'
from huggingface_hub import snapshot_download
p = snapshot_download('csukuangfj/sherpa-onnx-nemotron-speech-streaming-en-0.6b-2026-01-14')
print('    model at', p)
from huggingface_hub import hf_hub_download
print('    vad   at', hf_hub_download('istupakov/silero-vad-onnx', 'silero_vad.onnx'))
'@
if ($LASTEXITCODE -ne 0) { throw 'Model download failed.' }

# ---- scheduled task -------------------------------------------------------
if (-not $NoTask) {
    Step "Registering the '$TaskName' scheduled task"

    # A <Repetition> nested inside a <LogonTrigger> is accepted, displays correctly, and never
    # repeats. The watchdog has to be its own TimeTrigger. IgnoreNew means the repeat is free:
    # the daemon's single-instance lock declines the extra launch.
    $start = (Get-Date).AddMinutes(1).ToString('yyyy-MM-ddTHH:mm:ss')
    $user  = "$env:USERDOMAIN\$env:USERNAME"
    $xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Live dictation daemon: Win+Alt+H streams speech into the focused text box.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>$user</UserId>
    </LogonTrigger>
    <TimeTrigger>
      <StartBoundary>$start</StartBoundary>
      <Enabled>true</Enabled>
      <Repetition>
        <Interval>PT5M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </TimeTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$user</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$pyw</Command>
      <Arguments>"$(Join-Path $root 'live.py')" --run</Arguments>
      <WorkingDirectory>$root</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    }
    Register-ScheduledTask -TaskName $TaskName -Xml $xml | Out-Null
    Start-ScheduledTask -TaskName $TaskName

    $info = Get-ScheduledTaskInfo -TaskName $TaskName
    if (-not $info.NextRunTime) {
        Warn 'The task registered but reports no next run time -- the watchdog trigger did not take.'
    }
    Write-Host "    registered; next watchdog run $($info.NextRunTime)"
} else {
    Step 'Skipping the scheduled task (-NoTask)'
    Write-Host "    start it yourself with:  $pyw live.py --run"
}

Write-Host ''
Write-Host 'Ready. Press Win+Alt+H in any text box and start talking.' -ForegroundColor Green
Write-Host "  status:   $py live.py --status"
Write-Host "  stop:     $py live.py --quit"
Write-Host "  remove:   powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall"
