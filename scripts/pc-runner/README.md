# CI runner on the gaming PC

A second self-hosted GitHub Actions runner, in its own WSL distro (`teky-ci`) on the Windows PC.
CI splits into two shards; while the PC is on it takes one of them, and when it's off the Mac mini
runs both. Nothing lives on the PC except the runner's own registration.

The distro is walled off from Windows: CI jobs can't start Windows programs or read `C:\`
(`/etc/wsl.conf` turns interop and drive mounts off). Windows can still run commands in it with
`wsl -d teky-ci`, which is how the install and the toggle work.

## Set it up (once)

1. Copy this folder (`install.ps1`, `bootstrap.sh`, `toggle.ps1`) anywhere on the PC.
2. In PowerShell run `wsl --version`. If it doesn't print a `WSL version:` line with 2.x or later,
   run `wsl --update` first.
3. Get a registration token (it's valid for an hour):
   `gh api -X POST repos/maddoxrjohnson/teky/actions/runners/registration-token --jq .token`
4. In a normal (not admin) PowerShell window, in this folder:
   `powershell -ExecutionPolicy Bypass -File install.ps1`, and paste the token when asked. To keep
   the distro off C: (it grows to ~15-25 GB), add `-Path E:\teky-ci`.
   It downloads Ubuntu 24.04 (checksum checked), installs Docker and the runner `gaming-pc` with
   the label `teky-setup`, and leaves it on. If WSL made `teky-ci` your default distro, it puts
   your other distro back as the default; if `teky-ci` is your only one, it says so, and a plain
   `wsl` opens it until you install another and `wsl --set-default` that.
5. Run the `runner-setup` workflow with label `teky-setup` to install CI's tools on it, then switch
   its labels to `teky` and `pc` so CI jobs can reach it.

## On and off

Double-click **Teky CI on-off** on the desktop. A notification says what it did.

- **On** starts the distro and the runner.
- **Off** lets the job in progress finish, then stops the runner and shuts the distro down, which
  frees its memory and CPU. Click again while it's finishing to stop at once; that job reruns on
  the Mac.
- After a reboot it stays off until you click.

## Remove it

1. Turn it off, then `wsl --unregister teky-ci` (deletes the distro and everything in it).
2. Delete `%LOCALAPPDATA%\teky-ci` and the desktop shortcut.
3. Remove the `gaming-pc` runner under the repo's Settings > Actions > Runners.
