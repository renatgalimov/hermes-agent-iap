#!/bin/sh
# Hermes's own interpreter and site-packages, so the backend is tested against the FastAPI the gateway runs.
set -eu
gateway_pid=$(pgrep -u "$(id -u)" -f '^[^ ]*python3 -m hermes_cli.main .*gateway run' | head -1)
: "${gateway_pid:?the Hermes gateway is not running, so its Python cannot be found}"
hermes_python=$(ps -o command= -p "$gateway_pid" | awk '{print $1}')
hermes_pythonpath=$(ps -E -o command= -p "$gateway_pid" | tr ' ' '\n' | sed -n 's/^PYTHONPATH=//p')
cd "$(dirname "$0")"
PYTHONPATH="$hermes_pythonpath" exec "$hermes_python" -m unittest discover -s tests -v
