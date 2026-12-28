#!/usr/bin/env bash
# Install a fresh local Fibaro audio bridge. Never replace a live stack.
set -euo pipefail
umask 077
export PYTHONDONTWRITEBYTECODE=1
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
dest="$HOME/hillhouse/intercom"
mode=install
fail() { printf '%s\n' "$*" >&2; exit 1; }
usage() {
  printf 'Usage: %s [--check | --prepare-only] [--dest /path/to/new/directory]\n' "$0"
}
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
command -v python3 >/dev/null || fail "python3 is required"
if [[ $mode == check ]]; then
    bash -n "$src/entrypoint.sh"
    python3 "$src/tests/test_configuration.py"
    python3 "$src/tests/test_incoming.py"
    printf 'Local source and simulated SIP tests passed. No hardware/network installation performed.\n'
    exit 0
fi
[[ ! -e "$dest" && ! -L "$dest" ]] || fail "Destination exists. Refusing to replace it: $dest"
if ((EUID == 0)); then
    root=()
else
    root=(sudo)
fi
if [[ $mode == install ]]; then
    for cmd in docker ip ss modprobe systemctl; do
        command -v "$cmd" >/dev/null || fail "Missing prerequisite: $cmd. Install it first."
    done
    [[ "$(uname -m)" == aarch64 ]] || fail "This installer targets 64-bit Raspberry Pi OS/Debian on a Pi."
    if ((EUID != 0)); then
        command -v sudo >/dev/null || fail "sudo is required to configure Docker and ALSA."
        sudo -v
    fi
    "${root[@]}" docker compose version >/dev/null || fail "Install Docker Compose v2 first."
    "${root[@]}" docker info >/dev/null || fail "Docker daemon is not available."
    for name in hillhouse-intercom hillhouse-intercom-video; do
        if "${root[@]}" docker container inspect "$name" >/dev/null 2>&1; then
            fail "Existing $name container detected. No installation changes made."
        fi
    done
    existing=$("${root[@]}" docker ps -aq --filter label=com.docker.compose.project=hillhouse-intercom-portable)
    [[ -z "$existing" ]] || fail "An existing portable Intercom Compose project was found."
    occupied=$(ss -H -ltnu | awk '$5 ~ /:(4447|5079|8500|8561|8562)$/')
    [[ -z "$occupied" ]] || fail "SIP, PCM or MJPEG proxy ports already in use; no installation changes made."
fi
python3 "$src/configure.py" "$dest"
if [[ $mode == prepare ]]; then
    printf 'Configuration staged only. Review its README and camera-setup.txt; no host configuration changed.\n'
    exit 0
fi
cd -- "$dest"
pi_ip=$(sed -n 's/^PI_IP=//p' .env)
intercom_ip=$(sed -n 's/^INTERCOM_IP=//p' .env)
ip -o -4 addr show | awk -v expected="$pi_ip" '{split($4,a,"/");if(a[1]==expected)found=1} END{exit !found}' || \
    fail "The configured Pi IP is not assigned to this host. No stack deployed; review $dest."
printf '\nThis will enable Docker at boot, load snd-aloop persistently, build a dedicated\nSIP/PCM and MJPEG proxy containers, and register the locally configured SIP
account at the intercom. It does not install or reload host Nginx.\nIt will not edit Homebridge, HC3, existing Docker services or firewall rules.\n'
read -r -p 'Proceed with installation? Type YES: ' proceed
[[ "$proceed" == YES ]] || { printf 'Configuration retained at %s; no host setup performed.\n' "$dest"; exit 0; }
python3 - "$intercom_ip" <<'PY'
import socket, sys
for port in (5060, 35060, 8080):
    try:
        with socket.create_connection((sys.argv[1], port), timeout=3):
            pass
    except OSError:
        raise SystemExit(f"Intercom TCP {port} unreachable. Check LAN address and model/firmware.")
PY
# Restrict the secret to the privileged Docker daemon, not build layers.
"${root[@]}" chown root:root secrets/fibaro-account secrets/mjpeg-nginx.conf
"${root[@]}" chmod 600 secrets/fibaro-account secrets/mjpeg-nginx.conf
"${root[@]}" docker compose config --quiet
"${root[@]}" docker compose build intercom
"${root[@]}" docker compose pull video-proxy
# Validate private Nginx config without installing/reconfiguring host nginx.
"${root[@]}" docker compose run --rm --no-deps video-proxy -t
moduleconf=/etc/modules-load.d/hillhouse-intercom.conf
if [[ -e "$moduleconf" || -L "$moduleconf" ]]; then
    [[ ! -L "$moduleconf" ]] && "${root[@]}" grep -Fxq 'snd-aloop' "$moduleconf" || fail "Existing modules-load configuration needs manual review."
fi
"${root[@]}" modprobe snd-aloop
[[ -d /dev/snd ]] || fail "No /dev/snd after loading snd-aloop. Check your Pi kernel."
if [[ ! -e "$moduleconf" ]]; then
    # noclobber protects a concurrently-created configuration.
    printf 'snd-aloop\n' | "${root[@]}" sh -c 'umask 022; set -C; cat > "$1"' sh "$moduleconf"
fi
"${root[@]}" systemctl enable docker
if ! "${root[@]}" docker compose up -d --no-build; then
    "${root[@]}" docker compose stop || true
    fail "New stack did not start. Private configuration retained for review."
fi
"${root[@]}" docker compose ps
# Read only the first byte of one local video stream. No image is recorded
# or printed; failures are reported without upstream credentials.
if ! python3 - <<'PYVIDEO'
import http.client
import time
for attempt in range(5):
    conn = http.client.HTTPConnection("127.0.0.1", 8500, timeout=8)
    try:
        conn.request("GET", "/")
        response = conn.getresponse()
        if response.status == 200 and "multipart/" in response.getheader("Content-Type", "").lower() and response.read(1):
            print("Local MJPEG proxy responded with a multipart stream.")
            break
        if response.status in (401, 403):
            raise SystemExit("Local intercom HTTP credentials rejected.")
    except (OSError, http.client.HTTPException):
        pass
    finally:
        conn.close()
    time.sleep(2)
else:
    raise SystemExit("No usable local multipart MJPEG stream.")
PYVIDEO
then
    "${root[@]}" docker compose stop
    fail "New stack stopped for review after MJPEG test failure. Private configuration retained."
fi
printf '\nInstallation started. Complete Homebridge/HC3 steps in %s/camera-setup.txt.\n' "$dest"
printf 'Then validate the live camera and both directions of audio before blocking WAN.\n'
