# Turns Teky's CI runner on this PC on or off; the "Teky CI on-off" desktop shortcut runs it.
# Off waits for the job in progress to finish; a second click while it waits stops at once.
# -On only turns it on (install.ps1 uses it).
param([switch]$On)
$ErrorActionPreference = 'Stop'

$distro = 'teky-ci'
$unit = 'actions.runner.maddoxrjohnson-teky.gaming-pc.service'
$dir = Join-Path $env:LOCALAPPDATA $distro
$marker = Join-Path $dir 'draining'
$keepalive_pid = Join-Path $dir 'keepalive.pid'
$env:WSL_UTF8 = '1'

Add-Type -AssemblyName System.Windows.Forms, System.Drawing

function Notify($text) {
  $icon = New-Object System.Windows.Forms.NotifyIcon
  $icon.Icon = [System.Drawing.SystemIcons]::Information
  $icon.Visible = $true
  $icon.ShowBalloonTip(5000, 'Teky CI', $text, [System.Windows.Forms.ToolTipIcon]::Info)
  # The balloon disappears with the icon, so keep it up long enough to read.
  Start-Sleep -Seconds 5
  $icon.Dispose()
}

function Wsl-Root([string[]]$a) {
  $out = & wsl.exe -d $distro -u root --cd ~ -e @a
  return @{ code = $LASTEXITCODE; out = (($out | Out-String) -replace "`0", '').Trim() }
}

function Distro-Running {
  # Listing running distros never starts one.
  $names = (& wsl.exe -l --running -q) | ForEach-Object { ($_ -replace "`0", '').Trim() }
  return $names -contains $distro
}

function Runner-On {
  return (Distro-Running) -and (Wsl-Root 'systemctl', 'is-active', $unit).out -eq 'active'
}

function Job-Running {
  return (Wsl-Root 'pgrep', '-f', 'Runner.Worker').code -eq 0
}

# Saved with its start time, so a reused process id never matches.
function Save-Proc($file, $p) {
  Set-Content -Path $file -Value "$($p.Id) $($p.StartTime.Ticks)"
}

function Proc-Alive($file) {
  if (-not (Test-Path $file)) { return $null }
  $id, $ticks = (Get-Content $file -Raw).Trim() -split ' '
  $p = Get-Process -Id ([int]$id) -ErrorAction SilentlyContinue
  if ($p -and "$($p.StartTime.Ticks)" -eq $ticks) { return $p }
  return $null
}

function Turn-On {
  if (-not (Proc-Alive $keepalive_pid)) {
    # WSL shuts an idle distro down after a while; this process keeps it up.
    $p = Start-Process wsl.exe -ArgumentList '-d', $distro, '-u', 'ci', '--cd', '~', '-e', 'sleep', 'infinity' `
      -WindowStyle Hidden -PassThru
    Save-Proc $keepalive_pid $p
  }
  Wsl-Root 'systemctl', 'is-system-running', '--wait' | Out-Null
  $r = Wsl-Root 'systemctl', 'start', $unit
  if ($r.code -ne 0) { throw "could not start the runner: $($r.out)" }
  Notify 'Teky CI: on'
}

function Turn-Off {
  if (Distro-Running) { Wsl-Root 'systemctl', 'stop', $unit | Out-Null }
  $p = Proc-Alive $keepalive_pid
  if ($p) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
  Remove-Item $keepalive_pid -ErrorAction SilentlyContinue
  & wsl.exe --terminate $distro | Out-Null
}

New-Item -ItemType Directory -Force -Path $dir | Out-Null
$mutex = New-Object System.Threading.Mutex($false, 'Local\TekyCiToggle')
function Lock {
  try { [void]$mutex.WaitOne() } catch [System.Threading.AbandonedMutexException] {}
}

try {
  # A click while an earlier click waits for the job: stop now.
  $drainer = Proc-Alive $marker
  if ($drainer -and -not $On) {
    Stop-Process -Id $drainer.Id -Force -ErrorAction SilentlyContinue
    Lock
    try { Turn-Off } finally { Remove-Item $marker -ErrorAction SilentlyContinue; $mutex.ReleaseMutex() }
    Notify 'Teky CI: stopped now; the job will rerun on the Mac'
    exit 0
  }
  Remove-Item $marker -ErrorAction SilentlyContinue

  Lock
  try {
    $is_on = Runner-On
    if ($On -or -not $is_on) {
      if (-not $is_on) { Turn-On } else { Notify 'Teky CI: on' }
      exit 0
    }
    if (-not (Job-Running)) {
      Turn-Off
      Notify 'Teky CI: off'
      exit 0
    }
    Save-Proc $marker (Get-Process -Id $PID)
  } finally { $mutex.ReleaseMutex() }

  Notify 'Teky CI: finishing the current job, then off'
  # A job GitHub hands over between the last check and the stop gets cancelled; it reruns on the Mac.
  while ($true) {
    Start-Sleep -Seconds 10
    Lock
    try {
      if (-not (Distro-Running) -or -not (Job-Running)) {
        Turn-Off
        Remove-Item $marker -ErrorAction SilentlyContinue
        break
      }
    } finally { $mutex.ReleaseMutex() }
  }
  Notify 'Teky CI: off'
} catch {
  Notify "Teky CI: something went wrong: $($_.Exception.Message)"
  exit 1
}
