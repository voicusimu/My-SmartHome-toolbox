#!/usr/bin/env bash
# Fresh standalone Energy install. No migration or destructive replacement.
set -euo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
dest="$HOME/hillhouse/monitoring"
mode=install
fail() { printf '%s\n' "$*" >&2; exit 1; }
usage() { printf 'Usage: %s [--check | --prepare-only] [--dest /path/to/new/directory]\n' "$0"; }
while (($#)); do
    case "$1" in
      --check) mode=check ;;
      --prepare-only) mode=prepare ;;
      --dest) (($# >= 2)) || fail "--dest requires a new path"; dest="$2"; shift ;;
      --help|-h) usage; exit 0 ;;
      *) usage; fail "Unknown option: $1" ;;
    esac
    shift
done
command -v python3 >/dev/null || fail "python3 required"
if [[ $mode == check ]]; then
    bash -n "$src/install.sh"
    python3 -B "$src/tests/test_energy.py"
    if [[ -f "$src/tests/test_history_import.py" ]]; then python3 -B "$src/tests/test_history_import.py"; fi
    if [[ -f "$src/tests/test_collector_deye_hv.py" ]]; then
        bash -n "$src/install-collector.sh"
        python3 -B "$src/tests/test_collector_deye_hv.py"
    fi
    if [[ -x "$src/backup/install.sh" ]]; then "$src/backup/install.sh" --check
    elif [[ -x "$src/../backup/install.sh" ]]; then "$src/../backup/install.sh" --check
    fi
    printf 'Offline source, configuration and simulated logic tests passed. No live Docker/HC3/Influx test.\n'
    exit 0
fi
(( EUID != 0 )) || fail "Run as normal Raspberry Pi owner; the wizard invokes sudo only for host setup."
[[ ! -e "$dest" && ! -L "$dest" ]] || fail "Destination exists. Refusing to replace: $dest"
if [[ $mode == install ]]; then
    for cmd in docker sudo ip ss systemctl; do
        command -v "$cmd" >/dev/null || fail "Missing prerequisite: $cmd. Install it first."
    done
    [[ "$(uname -m)" == aarch64 ]] || fail "Target is 64-bit Raspberry Pi OS/Debian (aarch64)."
    sudo -v
    sudo docker info >/dev/null || fail "Docker daemon unavailable."
    sudo docker compose version >/dev/null || fail "Docker Compose v2 required."
    existing=$(sudo docker ps -aq --filter label=com.docker.compose.project=hillhouse-energy)
    [[ -z "$existing" ]] || fail "An existing portable Energy Compose project was found."
    for name in hillhouse-influxdb hillhouse-grafana hillhouse-energy-web; do
        ! sudo docker container inspect "$name" >/dev/null 2>&1 || fail "Existing $name: refusing to adopt or modify it."
    done
    for name in hillhouse-influxdb-data hillhouse-influxdb-config hillhouse-grafana-data; do
        ! sudo docker volume inspect "$name" >/dev/null 2>&1 || fail "Existing volume $name: no automatic reuse or overwrite."
    done
    ! sudo docker network inspect hillhouse-monitoring >/dev/null 2>&1 || fail "Existing monitoring network."
    for name in hillhouse-5m.service hillhouse-5m.timer hh-watch.service; do
        if systemctl cat "$name" >/dev/null 2>&1 || [[ -e "/etc/systemd/system/$name" || -L "/etc/systemd/system/$name" ]]; then fail "Existing $name: no automatic replacement."; fi
    done
fi
python3 "$src/configure.py" "$dest"
if [[ $mode == prepare ]]; then
    printf 'Offline configuration staged at %s only. No host configuration changed.\n' "$dest"
    exit 0
fi
cd -- "$dest"
mapfile -t values < <(python3 - <<'PY'
import json
s=json.load(open("settings.json"))
for k in ("pi_ip","influx_port","grafana_port","web_port","watch_port","hc3_ip"):print(s[k])
PY
)
pi_ip="${values[0]}"; influx_port="${values[1]}"; grafana_port="${values[2]}"; web_port="${values[3]}"; watch_port="${values[4]}"; hc3_ip="${values[5]}"
ip -o -4 addr show | awk -v expected="$pi_ip" '{split($4,a,"/");if(a[1]==expected)found=1} END{exit !found}' || fail "Configured LAN IP is not assigned to this RPi. No deployment."
occupied=$(ss -H -ltnu | awk -v a="$influx_port" -v b="$grafana_port" -v c="$web_port" -v d="$watch_port" -v use="$hc3_ip" '{p=$5; sub(/.*:/,"",p); if(p==a||p==b||p==c||(use!=""&&p==d)) print}')
[[ -z "$occupied" ]] || fail "One requested port is occupied; new install refused."
[[ $(df -Pk "$dest" | awk 'END{print $4}') -ge 4194304 ]] || fail "At least 4 GiB free storage required (more recommended)."
printf '\nThis will create new Docker containers/volumes, local database buckets and scoped tokens,\nprovision Grafana, start the Energy web UI, and enable its five-minute timer.\nIt will not write the inverter, modify HC3, migrate existing DBs, or contact Deye Cloud.\nLAN services use plaintext HTTP; never forward these ports to the Internet.\n'
read -r -p 'Proceed? Type YES: ' proceed
[[ "$proceed" == YES ]] || { printf 'Private staged config retained, no host setup performed.\n'; exit 0; }
sudo docker compose config --quiet
sudo docker compose pull
# Confirm selected ports/resources before starting; no arbitrary host/system changes.
sudo systemctl enable docker
if ! sudo docker compose up -d influxdb; then fail "New InfluxDB failed to start. Configuration retained."; fi
if ! python3 -B bootstrap_db.py; then
    sudo docker compose stop influxdb || true
    fail "Bootstrap failed; new DB volume and private config retained, no data removed."
