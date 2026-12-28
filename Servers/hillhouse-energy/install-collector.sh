#!/usr/bin/env bash
# Optional experimental collector; run from installed Energy directory.
set -euo pipefail
umask 077
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
service=hillhouse-deye-collector.service
[[ $# -eq 0 ]] || { echo "Run without arguments from the installed Energy directory."; exit 2; }
[[ $(id -u) != 0 && -t 0 ]] || { echo "Use your normal Raspberry Pi account in a terminal."; exit 2; }
[[ -f "$root/settings.json" && -r "$root/secrets/collector_token" ]] || { echo "Install Energy first."; exit 2; }
[[ "$root" =~ ^/[a-zA-Z0-9_./-]+$ ]] || { echo "Install path cannot have spaces/special characters."; exit 2; }
[[ ! -e "$root/collector.json" && ! -L "$root/collector.json" && ! -e "$root/.collector-venv" ]] || { echo "Existing collector configuration; refusing to overwrite."; exit 2; }
if systemctl list-unit-files --no-legend "$service" | grep -q "^$service "; then
  echo "Collector service already exists; no changes made."; exit 2
fi
printf '\nExperimental direct collector: SUN-25K-SG01HP3-AM2-EU only.\n'
printf 'Do not run it alongside HC3/SolarAssistant/another polling client for this same logger.\n'
printf 'It only reads the verified register blocks (Modbus function 03).\n'
read -r -p "Is this exact model selected and other collectors stopped? Type YES: " confirm
[[ "$confirm" == YES ]] || exit 0
read -r -p "Solarman V5 logger IP: " ip
read -r -p "Logger serial (not inverter serial): " serial
read -r -p "TCP port [8899]: " port
read -r -p "Modbus slave ID [1]: " slave
read -r -p "Poll interval seconds [5, up to 10]: " interval
read -r -p "Battery nominal kWh (blank if unknown): " capacity
python3 - "$root" "$ip" "$serial" "${port:-8899}" "${slave:-1}" "${interval:-5}" "$capacity" <<'PY'
import ipaddress,json,math,sys
from pathlib import Path
root,ip,serial,port,slave,interval,capacity=sys.argv[1:]
ip=ipaddress.IPv4Address(ip)
assert ip.is_private and not ip.is_loopback and not ip.is_unspecified
d=dict(profile="SUN-25K-SG01HP3-AM2-EU",logger_ip=str(ip),logger_serial=int(serial),port=int(port),slave_id=int(slave),interval=int(interval))
assert 0<d["logger_serial"]<2**32 and 1<=d["port"]<=65535 and 1<=d["slave_id"]<=247 and 5<=d["interval"]<=10
if capacity:
 d["battery_capacity_kwh"]=float(capacity)
 assert math.isfinite(d["battery_capacity_kwh"]) and d["battery_capacity_kwh"]>0
with (Path(root)/"collector.json").open("x") as f:json.dump(d,f,indent=2);f.write("\n")
PY
python3 -m venv "$root/.collector-venv"
"$root/.collector-venv/bin/pip" install 'pysolarmanv5==3.0.6'
"$root/.collector-venv/bin/python" "$root/collector-deye-hv.py" probe
read -r -p "Compared values with real inverter (PV scale, grid/battery sign, SOC)? Type ENABLE: " confirm
[[ "$confirm" == ENABLE ]] || { echo "Probe only; no service or DB writer started. Private config retained."; exit 0; }
owner="$(id -un)"
[[ "$owner" =~ ^[a-zA-Z0-9_-]+$ ]] || exit 2
# Install dedicated service only; do not modify any existing service.
sudo test ! -e "/etc/systemd/system/$service" || { echo "Service already exists"; exit 2; }
{
  printf '[Unit]\nDescription=Hillhouse experimental local Deye HV collector (read only)\nAfter=network-online.target docker.service\nWants=network-online.target\n\n'
  printf '[Service]\nType=simple\nUser=%s\nWorkingDirectory=%s\nExecStart=%s/.collector-venv/bin/python %s/collector-deye-hv.py run\nRestart=on-failure\nRestartSec=10\nUMask=0077\nNoNewPrivileges=true\nPrivateTmp=true\n\n' "$owner" "$root" "$root" "$root"
  printf '[Install]\nWantedBy=multi-user.target\n'
} | sudo sh -c 'umask 022; set -C; cat > "$1"' sh "/etc/systemd/system/$service"
sudo systemctl daemon-reload
sudo systemctl enable --now "$service"
sudo systemctl status "$service" --no-pager
