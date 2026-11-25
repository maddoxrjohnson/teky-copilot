# One-time setup of Teky's second CI runner on this PC: a WSL distro "teky-ci" with Docker and the
# GitHub Actions runner, plus a desktop shortcut that turns it on and off. Run it in a normal
# PowerShell window: powershell -ExecutionPolicy Bypass -File install.ps1 [-Path E:\teky-ci]
# -Path is where the distro's disk goes (Docker images and caches grow it to ~15-25 GB).
# Safe to run again; it skips what is already done.
param([string]$Path = (Join-Path $env:LOCALAPPDATA 'teky-ci'))
$ErrorActionPreference = 'Stop'
# Windows PowerShell 5.1 may still default to TLS 1.0, which GitHub and Ubuntu's servers refuse.
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12

$distro = 'teky-ci'
$home_dir = [IO.Path]::GetFullPath($Path)
$image_base = 'https://cloud-images.ubuntu.com/wsl/releases/24.04/20240423'
$image_file = 'ubuntu-noble-wsl-amd64-wsl.rootfs.tar.gz'
# Plain text from wsl.exe instead of UTF-16.
$env:WSL_UTF8 = '1'

function Step($text) { Write-Host "==> $text" -ForegroundColor Cyan }
function Fail($text) { Write-Host "install: $text" -ForegroundColor Red; exit 1 }

function Wsl-Run([string[]]$a) {
  & wsl.exe @a
  if ($LASTEXITCODE -ne 0) { throw "wsl $($a -join ' ') failed (exit $LASTEXITCODE)" }
}

function Distro-Names {
  return (& wsl.exe -l -q) | ForEach-Object { ($_ -replace "`0", '').Trim() } | Where-Object { $_ }
}

function Distro-Exists { return (Distro-Names) -contains $distro }

function Default-Distro {
  $lxss = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
  $guid = (Get-ItemProperty -Path $lxss -Name DefaultDistribution -ErrorAction SilentlyContinue).DefaultDistribution
  if (-not $guid) { return $null }
  return (Get-ItemProperty -Path (Join-Path $lxss $guid) -Name DistributionName -ErrorAction SilentlyContinue).DistributionName
}

# The distro can't read Windows drives (bootstrap.sh turns that off), so the script goes in on
# stdin: LF line endings, UTF-8 without a BOM, written as bytes so PowerShell adds nothing.
function Run-Bootstrap([string]$phase, [string]$prefix = '') {
  $text = [IO.File]::ReadAllText((Join-Path $PSScriptRoot 'bootstrap.sh')) -replace "`r`n", "`n"
  $psi = New-Object System.Diagnostics.ProcessStartInfo
  $psi.FileName = 'wsl.exe'
  $psi.Arguments = "-d $distro -u root --cd ~ -e bash -s -- $phase"
  $psi.UseShellExecute = $false
  $psi.RedirectStandardInput = $true
  $p = [System.Diagnostics.Process]::Start($psi)
  $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes("`n" + $prefix + $text)
  $p.StandardInput.BaseStream.Write($bytes, 0, $bytes.Length)
  $p.StandardInput.Close()
  $p.WaitForExit()
  if ($p.ExitCode -ne 0) { throw "bootstrap.sh $phase failed (exit $($p.ExitCode))" }
}

Step 'Checking WSL'
$version = (& wsl.exe --version | Out-String) -replace "`0", ''
# The Store WSL prints "WSL version: 2.x" or later; the old inbox one has no --version.
if ($LASTEXITCODE -ne 0 -or $version -notmatch '(?m)^\s*WSL[^:\r\n]*:\s*(\d+)\.' -or [int]$Matches[1] -lt 2) {
  Fail "this needs WSL 2 from the Microsoft Store. Run 'wsl --update', then run this script again."
}