fi
# Grafana container UID 472 can read private mounted credential files; host
# top-level runtime directory remains mode 0700, inaccessible to other users.
sudo chown 472:472 secrets/grafana_password grafana/provisioning/datasources/hillhouse.yaml
sudo chmod 0600 secrets/grafana_password grafana/provisioning/datasources/hillhouse.yaml
if ! sudo docker compose up -d --no-recreate; then
    sudo docker compose stop || true
    fail "New services did not start. No volumes removed; private configuration retained."
fi
if ! python3 -B - "$grafana_port" "$web_port" <<'PY'
from urllib.request import build_opener,ProxyHandler
import json,time,sys
op=build_opener(ProxyHandler({}))
for _ in range(60):
    try:
        with op.open("http://127.0.0.1:"+sys.argv[1]+"/api/health",timeout=3) as r:
            assert json.load(r)["database"]=="ok"
        with op.open("http://127.0.0.1:"+sys.argv[2]+"/hh/",timeout=3) as r:
            assert r.status==200 and b"login" in r.read(100000)
        break
    except Exception:time.sleep(2)
else:raise SystemExit("Grafana / Energy web health check failed")
PY
then sudo docker compose stop || true; fail "New stack stopped for health review; no data deleted."; fi
# Run the actual live query path on an empty DB; waiting for collector is expected.
if ! sudo docker compose exec -T web python -B server.py --check; then
    sudo docker compose stop || true; fail "Energy query check failed. Review server logs locally."; fi
# Install units only after application checks. Noclobber avoids concurrent replacement.
for unit in hillhouse-5m.service hillhouse-5m.timer; do
    sudo sh -c 'umask 022;set -C;cat > "$2"' sh "$unit" "/etc/systemd/system/$unit" < "units/$unit"
done
if [[ -n "$hc3_ip" ]]; then
    sudo sh -c 'umask 022;set -C;cat > "$2"' sh hh-watch.service /etc/systemd/system/hh-watch.service < units/hh-watch.service
fi
sudo systemctl daemon-reload
sudo systemctl enable --now hillhouse-5m.timer
if [[ -n "$hc3_ip" ]]; then sudo systemctl enable --now hh-watch.service; fi
sudo docker compose ps
printf '\nNew Energy stack started; collector input still required. See %s/collector-setup.txt.\n' "$dest"
printf 'Grafana: http://%s:%s · Energy: http://%s:%s/hh/\n' "$pi_ip" "$grafana_port" "$pi_ip" "$web_port"
printf 'Passwords are private local files; Grafana password: sudo cat secrets/grafana_password (do not share the output).\n'
if [[ -x "$(pwd -P)/install-collector.sh" ]]; then
    printf '\nOptional direct Deye collector is experimental and verified only for SUN-25K-SG01HP3-AM2-EU.\n'
    printf 'Use either HC3 or the direct collector, never two clients polling/writing the same dataset.\n'
    read -r -p 'Open optional direct collector wizard now? [y/N] ' choice
    if [[ "$choice" == y || "$choice" == Y ]]; then
        ./install-collector.sh || printf 'Collector was not completed; base Energy services remain running.\n' >&2
    fi
fi
if [[ -x "$src/backup/install.sh" || -x "$src/../backup/install.sh" ]]; then
    backup="$src/backup/install.sh"; [[ -x "$backup" ]] || backup="$src/../backup/install.sh"
    read -r -p 'Set up optional encrypted backup now? [y/N] ' b
    if [[ "$b" == y || "$b" == Y ]]; then "$backup" --energy-dir "$(pwd -P)" --intercom-default "$HOME/hillhouse/intercom"; fi
fi
printf 'Optional Deye Cloud history import is manual and separately confirmed; see README.\n'
