#!/usr/bin/env bash
set -u
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
echo "== Linux Digital Detective preflight =="
command -v python3 >/dev/null && echo "[ok] python3" || echo "[missing] python3"
command -v systemctl >/dev/null && echo "[ok] systemd" || echo "[missing] systemd"
command -v journalctl >/dev/null && echo "[ok] journalctl" || echo "[missing] journalctl"
[[ -x .venv/bin/python ]] && echo "[ok] virtualenv" || echo "[missing] run: make install"
SERVICE="$(PYTHONPATH=. python3 -c 'from config import settings; print(settings.monitored_service)')"
PORT="$(PYTHONPATH=. python3 -c 'from config import settings; print(settings.monitored_port)')"
systemctl is-active --quiet "$SERVICE" && echo "[ok] $SERVICE active" || echo "[info] $SERVICE is not active"
ss -lnt 2>/dev/null | grep -q ":$PORT " && echo "[ok] port $PORT listening" || echo "[info] port $PORT not listening"
df -h /
