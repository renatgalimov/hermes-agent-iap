#!/bin/sh
# Hermes's own venv, so the backend is tested against the FastAPI the gateway runs.
set -eu
gateway_pid=$(sed -n 's/.*"pid": *\([0-9]*\).*/\1/p' "${HERMES_HOME:-$HOME/.hermes}/gateway.pid" 2>/dev/null || true)
: "${gateway_pid:?the Hermes gateway is not running, so its Python cannot be found}"
gateway_venv=$(lsof -p "$gateway_pid" -Fn | sed -n 's/^n//p' | grep -m1 -oE '^.*/venv/lib/python[0-9.]+/site-packages' | sed 's|/lib/python.*||')
: "${gateway_venv:?the Hermes gateway has no venv loaded}"
cd "$(dirname "$0")"
exec "$gateway_venv/bin/python" -m unittest discover -s tests -v
