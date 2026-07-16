# Notebook always-on runbook

This runbook installs Clipia, Traço Urbano and the status page on a Windows
notebook without automatic login. Windows remains interactive while the
service account owns the WSL2 distribution and scheduled tasks.

## Runtime boundaries

- Repositories: `C:\Services\clipia`, `C:\Services\traco-urbano` and
  `C:\Services\status-page`.
- Private configuration: `C:\ProgramData\ClipiaAlwaysOn\secrets`.
- Active media: `C:\ProgramData\ClipiaAlwaysOn\data\media`.
- Local backups: `C:\ProgramData\ClipiaAlwaysOn\backups`.
- Only active media is shared as `ClipiaMedia`; databases, Redis, backups,
  source, logs and secrets are never shared.
- PostgreSQL, Redis, APIs and the operations companion listen on loopback.

The desktop worker must map `\\guileh\ClipiaMedia` with the dedicated SMB
account and set its `STORAGE_DIR` to that mapped path. The notebook uses the
local active-media path. Both workers therefore address the same job files
without sharing the repository.

## Private files

Copy `scripts/notebook/always-on.config.example.psd1` to
`C:\ProgramData\ClipiaAlwaysOn\secrets\always-on.psd1`, replace every
`CHANGE_ME`, and restrict the ACL to Administrators, SYSTEM and the service
account. Copy `scripts/notebook/docker.env.example` beside it as `docker.env`
and replace the database passwords. Neither private file belongs in Git.

The service account is denied local and Remote Desktop logon. To rotate its
password, stop the `AlwaysOn-*` tasks, set a new random local-user password,
update the private PSD1, and rerun `install-startup-tasks.ps1`; Task Scheduler
stores the old batch-logon credential until every task is registered again.
Keep an administrator account and the SSH key as the recovery path. To recover
the service account, reset its password from that administrator account and
repeat the same task-registration procedure; never enable automatic login.

Configure the status page's ignored `apps/api/.env` from its `.env.example`.
Its `config.yaml` already contains strict probes for Clipia, Traço, desktop,
backup and disk. Configure `rclone crypt` outside the repositories and point
`RCLONE_REMOTE` at that crypt remote; never point the archive job at the plain
Drive remote.

## Installation

Open an elevated PowerShell and run the entrypoints with `-WhatIf` first:

```powershell
$root = 'C:\Services\clipia'
$private = 'C:\ProgramData\ClipiaAlwaysOn\secrets\always-on.psd1'
& "$root\scripts\notebook\bootstrap-notebook.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\configure-storage-share.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\configure-cloudflare.ps1" -SecretsPath $private -WhatIf
& "$root\scripts\notebook\install-startup-tasks.ps1" -SecretsPath $private -WhatIf
```

After reviewing the output, repeat without `-WhatIf` in the same order. The
bootstrap creates an exclusive Windows service account, imports WSL2 under
that account, limits it to 6 GB and 4 CPUs, enables Docker Engine with systemd,
and changes only AC power behavior. The task installer uses password logon so
all services start at boot without an interactive session.

## Verification and cutover

Run the read-only smoke first:

```powershell
& "$root\scripts\notebook\smoke-always-on.ps1" -SecretsPath $private
```

Then run it once with `-AllowRenderTest` using the dedicated smoke account.
The cutover gate is complete only when Clipia login, a full Traço query, a
small notebook render, internal and external alerts, public `/kindle` denial,
150 GiB reserve, reboot without login and simultaneous use by another Windows
account all pass.

Do not remove the temporary LAN SSH firewall rule until Tailscale access is
verified after a reboot. Do not switch the tunnel DNS until the local smoke is
green. A failed upload, hash check or restore drill is a blocking failure and
must leave local media intact.

## Operations

- Archive runs daily and only purges files recorded as remotely verified.
- Backups run daily; restore drill runs every four weeks in an isolated path.
- Keep three verified local backup versions and 14 daily, 8 weekly and 12
  monthly remote versions.
- The operations companion is private on `127.0.0.1:8090`.
- `/kindle` is local only and refreshes every 60 seconds.
- Before testing Iris Xe Quick Sync, render the same reference through
  `libx264` and `h264_qsv`. Enable Quick Sync only if it is at least 30% faster
  and video, audio and subtitles match the reference checks.

Rollback is DNS/tunnel-first: restore the prior tunnel ingress, stop the
`AlwaysOn-*` scheduled tasks, and keep all local data. Never use `rclone sync`
or delete a local backup as part of rollback.
