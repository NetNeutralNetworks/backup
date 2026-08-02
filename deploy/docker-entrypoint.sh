#!/bin/bash
# Container entrypoint: run the API, the gateway, or both (the default).
#
#   docker run <image>                          → API + gateway
#   docker run <image> api                      → API only
#   docker run <image> gateway                  → gateway only
#   docker run <image> api --log-level debug    → extra args pass through
#   docker run <image> nbctl status   → anything else is exec'd as-is
#
# Each service reads its own config file from the fixed tree under
# NC_BACKUP_ROOT (default /etc/ncubed/nc-backup): api/config.yaml for the API
# (override with NC_BACKUP_API_CONFIG), gateway/config.yaml for the gateway
# (override with NC_BACKUP_GATEWAY_CONFIG). Set NC_BACKUP_INIT_CERTS=1 to
# generate the PKI (via `nbctl pki init`) before serving (api/both modes).
set -euo pipefail

ncb_root="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}"
api_config="${NC_BACKUP_API_CONFIG:-${ncb_root}/api/config.yaml}"
gateway_config="${NC_BACKUP_GATEWAY_CONFIG:-${ncb_root}/gateway/config.yaml}"

# Point ~/.ssh/known_hosts at nc-backup's managed host-key store.
#
# The libvirt qemu+ssh transport is pinned to that store by nc-backup (URI
# `known_hosts=`), but virtnbdbackup's own SSH session (paramiko) reads
# ~/.ssh/known_hosts via load_system_host_keys() and has no option to point it
# elsewhere. Linking it makes virtnbdbackup verify against the same keys you
# confirmed through the hostkeys API instead of an empty in-container default.
# (An operator-provided real file at ~/.ssh/known_hosts is left untouched.)
link_known_hosts() {
    local home target
    target="${ncb_root}/api/qemu-ssh/known_hosts"  # the fixed qemu-ssh dir
    home="${HOME:-/root}"
    mkdir -p "$home/.ssh" && chmod 700 "$home/.ssh"
    if [ ! -e "$home/.ssh/known_hosts" ] || [ -L "$home/.ssh/known_hosts" ]; then
        ln -sfn "$target" "$home/.ssh/known_hosts"
    fi
}
link_known_hosts

# The server no longer generates any PKI — it only consumes it. When
# NC_BACKUP_INIT_CERTS is set (1/true), generate the CA + server +
# admin/gateway/metrics certs via the client CLI (reading the API config) before
# serving. Idempotent: existing certs are never overwritten, and it also stages
# the gateway's client bundle.
# Leave it unset to supply your own PKI (or run `nbctl pki init` yourself).
init_certs() {
    case "${NC_BACKUP_INIT_CERTS:-}" in
    1 | true | TRUE | yes)
        echo "docker-entrypoint: generating certificates (NC_BACKUP_INIT_CERTS set)" >&2
        nbctl --config "$api_config" pki init
        ;;
    esac
}

mode="${1:-both}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$mode" in
api)
    init_certs
    exec nc-backup serve-api --config-file "$api_config" "$@"
    ;;
gateway)
    exec nc-backup serve-gateway --config-file "$gateway_config" "$@"
    ;;
both)
    init_certs
    # Both servers handle SIGTERM/SIGINT themselves (graceful shutdown with an
    # SSE-stream ceiling); this shell only has to forward the signal and
    # collect both. If either server dies on its own, take the other down too
    # so the container never limps along half-up.
    nc-backup serve-api --config-file "$api_config" "$@" &
    api_pid=$!
    nc-backup serve-gateway --config-file "$gateway_config" "$@" &
    gateway_pid=$!

    forward() { kill -TERM "$api_pid" "$gateway_pid" 2>/dev/null || true; }
    trap forward TERM INT

    rc=0
    wait -n "$api_pid" "$gateway_pid" || rc=$?
    trap - TERM INT
    forward
    wait "$api_pid" "$gateway_pid" 2>/dev/null || true
    exit "$rc"
    ;;
*)
    exec "$mode" "$@"
    ;;
esac
