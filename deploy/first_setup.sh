#!/bin/bash
# First install on a new host, run by `sudo make install` once it has settled
# NC_BACKUP_ROLE: Docker, the nbd module, the data folders (compose.yaml's binds)
# and the service configs. Re-runnable: what exists is kept, never overwritten.
# Asks for this host's FQDN when it writes a config; give it to skip the question:
#   make install FQDN=<this host>
set -euo pipefail
umask 077

[ "$(id -u)" = 0 ] || { echo "Run as root: sudo make install" >&2; exit 1; }
cd "$(dirname "$0")/.."

volumes="${VOLUMES:-../volumes}"
has_api= has_gateway=
case "${NC_BACKUP_ROLE:?}" in
api) has_api=1 ;;
gateway) has_gateway=1 ;;
all) has_api=1 has_gateway=1 ;;
*) echo "NC_BACKUP_ROLE must be api, gateway or all" >&2; exit 1 ;;
esac

# Docker from the Ubuntu archive, unless a Docker with compose v2 is there.
if ! docker compose version >/dev/null 2>&1; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y docker.io docker-compose-v2
fi

install -d -m 700 "$volumes" "$volumes"/{tls,api,gateway,state-api,state-gateway,backups}

if [ -n "$has_api" ]; then
    [ -d /mnt/nc-backup ] || install -d -m 700 /mnt/nc-backup # backup storage
    # File-restore mounts map a chain to /dev/nbdN: the module with partitions,
    # loaded at boot too. Backups and restores work without it.
    echo nbd >/etc/modules-load.d/nc-backup.conf
    echo "options nbd max_part=16" >/etc/modprobe.d/nc-backup.conf
    chmod 644 /etc/modules-load.d/nc-backup.conf /etc/modprobe.d/nc-backup.conf
    if ! modprobe nbd max_part=16; then
        echo "Warning: could not load the nbd module: file-restore mounts will fail." >&2
    elif [ "$(cat /sys/module/nbd/parameters/max_part)" = 0 ]; then
        echo "Warning: nbd was already loaded without partitions: reboot before using file-restore mounts." >&2
    fi
fi

api_config="$volumes/api/config.yaml"
gateway_config="$volumes/gateway/config.yaml"
if { [ -n "$has_api" ] && [ ! -e "$api_config" ]; } ||
    { [ -n "$has_gateway" ] && [ ! -e "$gateway_config" ]; }; then
    fqdn="${FQDN:-}"
    if [ -z "$fqdn" ] && [ -t 0 ]; then
        read -rp "FQDN this host is reached by [$(hostname -f)]: " fqdn
    fi
    fqdn="${fqdn:-$(hostname -f)}"
    [[ $fqdn =~ ^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$ ]] || { echo "Invalid FQDN: '$fqdn'" >&2; exit 1; }
    # The names the shared server cert carries, the same in both configs. The
    # first is the one `nbctl pki export-gateway` gives remote gateways; the
    # gateway reaches a local API by its service name.
    server_names="[\"$fqdn\"${has_api:+, \"nc-backup-api\"}]"
fi

if [ -n "$has_api" ] && [ ! -e "$api_config" ]; then
    cat >"$api_config" <<EOF
# Written by make install. api.config.example.yaml documents every setting.
# Add clusters with the web UI or nbctl (docker exec -it nc-backup-api nbctl clusters add ...).
tls:
  server_names: $server_names
backup_server:
  config:
    api:
      host: "::" # all interfaces in the container
  repositories:
    repositories:
      - name: primary
        dir: /mnt/backup # the backup volume: /mnt/nc-backup on the host
  clusters: []
EOF
    echo "Wrote $api_config"
fi

if [ -n "$has_gateway" ] && [ ! -e "$gateway_config" ]; then
    password="$(head -c 18 /dev/urandom | base64 | tr '+/' '-_')"
    cat >"$gateway_config" <<EOF
# Written by make install. gateway.config.example.yaml documents every setting,
# among them OIDC logins (auth.mode: oauth).
tls:
  server_names: $server_names
gateway:
  host: "::" # all interfaces in the container
  auth:
    mode: local
    local:
      users:
        - username: admin
          password: "$password" # hashed on the first start
          role: admin
  servers: []
EOF
    echo "Wrote $gateway_config"
    echo "Web UI login: admin / $password (shown once)"
fi
