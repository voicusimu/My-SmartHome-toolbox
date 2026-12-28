#!/usr/bin/env bash
# Optional independent encrypted backup installer for a working Energy stack.
set -euo pipefail
export PYTHONDONTWRITEBYTECODE=1
src="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
energy="$HOME/hillhouse/monitoring"
intercom="$HOME/hillhouse/intercom"
while (($#)); do
    case "$1" in
      --check) python3 -m unittest discover -s "$src/tests" -p 'test_*.py'; exit ;;
      --energy-dir) (($# >= 2)) || { echo "Missing path" >&2; exit 1; }; energy="$2"; shift ;;
      --intercom-default) (($# >= 2)) || { echo "Missing path" >&2; exit 1; }; intercom="$2"; shift ;;
      --help|-h) echo "Usage: $0 [--check] [--energy-dir PATH] [--intercom-default PATH]"; exit ;;
      *) echo "Unknown option: $1" >&2; exit 1 ;;
    esac
    shift
done
[[ "$energy" = /* && "$intercom" = /* ]] || { echo "Use absolute installation paths" >&2; exit 1; }
if ((EUID == 0)); then root=(); else root=(sudo); fi
"${root[@]}" python3 -I -B "$src/secure-backup.py" install --energy-dir "$energy" --intercom-default "$intercom"
