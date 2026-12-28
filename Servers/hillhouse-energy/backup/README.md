# Optional encrypted Energy backup

This optional module adapts the original Hillhouse backup: mount a selected external SSD, make a **consistent online Grafana SQLite backup** and a native InfluxDB OSS v2 backup, store both and the selected project files in an authenticated, encrypted Restic repository, check the repository and unmount the drive. The original implementation worked on the author's Pi and external exFAT SSD; this portable installer has mock tests and a real SQLite consistency test, but its Docker/Restic/removable-device deployment and full application restore still require acceptance on a fresh Pi.

This is not a full Raspberry Pi operating-system or Homebridge backup. It does not collect SSH/WireGuard keys, Bluetooth pairing, Homebridge data, device inventory or unrelated folders. It never partitions or formats a drive, does not alter fstab, and does not change an existing backup installation.

## Install after Energy works

Run the optional step from the Energy wizard, or select the same path manually:

```sh
./install.sh --check
sudo apt install restic
./install.sh --energy-dir "$HOME/hillhouse/monitoring"
```

The check tests configuration, simulated safe mount/unmount, Restic selection, token-file use and an actual SQLite backup from a live WAL database. It does not run Docker or touch any disk.

The installer requires a working Energy deployment and Docker, an existing, trusted exFAT or ext4 filesystem with a unique UUID and at least 20 GiB free, and more than 4 GiB free at `/var/tmp` (large databases may need substantially more). It lists block-device labels/UUIDs without reading your private files. Select **only** the intended backup drive. It must not be mounted already or shared by another active backup.

The wizard asks for the filesystem UUID, verifies its type and label, chooses a new repository directory (default `Hillhouse-energy-backup/repo`) or explicitly reuses an existing encrypted Restic repository, asks a daily time in the Pi's local timezone (default 04:15), optionally includes an explicitly selected Intercom installation, and asks for the Restic password without echo after a separate installation confirmation. A new password must be at least 16 characters, and repeated exactly. Keep a second copy of this password **outside the Pi and the backup disk**. The disk is never reformatted.

New and existing repository choices are deliberately separate. If the selected new directory already exists, installation fails without overwriting it. If the first backup fails after repository creation, review the error; the new repository may remain, and a subsequent attempt can explicitly reuse it with the original password. Do not initialize over an existing repository.

The first backup checks all repository data and restores two sample files (Grafana SQLite backup and manifest) into an isolated temporary directory for hash verification. Only after first-backup success does the installer create the unique service/timer and protected configuration. Existing original Hillhouse backup timers, portable backup files or mounted drives are refused rather than replaced.

## Included scope and exclusions

- Selected Energy installation directory, including its private runtime configuration and secret files.
- Grafana's consistent SQLite backup obtained through Python's SQLite online backup API (not a copy of the running database or WAL); Grafana plugin directory when present.
- Native InfluxDB backup using exactly the local InfluxDB container's image, its container network, and a read-only mount of the local operator-token file. Credentials are not interpolated into host command arguments. Native backup manifest and gzip archives must be present and checked.
- Optionally selected Intercom installation directory, including the bridge source, Compose/configuration, secrets and image archive if one has been exported. This does **not** include Homebridge's own configuration or the live camera recordings.
- A per-backup private manifest recording application paths, runtime backup settings, exact Docker image IDs and the scope. Recovery script captured with the manifest.

The native database dumps are staged in a root-private temporary directory at `/var/tmp/hillhouse-backup-stage-*`; data is removed when the temporary context closes. A forced power failure may leave a staging directory; inspect any such leftover carefully before deleting only the intended stale directory. The raw live InfluxDB/Grafana database volumes are not backed up as database files. Do not store unrelated documents in a selected project directory if they should not be included in this encrypted repository.

Data from the selected project directories (including the Influx operator token and any selected Intercom SIP/MJPEG secrets) is protected by Restic's repository encryption. **Do not share the restored files or plaintext staging data publicly.** The Restic password file is intentionally excluded from the backup because it is needed before recovery. No database or local secrets are sent to any external service.

## Mount and scheduled operation

The service owns a private mountpoint, mounts the selected filesystem on demand with `nodev,nosuid,noexec` (and exFAT root-only mount permissions), checks the mounted UUID, and unmounts after backup. It refuses already-mounted disks, noncanonical/symlink mountpoints or repository directories, wrong filesystem/label, and an ambiguous cloned UUID. Do not manually mount the backup drive during a running job; safely disconnect it only when the job has finished and the filesystem is unmounted.

