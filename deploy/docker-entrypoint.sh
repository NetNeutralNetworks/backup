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
# generate certificates before serving: the server cert (`nbctl tls init`, every
# mode) and the client PKI (`nbctl pki init`, api/both modes).
set -euo pipefail

ncb_root="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}"
api_config="${NC_BACKUP_API_CONFIG:-${ncb_root}/api/config.yaml}"
gateway_config="${NC_BACKUP_GATEWAY_CONFIG:-${ncb_root}/gateway/config.yaml}"

# Point ~/.ssh/known_hosts at nc-backup's managed host-key store.
#
# libvirt's qemu+ssh transport runs the ssh client, which ignores the URI's
# `known_hosts=`, and virtnbdbackup's own SSH session (paramiko) reads
# ~/.ssh/known_hosts via load_system_host_keys(). Linking it makes both verify
# against the keys you confirmed through the hostkeys API.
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

# Let libvirt's qemu+ssh transport reuse one connection per host.
#
# It runs the ssh client for every virsh call, a login each time. With this
# config a call takes a session on the connection the last one opened, which
# closes after 60 idle seconds. nc-backup's own ssh commands name another
# ControlPath, so they never use a connection opened here.
# (An operator-provided ~/.ssh/config is left untouched.)
share_ssh_connections() {
    local config mark
    config="${HOME:-/root}/.ssh/config"
    mark="# written by nc-backup"
    if [ ! -e "$config" ] || [ "$(head -n1 "$config")" = "$mark" ]; then
        printf '%s\nHost *\n    ControlMaster auto\n    ControlPath ~/.ssh/mux-%%C\n    ControlPersist 60\n' \
            "$mark" > "$config"
        chmod 600 "$config"
    fi
}
share_ssh_connections

# The server never generates certificates — it only consumes them. When
# NC_BACKUP_INIT_CERTS is set (1/true), generate them via the client CLI before
# serving; both commands are idempotent and never overwrite existing certs.
#   tls init  — the server cert both listeners present (SANs from the union of
#               the two configs' tls.server_names); every mode. Containers
#               sharing the tls volume may race here — tls init serializes on a
#               lock file, so whichever starts first mints and the other reuses.
#   pki init  — the client CA + admin/gateway/metrics certs the API verifies
#               clients against; api/both modes only (a gateway never needs the
#               client PKI). Also stages the gateway's client bundle.
# Leave it unset to supply your own certs (or run the commands yourself).
init_certs() {  # $1: the mode
    case "${NC_BACKUP_INIT_CERTS:-}" in
    1 | true | TRUE | yes)
        echo "docker-entrypoint: generating certificates (NC_BACKUP_INIT_CERTS set)" >&2
        nbctl --config "$api_config" tls init --gateway-config "$gateway_config"
        if [ "$1" != gateway ]; then
            nbctl --config "$api_config" pki init
        fi
        ;;
    esac
}

# The key the API logs in to hypervisors with, generated when api/qemu-ssh holds
# none (an operator's id_ed25519/id_ecdsa/id_rsa is kept). Its public key goes in
# root's authorized_keys on every hypervisor: `nbctl ssh-key show`.
init_ssh_key() {
    nbctl ssh-key init ||
        echo "docker-entrypoint: no usable SSH key: ssh connections will fail" >&2
}

mode="${1:-both}"
if [ "$#" -gt 0 ]; then
    shift
fi

case "$mode" in
api)
    init_certs api
    init_ssh_key
    exec nc-backup serve-api --config-file "$api_config" "$@"
    ;;
gateway)
    init_certs gateway
    exec nc-backup serve-gateway --config-file "$gateway_config" "$@"
    ;;
both)
    init_certs both
    init_ssh_key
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
