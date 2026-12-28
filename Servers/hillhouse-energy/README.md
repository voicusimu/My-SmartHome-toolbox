# Hillhouse Energy — portable Raspberry Pi preview

A standalone, interactive, fresh-install wizard for Raspberry Pi OS / Debian 64-bit ARM. Based on the actual reviewed and deployed Hillhouse Energy web interface, 5-minute workers, Docker service configuration, and HC3-compatible health endpoint. This portable variant is **not yet tested end-to-end on physical Raspberry Pi hardware**. First evaluate it on a disposable/spare Pi or VM, not the existing production installation.

## What's included

- InfluxDB 2.x/Flux database: `energy` (90 days of raw data), `energy_5m` (20 years of 5-minute average/minimum/maximum values, peak timestamps, energy, coverage, weighted SOC), `energy_history` (optional imports, no time retention).
- Grafana with three **new generic, provisioned** Day / Period / Advanced dashboards for the same measurement schema. The original, site-tailored Grafana dashboards were not available in the source intake; provisioning here is not an exact reproduction of their layout. Import separately reviewed dashboard JSON if you want to migrate those exact visualizations, and update the datasource UID to `hillhouse-local-flux`.
- Hillhouse Energy web UI, based on the recovered production HTML and stdlib Python server: live power flows, energy totals, day/month/year/all-time profiles, annual comparisons, colored energy bars, mobile chart controls and local login. The UI does not claim data is available when it has not been collected/imported.
- Automatic 5-minute systemd timer; optional health endpoint restricted to a chosen HC3 LAN IP. Optional separately selectable encrypted backup module, if packaged alongside this wizard.
- Optional read-only direct Deye HV collector and optional one-off Deye Cloud historical import. Neither is started by default.

## Prerequisites and launch

64-bit Raspberry Pi OS/Debian, Python ≥3.10, working Docker Engine and Docker Compose v2, sudo, systemd, static or reserved private LAN IP, adequate disk (4 GiB free minimum before image downloads, much more recommended for data). Install Docker using the official instructions for your OS beforehand; the wizard never runs a remote install script or changes global network/firewall configuration. It checks for existing container names, volumes, network, ports, systemd definitions and refuses to replace them. It will not adopt or migrate an existing InfluxDB/Grafana installation. For existing deployments, keep the current service running and use a separate test host; migration requires an explicit reviewed procedure.

```sh
./install.sh --check
./install.sh --prepare-only --dest "$HOME/hillhouse-energy-test"
./install.sh
```

`--check` tests the bundled logic and generated configuration with synthetic inputs; it installs nothing. `--prepare-only` creates a **private** fresh destination, generated credentials and config but does not deploy. A normal invocation asks for the Pi LAN IP, distinct ports, optional HC3 health client IP, timezone, organization/location/inverter tags, PV multiplier, first day of local data, starting history year, site labels, login names and passwords/image tags. Enter YES at the final prompt to deploy. Default destination is `$HOME/hillhouse/monitoring`; `--dest /path/to/new/location` works on a fresh directory only.

The image tags originally deployed were `influxdb:2`, `grafana/grafana:latest`, and `python:3.12-slim-bookworm`. The wizard offers these defaults for compatibility but they are **mutable**. For reliable repeated installation choose verified ARM64 release tags/digests that still support InfluxDB 2.x Flux queries and Grafana's Flux datasource. No live image pull was tested in the preview.

At install completion Docker starts automatically, scoped tokens are generated via the local Influx API, Grafana and web UI are checked, and the archive timer is enabled. No data will arrive until a compatible collector is configured. The installer stores all runtime secrets in the destination's private `secrets/` directory, uses restrictive file permissions, and provides a generated `collector-setup.txt` (no actual token printed). The Grafana container password/provisioning token files are owned by its UID 472; the RPi owner may read the former with sudo privately. **Never send or commit any of these runtime files, nor settings, serials, history exports, backup data, data volumes, HC3/FQA or camera credentials.** LAN HTTP is unencrypted: do not port-forward to the Internet. Use a trusted private network/VPN or a correctly configured HTTPS reverse proxy.