$registered = $false
$token_line = ''
if (Distro-Exists) {
  & wsl.exe -d $distro -u root --cd ~ -e test -f /home/ci/actions-runner/.runner
  $registered = ($LASTEXITCODE -eq 0)
}
if (-not $registered) {
  $secure = Read-Host 'Paste the registration token' -AsSecureString
  $token = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure))
  if (-not $token.Trim()) { Fail 'no token given' }
  # Goes in with the script on stdin, never on a command line or on disk.
  $token_line = "TEKY_RUNNER_TOKEN='$($token.Trim() -replace "'", "'\''")'`n"
}

if (Distro-Exists) {
  Step "Distro $distro already exists"
} else {
  # Next to the distro rather than in TEMP, so a full C: doesn't stop the download.
  $tmp = Join-Path $home_dir "download-$PID"
  New-Item -ItemType Directory -Force -Path $tmp | Out-Null
  $image = Join-Path $tmp $image_file
  Step "Downloading Ubuntu 24.04 for WSL (about 350 MB)"
  $ProgressPreference = 'SilentlyContinue'
  Invoke-WebRequest -UseBasicParsing -Uri "$image_base/$image_file" -OutFile $image
  $sums = (Invoke-WebRequest -UseBasicParsing -Uri "$image_base/SHA256SUMS").Content
  if ($sums -is [byte[]]) { $sums = [Text.Encoding]::ASCII.GetString($sums) }
  $line = $sums -split "`n" | Where-Object { $_ -match "\s\*?$([regex]::Escape($image_file))\s*$" }
  if (-not $line) { Fail "no checksum for $image_file in SHA256SUMS" }
  $want = ($line -split '\s+')[0].ToLower()
  $got = (Get-FileHash -Algorithm SHA256 -Path $image).Hash.ToLower()
  if ($got -ne $want) { Fail "checksum mismatch for $image_file (got $got, want $want)" }

  Step "Importing it as $distro into $home_dir"
  New-Item -ItemType Directory -Force -Path $home_dir | Out-Null
  Wsl-Run '--import', $distro, $home_dir, $image, '--version', '2'
  Remove-Item -Recurse -Force $tmp

  # WSL makes an imported distro the default when there was none; a plain `wsl` shouldn't open CI's.
  if ((Default-Distro) -eq $distro) {
    $other = Distro-Names | Where-Object { $_ -ne $distro -and $_ -notlike 'docker-desktop*' } | Select-Object -First 1
    if ($other) {
      Wsl-Run '--set-default', $other
      Write-Host "Kept $other as the default WSL distro."
    } else {
      Write-Host "Note: $distro is your only WSL distro, so a plain 'wsl' opens it. Installing another"
      Write-Host "(wsl --install Ubuntu) and 'wsl --set-default <name>' changes that."
    }
  }
}

Step 'Installing Docker and the ci user'
Run-Bootstrap 'system'

# wsl.conf turns systemd on, and Windows access off, only from the next start of the distro.
Step 'Restarting the distro with systemd'
Wsl-Run '--terminate', $distro

Step 'Installing the Actions runner'
Run-Bootstrap 'runner' $token_line

Step 'Adding the on/off shortcut to the desktop'
New-Item -ItemType Directory -Force -Path $home_dir | Out-Null
$toggle = Join-Path $home_dir 'toggle.ps1'
Copy-Item -Force (Join-Path $PSScriptRoot 'toggle.ps1') $toggle
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath('Desktop')) 'Teky CI on-off.lnk'))
$link.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$link.Arguments = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$toggle`""
$link.WorkingDirectory = $home_dir
$link.Description = 'Turn the Teky CI runner on or off'
$link.Save()

Step 'Turning the runner on'
& powershell.exe -NoProfile -ExecutionPolicy Bypass -File $toggle -On
if ($LASTEXITCODE -ne 0) { Fail 'the runner did not start; click the desktop shortcut to try again' }

Write-Host ''
Write-Host 'Done. Tell the agent: "done; runner gaming-pc registered with label teky-setup".' -ForegroundColor Green
Write-Host 'The "Teky CI on-off" shortcut on the desktop turns it on and off.'