```sh
systemctl list-timers hillhouse-energy-backup.timer
sudo systemctl start hillhouse-energy-backup.service
sudo journalctl -u hillhouse-energy-backup.service -n 40 --no-pager
/usr/local/sbin/hillhouse-energy-backup.py status
```

Configuration and the password file are root-owned and mode 0600 below `/etc/hillhouse-energy-backup/`. The service and timer are `hillhouse-energy-backup.service` / `hillhouse-energy-backup.timer`. It marks a backup successful only after repository checks and successful unmount. An unprivileged status reader can use `/var/lib/hillhouse-energy-backup/status.json` and the timestamp of `last-ok`; these contain no passwords/token values. A stale marker (>30 hours for a daily backup), failed systemd service, or not-active timer indicates a backup that needs attention. When backup was not selected, Energy's health monitor should report it as not configured rather than as an error.

The installer enables the timer at the selected daily local time (persistent catch-up after reboot). There is **no automatic deletion or prune**. The existing production retention policy is available for read-only review:

```sh
sudo /usr/local/sbin/hillhouse-energy-backup.py retention-plan
```

This shows Restic's 14 daily, 8 weekly, 24 monthly, 20 yearly policy, filtered to the Energy backup tag and grouped by host/tags. Do not run destructive `restic forget --prune` against an existing repository without reviewing the exact deletions and checking other backups. Monitor free space.

## Read-only checks and isolated recovery

On the installed Pi:

```sh
sudo /usr/local/sbin/hillhouse-energy-backup.py list
sudo /usr/local/sbin/hillhouse-energy-backup.py check
sudo /usr/local/sbin/hillhouse-energy-backup.py check --read-data
sudo /usr/local/sbin/hillhouse-energy-backup.py restore latest --target "$HOME/energy-restore-review"
```

The target must be a **new, absolute directory outside the live applications**. Read operations mount the disk read-only (ext4 additionally uses `noload` to avoid journal replay) and use Restic's no-lock mode; the module's own lock prevents concurrent local operations. Never share this disk between active backup readers/writers on different hosts. Specify a verified snapshot ID instead of `latest` when needed. Restore recovers files under their original relative directory hierarchy inside the new target, not over the running service.

### Recovery after loss of the Pi

A new Pi (or trusted Linux recovery computer) does not need the old Energy installation, Docker stack, local backup configuration or timer to extract the files. Install Restic, use this release's script, and supply the correct original UUID, repository directory and saved password:

```sh
sudo python3 -I -B ./secure-backup.py recover --list
sudo python3 -I -B ./secure-backup.py recover --snapshot latest --target /root/energy-restore-review
```

This mounts the disk read-only, chooses only snapshots tagged `hillhouse-energy`, and restores into a protected new directory. It does not create a service, new repository, or config/password file on the recovery machine. The recovered path below `var/tmp/hillhouse-backup-stage-*/` contains `manifest.json`, `grafana.db` and `influx/`. Locate the recovered Energy project under its original path inside the target and keep its secrets private.

**Application recovery is a separate, controlled operation.** Recreate the Energy stack with the recorded application versions or images, using unused ports and empty disposable test volumes first. Restore Grafana's SQLite database while the test Grafana service is stopped, preserving volume ownership/permissions; verify its database and dashboards before considering a live migration. Restore InfluxDB through its [native restore procedure](https://docs.influxdata.com/influxdb/v2/admin/backup-restore/restore/) for the installed version, not by replacing a running engine directory. Full restores can overwrite authentication metadata; InfluxDB 2.9+ hashed token backups require the original operator token for recovery. The encrypted selected Energy project contains its operator-token file; keep it private and do not pass its literal value in a shared command. Do not run a full restore on a populated live database.

The image IDs in the manifest identify which container versions produced the database dumps. Images are not automatically exported by this backup; retain offline image archives separately if offline restoration is essential. The included Intercom module documents its dedicated image export; if saved inside the selected project directory, Restic includes that archive. The first-install sample restore validates repository extraction, **not** a complete application migration. Test the latter on a disposable container/Pi before relying on disaster recovery.

See [Restic restore documentation](https://restic.readthedocs.io/en/stable/050_restore.html) and [InfluxDB native backup documentation](https://docs.influxdata.com/influxdb/v2/admin/backup-restore/backup/) for version-specific details.
