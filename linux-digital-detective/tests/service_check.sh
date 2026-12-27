#!/usr/bin/env bash
# Installs the real services, stops nginx, and expects the incident with evidence.
# For a throwaway machine with systemd (used by CI): it installs units and nginx.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
api() { curl -fsS "http://127.0.0.1:8000$1"; }
wait_for() { for _ in $(seq 1 45); do "$@" && return 0; sleep 1; done; echo "Timed out: $*"; exit 1; }
status_is() { api /api/status 2>/dev/null | grep -q "\"status\":\"$1\""; }
incident() { api "/api/incidents?limit=50" 2>/dev/null | grep -q "$1"; }

sudo apt-get install -y nginx >/dev/null
sudo systemctl start nginx
make install >/dev/null
make systemd
wait_for status_is healthy
sudo systemctl stop nginx
wait_for incident SERVICE_DOWN
wait_for incident PORT_DOWN
wait_for status_is degraded
file="$(ls -t data/forensics/*service_down.json | head -1)"
python3 - "$file" <<'PY'
import json, sys
evidence = json.load(open(sys.argv[1]))
assert len(evidence["journal"]["stdout"]) > 5, "the service user cannot read the journal"
assert evidence["top_processes"][0]["cpu_percent"] is not None
PY
sudo systemctl start nginx
wait_for incident SERVICE_RECOVERED
wait_for status_is healthy
sudo systemctl stop linux-digital-detective-agent
wait_for status_is stale
echo "Service check passed"