## Choose a local collector (one only)

### Existing compatible Fibaro HC3 QA

The deployed original integration read Deye's Solarman V5 frames on HC3 and pushed them into InfluxDB. The wizard does not replace your HC3 code. Select the destination IP/port, exact org, location and inverter tags in the QA, and set its writer token from `secrets/collector_token`. The collector setup file lists the required measurements/fields and sign conventions. No admin token is required. Existing QA/device IDs and specific inverter models must not be copied blindly from another site.

### Experimental direct Raspberry Pi collector (optional)

Only for the independently previously verified register family **SUN-25K-SG01HP3-AM2-EU**; other HV/LV models require separate validated register maps. It reads Modbus function 03 over Solarman V5 using a pinned Python package; it does not write inverter registers. Run from the installed Energy directory after completing installation:

```sh
./install-collector.sh
```

It requests logger IP/serial (not inverter serial), port/slave, poll interval and optional battery capacity. Ensure any competing HC3/SolarAssistant polling of that logger is stopped before the probe. Compare actual PV scale, grid/battery signs and SOC against the inverter's readings first; the service is enabled only on explicit `ENABLE`. **Do not run two collectors writing the same logical dataset.** The collector requires working local access to the logger and the `collector_token` scoped to raw writes only. Optional health endpoint does not expose control operations.

## Optional Deye Cloud history import

The installer never contacts Deye Cloud. A new, separate importer supports Deye's EU API, needs its API App ID and secret plus account credentials, and prompts privately; no passwords are recorded in the source. It only imports into `energy_history`, with its own read/write-only token for that bucket. It validates timestamps, units, local cutover, existing points (skip identical, refuse conflicting values), and is resumable. Optional imported days must precede the configured first local day strictly.

From the installed Energy directory, choose a **private** export directory (e.g. `history-exports/my-export`, already ignored by Git) and explicit dates:

```sh
python3 history-import.py download START END history-exports/my-export
python3 history-import.py plan history-exports/my-export
# Review the plan before writing any data.
python3 history-import.py apply history-exports/my-export
```

Replace START/END with real YYYY-MM-DD values. The download and apply require explicit confirmation. If historically applicable, pass the same `--battery-installed-date YYYY-MM-DD` on plan and apply. Missing/ambiguous values are not invented. The predecessor Fronius and Deye scripts containing real private historical data are deliberately excluded.

## Backup and validation

If the sibling or packaged `backup/install.sh` exists, the Energy wizard offers to launch it separately after successful Energy setup. It requires its own destination/password inputs and explicit approval; no disk formatting or automatic unrelated OS/SSH backup. Backup is not required for basic chart operation, but set it up before relying on long-term data.

On a test Pi, verify: Docker health; InfluxDB raw writes with read-only collector; Grafana and Energy live curves against inverter; archive timer success and 5-minute aggregate accuracy; restart without loss; backup and isolated restore. With no collector, archive shows waiting for the first complete window, not fabricated zeros. Useful checks:

```sh
cd "$HOME/hillhouse/monitoring"   # or the chosen destination
sudo docker compose ps
sudo docker compose exec -T web python -B server.py --check
sudo systemctl status hillhouse-5m.timer --no-pager
sudo journalctl -u hillhouse-5m.service -n 40 --no-pager
python3 -B hh5_peaks.py check
python3 -B hh5_kwh.py --check
```

The check scripts need at least one completed five-minute sample window. The kWh check re-syncs the worker's own archive windows before comparison, as in the original production implementation. Do not run these commands against unsupported collector data or a different database layout. If a fresh install fails, the wizard stops its own started services for review and retains the private configuration/volumes for diagnosis. It never automatically deletes data or replaces an existing service.
