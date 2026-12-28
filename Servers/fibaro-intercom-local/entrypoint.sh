#!/bin/bash
# Baresip and PCM controller must share a lifecycle. If either process
# exits, end the other, then let Docker restart this dedicated container.
set -euo pipefail

B_PID=""
A_PID=""

cleanup() {
    trap - EXIT INT TERM
    if [ -n "$A_PID" ] && kill -0 "$A_PID" 2>/dev/null; then
        kill -TERM "$A_PID" 2>/dev/null || true
        for _ in {1..20}; do
            kill -0 "$A_PID" 2>/dev/null || break
            sleep 0.25
        done
    fi
    # Always terminate the dedicated SIP client even if the Python
    # adapter crashed or its hangup request was not acknowledged.
    if [ -n "$B_PID" ] && kill -0 "$B_PID" 2>/dev/null; then
        kill -TERM "$B_PID" 2>/dev/null || true
        for _ in {1..20}; do
            kill -0 "$B_PID" 2>/dev/null || break
            sleep 0.25
        done
    fi
    for p in "$A_PID" "$B_PID"; do
        if [ -n "$p" ] && kill -0 "$p" 2>/dev/null; then
            kill -KILL "$p" 2>/dev/null || true
        fi
        if [ -n "$p" ]; then wait "$p" 2>/dev/null || true; fi
    done
    echo "SIP and PCM processes stopped"
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# Do not start if the required virtual soundcard is absent.
arecord -l | grep -q 'Loopback' || {
    echo 'ALSA Loopback missing; load snd-aloop on the RPi host' >&2
    exit 1
}

# The registered account is injected at runtime, never baked into the image.
umask 077
test -s /run/secrets/fibaro-account
cp /run/intercom-config/config /cfg/config
cat /run/intercom-config/accounts /run/secrets/fibaro-account > /cfg/accounts
stdbuf -oL -eL baresip -4 -v -f /cfg &
B_PID=$!

ready=0
for _ in {1..20}; do
    kill -0 "$B_PID" 2>/dev/null || exit 1
    if python3 -c 'import socket; socket.create_connection(("127.0.0.1",4447),0.5).close()' 2>/dev/null; then
        ready=1
        break
    fi
    sleep 0.5
done
if [ "$ready" != 1 ]; then
    echo "Baresip did not become ready" >&2
    exit 1
fi

python3 -u /app/hillhouse-audio-auto.py &
A_PID=$!
echo "Hillhouse Intercom: Baresip and automatic PCM bridge started"
set +e
wait -n "$B_PID" "$A_PID"
status=$?
set -e
echo "One process exited (status=$status); stopping pair for Docker restart"
exit 1
