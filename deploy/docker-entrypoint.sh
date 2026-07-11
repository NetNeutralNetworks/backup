#!/bin/bash
# Container entrypoint: run the API, the UI, or both (the default).
#
#   docker run <image>                          → API + UI
#   docker run <image> api                      → API only
#   docker run <image> ui                       → UI only
#   docker run <image> api --log-level debug    → extra args pass through
#   docker run <image> nc-backup client status  → anything else is exec'd as-is
#
# The config file defaults to /etc/ncubed/backup/config.yaml; override with
# NC_BACKUP_CONFIG.
set -euo pipefail

config_file="${NC_BACKUP_CONFIG:-/etc/ncubed/backup/config.yaml}"

mode="${1:-both}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$mode" in
api)
    exec nc-backup serve-api --config-file "$config_file" "$@"
    ;;
ui)
    exec nc-backup serve-ui --config-file "$config_file" "$@"
    ;;
both)
    # Both servers handle SIGTERM/SIGINT themselves (graceful shutdown with an
    # SSE-stream ceiling); this shell only has to forward the signal and
    # collect both. If either server dies on its own, take the other down too
    # so the container never limps along half-up.
    nc-backup serve-api --config-file "$config_file" "$@" &
    api_pid=$!
    nc-backup serve-ui --config-file "$config_file" "$@" &
    ui_pid=$!

    forward() { kill -TERM "$api_pid" "$ui_pid" 2>/dev/null || true; }
    trap forward TERM INT

    rc=0
    wait -n "$api_pid" "$ui_pid" || rc=$?
    trap - TERM INT
    forward
    wait "$api_pid" "$ui_pid" 2>/dev/null || true
    exit "$rc"
    ;;
*)
    exec "$mode" "$@"
    ;;
esac
