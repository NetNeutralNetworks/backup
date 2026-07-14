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

# Point ~/.ssh/known_hosts at nc-backup's managed host-key store.
#
# The libvirt qemu+ssh transport is pinned to that store by nc-backup (URI
# `known_hosts=`), but virtnbdbackup's own SSH session (paramiko) reads
# ~/.ssh/known_hosts via load_system_host_keys() and has no option to point it
# elsewhere. Linking it makes virtnbdbackup verify against the same keys you
# confirmed through the hostkeys API instead of an empty in-container default.
# (An operator-provided real file at ~/.ssh/known_hosts is left untouched.)
link_known_hosts() {
    local ssh_dir home target
    ssh_dir="$(python3 - "$config_file" <<'PY' 2>/dev/null || true
import sys, yaml
try:
    cfg = yaml.safe_load(open(sys.argv[1])) or {}
except Exception:
    cfg = {}
system = (cfg.get("backup_server") or {}).get("system") or {}
print(system.get("qemu_ssh") or "/etc/ncubed/backup/api/qemu-ssh")
PY
)"
    target="${ssh_dir:-/etc/ncubed/backup/api/qemu-ssh}"
    target="${target%/}/known_hosts"
    home="${HOME:-/root}"
    mkdir -p "$home/.ssh" && chmod 700 "$home/.ssh"
    if [ ! -e "$home/.ssh/known_hosts" ] || [ -L "$home/.ssh/known_hosts" ]; then
        ln -sfn "$target" "$home/.ssh/known_hosts"
    fi
}
link_known_hosts

# Stage the management UI's mTLS bundle. serve-api bootstraps the ui-user client
# cert into its private PKI (/etc/ncubed/backup/api/pki) and the public CA into
# the tls dir, but the management config's `servers` default to
# /etc/ncubed/backup/management/mtls. Symlink them across (both containers share
# the volume; the links resolve once serve-api has bootstrapped) so the UI can
# authenticate to the API. Assumes the default PKI/tls/mtls paths.
stage_ui_mtls() {
    local mtls="/etc/ncubed/backup/management/mtls"
    mkdir -p "$mtls"
    ln -sfn /etc/ncubed/backup/api/pki/ui-user.pem "$mtls/ui-user.pem"
    ln -sfn /etc/ncubed/backup/api/pki/ui-user.key "$mtls/ui-user.key"
    ln -sfn /etc/ncubed/backup/tls/cacert.pem      "$mtls/cacert.pem"
}

mode="${1:-both}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$mode" in
api)
    # serve-api bootstraps the PKI on first start (idempotent): cacert.pem +
    # server cert into the tls dir; the CA key + admin + non-admin `ui-user`
    # client certs into the private PKI dir (/etc/ncubed/backup/api/pki). Both
    # containers share the volume, so the UI picks these up (see stage_ui_mtls).
    exec nc-backup serve-api --config-file "$config_file" "$@"
    ;;
ui)
    stage_ui_mtls
    exec nc-backup serve-ui --config-file "$config_file" "$@"
    ;;
both)
    stage_ui_mtls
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
