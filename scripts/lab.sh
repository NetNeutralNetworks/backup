#!/usr/bin/env bash
#
# The steps behind scripts/Makefile: `lab.sh <step>` runs one. Use the Makefile;
# it orders the steps and lists the settings (`make -C scripts help`).
# Every step is idempotent. Settings come from the environment.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Python that can import nc_backup: the repo venv when present (sudo strips a
# venv from PATH).
NCB_PY="${NCB_PY:-${SCRIPT_DIR}/../.venv/bin/python}"
[ -x "$NCB_PY" ] || NCB_PY="python3"

# The same three guests on each storage: shut off, running, and running with
# two disks. UUIDs: …1x on files, …2x on Ceph RBD.
QCOW_OFF=qcow-off;      QCOW_OFF_UUID=cafe0000-0000-4000-8000-000000000011
QCOW_ON=qcow-on;        QCOW_ON_UUID=cafe0000-0000-4000-8000-000000000012
QCOW_TWO=qcow-twodisk;  QCOW_TWO_UUID=cafe0000-0000-4000-8000-000000000013
RBD_OFF=rbd-off;        RBD_OFF_UUID=cafe0000-0000-4000-8000-000000000021
RBD_ON=rbd-on;          RBD_ON_UUID=cafe0000-0000-4000-8000-000000000022
RBD_TWO=rbd-twodisk;    RBD_TWO_UUID=cafe0000-0000-4000-8000-000000000023
FILE_GUESTS=("$QCOW_OFF" "$QCOW_ON" "$QCOW_TWO")
RBD_GUESTS=("$RBD_OFF" "$RBD_ON" "$RBD_TWO")

GUEST_MEM_MIB="${GUEST_MEM_MIB:-128}"          # CirrOS's minimum
DATA_DISK_SIZE="${DATA_DISK_SIZE:-16M}"        # vdb, filled with random data
CIRROS_VERSION="${CIRROS_VERSION:-0.6.2}"
CIRROS_URL="${CIRROS_URL:-https://download.cirros-cloud.net/${CIRROS_VERSION}/cirros-${CIRROS_VERSION}-x86_64-disk.img}"
URI="qemu:///system"
IMAGES_DIR="/var/lib/libvirt/images"
BASE="${IMAGES_DIR}/cirros-${CIRROS_VERSION}-x86_64.qcow2"

# The service-owned tree; NC_BACKUP_ROOT moves it whole (the services read the
# same variable).
NCB_ROOT="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}"
API_CONFIG_OUT="${NCB_ROOT}/api/config.yaml"
GATEWAY_CONFIG_OUT="${NCB_ROOT}/gateway/config.yaml"
API_CONFIG_SRC="${API_CONFIG_SRC:-${SCRIPT_DIR}/hypervisor-api-config.yaml}"
GATEWAY_CONFIG_SRC="${GATEWAY_CONFIG_SRC:-${SCRIPT_DIR}/hypervisor-gateway-config.yaml}"
SSH_DIR="${NCB_ROOT}/api/qemu-ssh"       # nc-backup's client key / known_hosts / authorized_keys
PKI_DIR="${NCB_ROOT}/api/pki"            # CA cert + admin/gateway/metrics client certs
QEMU_TLS_DIR="${NCB_ROOT}/api/qemu-tls"  # client certs for qemu+tls://
TLS_DIR="${NCB_ROOT}/tls"                # server cert/key + CA copy
GATEWAY_MTLS_DIR="${NCB_ROOT}/gateway/mtls"
# Backup storage (the default repository's dir in hypervisor-api-config.yaml).
BACKUP_DIR="${BACKUP_DIR:-/var/lib/nc-backup}"
# A libvirt dir pool, where restores of file disks land.
RESTORE_POOL="${RESTORE_POOL:-lab-restore}"

SSHD_DROPIN="${SSHD_DROPIN:-/etc/ssh/sshd_config.d/10-nc-backup.conf}"
ROOT_KNOWN_HOSTS="${ROOT_KNOWN_HOSTS:-/root/.ssh/known_hosts}"
SUDOERS_FILE="${SUDOERS_FILE:-/etc/sudoers.d/nc-backup}"
APPARMOR_LOCAL="${APPARMOR_LOCAL:-/etc/apparmor.d/local/abstractions/libvirt-qemu}"
APPARMOR_MARK="# nc-backup: allow virtnbdbackup NBD sockets/scratch"
NBD_MODULES_LOAD="${NBD_MODULES_LOAD:-/etc/modules-load.d/nbd.conf}"
NBD_MODPROBE_CONF="${NBD_MODPROBE_CONF:-/etc/modprobe.d/nbd.conf}"
NBD_MAX_PART="${NBD_MAX_PART:-16}"
# virtnbdbackup comes from the project's pinned .deb, not apt: the archive lags
# and misses --json log output (2.53), which nc-backup needs.
VIRTNBDBACKUP_VERSION="${VIRTNBDBACKUP_VERSION:-2.55}"
PKGS=(libvirt-daemon-system libvirt-clients qemu-utils qemu-system-x86 nbdkit nbdkit-plugin-python swtpm swtpm-tools openssh-server curl)

# Extra public key authorized for root (a separate nc-backup server).
AUTHORIZED_KEY="${KEY:-}"
[ -z "${KEY_FILE:-}" ] || AUTHORIZED_KEY="$(cat "$KEY_FILE")"

# Ceph: a single-node MicroCeph cluster. Loop-file OSDs need size x count free
# under /var/snap; three OSDs are the minimum for the default 3 replicas.
MICROCEPH_CHANNEL="${MICROCEPH_CHANNEL:-squid/stable}"
CEPH_OSD_SIZE="${CEPH_OSD_SIZE:-4G}"
CEPH_OSD_COUNT="${CEPH_OSD_COUNT:-3}"
# Block devices to use as OSDs instead of loop files (space separated). They are
# WIPED, and only ever added while the cluster has no OSD yet.
CEPH_OSD_DISKS="${CEPH_OSD_DISKS:-}"
# Monitor address; default: this host's primary IP. Set it when clients reach
# the host on another interface.
CEPH_MON_IP="${CEPH_MON_IP:-}"
# The lab's own pool + cephx user; the key sits in a libvirt secret, as on any
# KVM host with librbd disks.
CEPH_POOL="${CEPH_POOL:-libvirt}"
CEPH_USER="${CEPH_USER:-libvirt}"
CEPH_SECRET_UUID="${CEPH_SECRET_UUID:-cafe0000-0000-4000-8000-0000000000ce}"
# A second pool the lab user may use: where a restore into another pool lands.
CEPH_RESTORE_POOL="${CEPH_RESTORE_POOL:-libvirt-restore}"
# For CloudStack primary storage (protocol RBD): its own pool + user, so
# CloudStack's key can't touch the lab pool.
CS_POOL="${CS_POOL:-cloudstack}"
CS_USER="${CS_USER:-cloudstack}"
# rbd CLI + librbd for the host, and the rbd drivers qemu and libvirt (storage
# pools, which the CloudStack agent uses) load on demand.
CEPH_PKGS=(snapd ceph-common qemu-block-extra libvirt-daemon-driver-storage-rbd)
# The snap's own commands, by full path: always the cluster admin, and never
# confused with ceph-common's /usr/bin/{ceph,rbd}.
MICROCEPH="/snap/bin/microceph"
CEPH="/snap/bin/microceph.ceph"
RBD="/snap/bin/microceph.rbd"

# CloudStack: a management server from the official packages (the image of a
# CloudStack committer, pinned by digest) and its database, in two containers.
# A fresh install's login is admin/password, so the port is published on
# loopback unless CLOUDSTACK_BIND says otherwise.
CLOUDSTACK_IMAGE="${CLOUDSTACK_IMAGE:-weizhouapache/cloudstack-management:4.22.1.0@sha256:05fe9466a5c247fdf296fb99313b55cf3c820c63a8807cfc099fb5edab550e1c}"
CLOUDSTACK_DB_IMAGE="${CLOUDSTACK_DB_IMAGE:-mysql:8.4}"
CLOUDSTACK_NAME="${CLOUDSTACK_NAME:-nc-backup-cloudstack}"
CLOUDSTACK_BIND="${CLOUDSTACK_BIND:-127.0.0.1}"
CLOUDSTACK_PORT="${CLOUDSTACK_PORT:-8080}"
CLOUDSTACK_TIMEOUT="${CLOUDSTACK_TIMEOUT:-900}"   # seconds to wait for the API
DOCKER="${DOCKER:-docker}"

log()  { echo "==> $*"; }
warn() { echo "WARN: $*" >&2; }
die()  { echo "ERROR: $*" >&2; exit 1; }

have_systemd() { command -v systemctl >/dev/null && [ -d /run/systemd/system ]; }

apt_install() {  # <package>…  (only the missing ones)
  local missing=() p
  for p in "$@"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
  [ "${#missing[@]}" -gt 0 ] || return 0
  command -v apt-get >/dev/null || die "the lab targets apt-based distros (Ubuntu/Debian)"
  log "Installing packages: ${missing[*]}"
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
}

# Best-effort primary IP: the Ceph monitor address and the qemu+ssh URI hint.
host_ip() {
  local ip
  ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}' || true)"
  echo "${ip:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
}

# Parse a qemu size (64M / 2G / bytes) into bytes.
to_bytes() {
  case "$1" in
    *[Gg]) echo $(( ${1%[Gg]} * 1073741824 )) ;;
    *[Mm]) echo $(( ${1%[Mm]} * 1048576 )) ;;
    *[Kk]) echo $(( ${1%[Kk]} * 1024 )) ;;
    *)     echo "$1" ;;
  esac
}

# ---- packages + libvirt --------------------------------------------------------
step_packages() {
  apt_install "${PKGS[@]}"
  # apt installs the .deb so its compiled deps (python3-libnbd/-libvirt) resolve
  # from the archive.
  local cur deb url tmp
  cur="$(command -v virtnbdbackup >/dev/null && virtnbdbackup --version 2>&1 | grep -oE '[0-9]+\.[0-9]+' | head -1 || true)"
  [ "$cur" != "$VIRTNBDBACKUP_VERSION" ] || return 0
  deb="virtnbdbackup_${VIRTNBDBACKUP_VERSION}-1_all.deb"
  url="https://github.com/abbbi/virtnbdbackup/releases/download/v${VIRTNBDBACKUP_VERSION}/${deb}"
  log "Installing virtnbdbackup ${VIRTNBDBACKUP_VERSION} from ${url}…"
  tmp="$(mktemp -d)"
  curl -fsSL -o "${tmp}/${deb}" "$url" || die "could not download ${url}"
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${tmp}/${deb}" \
    || die "failed to install ${deb}"
  rm -rf "$tmp"
}

step_libvirt() {
  log "Ensuring libvirtd + virtlogd are running…"
  if have_systemd; then
    systemctl enable --now virtlogd.socket 2>/dev/null || systemctl enable --now virtlogd 2>/dev/null || true
    systemctl enable --now libvirtd 2>/dev/null \
      || systemctl enable --now libvirtd.socket 2>/dev/null \
      || die "could not start libvirtd via systemd"
  else
    pgrep -x virtlogd >/dev/null || virtlogd -d
    pgrep -x libvirtd >/dev/null || libvirtd -d
  fi
  for _ in $(seq 1 30); do [ -S /var/run/libvirt/libvirt-sock ] && break; sleep 0.5; done
  virsh -c "$URI" version >/dev/null || die "libvirt is not reachable at ${URI}"

  if virsh -c "$URI" net-info default >/dev/null 2>&1; then
    virsh -c "$URI" net-autostart default >/dev/null 2>&1 || true
    virsh -c "$URI" net-start default >/dev/null 2>&1 || true   # already-active is fine
  else
    warn "no 'default' network defined; guests will boot without a NIC"
  fi
}

# ---- guests ------------------------------------------------------------------
# The boot disk source. The disk contents don't matter: the guests exist only
# to be backed up.
ensure_base() {
  mkdir -p "$IMAGES_DIR"
  [ -f "$BASE" ] && return 0
  log "Downloading CirrOS ${CIRROS_VERSION} (~20MB)…"
  curl -fL --retry 3 -o "${BASE}.part" "$CIRROS_URL" || die "CirrOS download failed: $CIRROS_URL"
  mv "${BASE}.part" "$BASE"
}

boot_disk() {  # <name> -> standalone bootable qcow2 from CirrOS
  local path="${IMAGES_DIR}/$1.qcow2"
  [ -f "$path" ] || qemu-img convert -f qcow2 -O qcow2 "$BASE" "$path"
  echo "$path"
}

# Fill <total> bytes of a disk with random data, format-aware via qemu-io (a raw
# dd would corrupt a qcow2 header). Chunked: qemu-io's `write` buffers the whole
# length in memory.
FILL_CHUNK_BYTES=$(( 64 * 1048576 ))
fill_disk() {  # <path> <fmt> <total-bytes>
  local path="$1" fmt="$2" total="$3" off=0 len
  while [ "$off" -lt "$total" ]; do
    len=$(( total - off < FILL_CHUNK_BYTES ? total - off : FILL_CHUNK_BYTES ))
    qemu-io -f "$fmt" -c "write -s /dev/urandom $off $len" "$path" >/dev/null
    off=$(( off + len ))
  done
}

# Secondary disk (vdb), filled with data before the domain exists: a fully
# sparse disk reports zero allocation and virtnbdbackup skips it.
data_disk() {  # <name>
  local path="${IMAGES_DIR}/$1-vdb.qcow2"
  if [ ! -f "$path" ]; then
    qemu-img create -f qcow2 "$path" "$DATA_DISK_SIZE" >/dev/null
    fill_disk "$path" qcow2 "$(to_bytes "$DATA_DISK_SIZE")"
  fi
  echo "$path"
}

disk_xml() {   # <dev> <fmt> <path>
  printf "    <disk type='file' device='disk'>\n      <driver name='qemu' type='%s'/>\n      <source file='%s'/>\n      <target dev='%s' bus='virtio'/>\n    </disk>\n" "$2" "$3" "$1"
}

define_guest() {  # <name> <uuid> <start:0|1> <disks_xml>
  local name="$1" uuid="$2" start="$3" disks_xml="$4"
  if ! virsh -c "$URI" dominfo "$name" >/dev/null 2>&1; then
    # KVM when available, else slow TCG emulation.
    local domtype="qemu" cpu_xml="" net_iface="" tmp
    if [ -e /dev/kvm ] && [ -w /dev/kvm ]; then
      domtype="kvm"; cpu_xml="<cpu mode='host-passthrough' check='none'/>"
    fi
    if virsh -c "$URI" net-info default >/dev/null 2>&1; then
      net_iface="<interface type='network'><source network='default'/><model type='virtio'/></interface>"
    fi
    tmp="$(mktemp)"
    cat >"$tmp" <<XML
<domain type='${domtype}'>
  <name>${name}</name>
  <uuid>${uuid}</uuid>
  <memory unit='MiB'>${GUEST_MEM_MIB}</memory>
  <vcpu>1</vcpu>
  <os><type arch='x86_64' machine='pc'>hvm</type><boot dev='hd'/></os>
  <features><acpi/></features>
  ${cpu_xml}
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
${disks_xml}
    ${net_iface}
    <serial type='pty'><target port='0'/></serial>
    <console type='pty'><target type='serial' port='0'/></console>
    <graphics type='vnc' port='-1' listen='127.0.0.1'/>
  </devices>
</domain>
XML
    virsh -c "$URI" define "$tmp"; rm -f "$tmp"
  fi
  if [ "$start" = "1" ] && [ "$(virsh -c "$URI" domstate "$name" 2>/dev/null)" != "running" ]; then
    virsh -c "$URI" start "$name" \
      || die "could not start ${name} (see /var/log/libvirt/qemu/${name}.log)"
  fi
}

# A libvirt dir pool: the target of restores of file disks.
dir_pool() {  # <name>
  if ! virsh -c "$URI" pool-info "$1" >/dev/null 2>&1; then
    virsh -c "$URI" pool-define-as "$1" dir --target "${IMAGES_DIR}/$1" >/dev/null
    virsh -c "$URI" pool-build "$1" >/dev/null
  fi
  virsh -c "$URI" pool-autostart "$1" >/dev/null
  virsh -c "$URI" pool-info "$1" | grep '^State: *running' >/dev/null || virsh -c "$URI" pool-start "$1" >/dev/null
}

# Full/incremental backups need a running domain with qcow2 dirty bitmaps; a
# shut off one gets offline copies.
step_guests() {
  ensure_base
  log "Defining guests…"
  define_guest "$QCOW_OFF" "$QCOW_OFF_UUID" 0 "$(disk_xml vda qcow2 "$(boot_disk "$QCOW_OFF")")"
  define_guest "$QCOW_ON" "$QCOW_ON_UUID" 1 "$(disk_xml vda qcow2 "$(boot_disk "$QCOW_ON")")"
  define_guest "$QCOW_TWO" "$QCOW_TWO_UUID" 1 \
    "$(disk_xml vda qcow2 "$(boot_disk "$QCOW_TWO")")$(disk_xml vdb qcow2 "$(data_disk "$QCOW_TWO")")"
  dir_pool "$RESTORE_POOL"
  virsh -c "$URI" list --all
}

# ---- SSH access: nc-backup connects as root@localhost -------------------------
# The lab config uses qemu+ssh://root@localhost/system, the path a remote
# nc-backup server takes. Everything lives in ${SSH_DIR}: the client key,
# known_hosts (pre-seeded: scanning your own loopback can't be MITMed) and
# authorized_keys (honored for root via an sshd drop-in).
authorize_key() {
  grep -qxF "$1" "${SSH_DIR}/authorized_keys" || echo "$1" >>"${SSH_DIR}/authorized_keys"
}

# virsh's ssh reads root's own known_hosts, not ${SSH_DIR}'s. The container
# links the two (deploy/docker-entrypoint.sh); so does this, for runs on the
# host. A file that is already there is kept and learns localhost's keys.
trust_localhost_as_root() {  # <scanned host keys>
  install -d -m 700 "$(dirname "$ROOT_KNOWN_HOSTS")"
  if [ ! -e "$ROOT_KNOWN_HOSTS" ] && [ ! -L "$ROOT_KNOWN_HOSTS" ]; then
    ln -s "${SSH_DIR}/known_hosts" "$ROOT_KNOWN_HOSTS"
  elif ! ssh-keygen -F localhost -f "$ROOT_KNOWN_HOSTS" >/dev/null 2>&1; then
    grep -v '^#' <<<"$1" >>"$ROOT_KNOWN_HOSTS"
  fi
}

# The invoking user's on-disk key, copied into ${SSH_DIR}. Echoes the copy's
# path; fails when there is none (agent-only session, or run as plain root).
reuse_session_key() {
  local u="${SUDO_USER:-}" home k
  [ -n "$u" ] && [ "$u" != "root" ] || return 1
  home="$(getent passwd "$u" | cut -d: -f6)"
  [ -n "$home" ] && [ -d "${home}/.ssh" ] || return 1
  for k in id_ed25519 id_ecdsa id_rsa; do
    if [ -f "${home}/.ssh/${k}" ] && [ -f "${home}/.ssh/${k}.pub" ]; then
      install -m 600 "${home}/.ssh/${k}" "${SSH_DIR}/${k}"
      install -m 644 "${home}/.ssh/${k}.pub" "${SSH_DIR}/${k}.pub"
      echo "${SSH_DIR}/${k}"
      return 0
    fi
  done
  return 1
}

# nc-backup's client key: one already in ${SSH_DIR}, else the invoking user's,
# else a new one.
client_key() {
  local k
  for k in id_ed25519 id_ecdsa id_rsa; do
    [ -f "${SSH_DIR}/${k}" ] && { echo "${SSH_DIR}/${k}"; return 0; }
  done
  reuse_session_key && return 0
  ssh-keygen -q -t ed25519 -N "" -C "nc-backup@$(hostname -s)" -f "${SSH_DIR}/id_ed25519"
  echo "${SSH_DIR}/id_ed25519"
}

step_ssh() {
  local key scanned line attempt
  install -d -m 700 "$SSH_DIR"
  touch "${SSH_DIR}/authorized_keys" && chmod 600 "${SSH_DIR}/authorized_keys"
  key="$(client_key)"
  authorize_key "$(cat "${key}.pub")"
  if [ -n "$AUTHORIZED_KEY" ]; then
    log "Authorizing the provided key for root (qemu+ssh access)…"
    authorize_key "$AUTHORIZED_KEY"
  fi

  # Key-only root login, reading authorized_keys from the nc-backup dir too.
  if [ ! -f "$SSHD_DROPIN" ]; then
    log "Installing sshd drop-in ${SSHD_DROPIN}…"
    install -d -m 755 "$(dirname "$SSHD_DROPIN")"
    cat >"$SSHD_DROPIN" <<CONF
# Managed by nc-backup scripts/Makefile; removed by its teardown target.
PermitRootLogin prohibit-password
Match User root
    AuthorizedKeysFile .ssh/authorized_keys ${SSH_DIR}/authorized_keys
CONF
    if command -v sshd >/dev/null 2>&1 && ! sshd -t 2>/dev/null; then
      rm -f "$SSHD_DROPIN"
      die "sshd rejected the generated drop-in ${SSHD_DROPIN}; removed it."
    fi
  fi
  if have_systemd; then
    systemctl enable --now ssh 2>/dev/null || systemctl enable --now sshd 2>/dev/null || true
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else
    pgrep -x sshd >/dev/null || /usr/sbin/sshd
  fi

  # localhost is libvirt's host, 127.0.0.1 the hypervisor's nbd_ip, which
  # nc-backup's own ssh commands go to.
  scanned="$(ssh-keyscan -T 5 localhost 127.0.0.1 2>/dev/null || true)"
  [ -n "$scanned" ] || die "ssh-keyscan localhost returned nothing: is sshd running?"
  touch "${SSH_DIR}/known_hosts" && chmod 600 "${SSH_DIR}/known_hosts"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    grep -qxF "$line" "${SSH_DIR}/known_hosts" || echo "$line" >>"${SSH_DIR}/known_hosts"
  done <<<"$scanned"
  trust_localhost_as_root "$scanned"

  # The credentials nc-backup's runner uses; BatchMode forbids prompts, so a
  # broken drop-in/key/permission fails here instead of at the first backup.
  # One retry covers sshd still reloading.
  for attempt in 1 2; do
    if ssh -i "$key" -o BatchMode=yes -o IdentitiesOnly=yes \
        -o UserKnownHostsFile="${SSH_DIR}/known_hosts" -o StrictHostKeyChecking=yes \
        -o ConnectTimeout=10 root@localhost true 2>/dev/null; then
      log "SSH auth verified (root@localhost, key ${key})."
      return 0
    fi
    [ "$attempt" = 2 ] || sleep 2
  done
  die "SSH key auth to root@localhost failed. Check ${SSHD_DROPIN} and ${SSH_DIR}/authorized_keys, then debug with:
  ssh -v -i ${key} -o IdentitiesOnly=yes -o UserKnownHostsFile=${SSH_DIR}/known_hosts root@localhost true"
}

# ---- host access for the runner ------------------------------------------------
# Passwordless sudo for exactly the commands the lab config runs as root, for
# the invoking (non-root) user. Validated before it is installed.
step_sudoers() {
  local user="${SUDO_USER:-}" cmds=() c p joined tmp
  if [ -z "$user" ] || [ "$user" = "root" ]; then
    warn "no unprivileged invoking user (run through sudo); skipping the sudoers drop-in."
    return 0
  fi
  for c in virsh virtnbdbackup virtnbdrestore; do
    p="$(command -v "$c" 2>/dev/null || true)"
    [ -n "$p" ] || die "${c} not found on PATH"
    cmds+=("$p")
  done
  joined="$(IFS=,; echo "${cmds[*]}")"
  tmp="$(mktemp)"
  {
    echo "# Managed by nc-backup scripts/Makefile; removed by its teardown target."
    echo "${user} ALL=(root) NOPASSWD: ${joined}"
  } >"$tmp"
  if ! visudo -cf "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    die "generated sudoers rule failed 'visudo -c'; not installed."
  fi
  install -m 0440 -o root -g root "$tmp" "$SUDOERS_FILE"
  rm -f "$tmp"
  log "${user} may run ${cmds[*]} without a password (${SUDOERS_FILE})."
}

# The confined guest qemu cannot create the NBD sockets virtnbdbackup places
# under /var/tmp ("Failed to bind socket … Permission denied"): add a local
# override to the libvirt-qemu abstraction. No-op without AppArmor.
step_apparmor() {
  command -v apparmor_parser >/dev/null 2>&1 || return 0
  if command -v aa-enabled >/dev/null 2>&1 && ! aa-enabled --quiet 2>/dev/null; then
    return 0
  fi
  [ -e /etc/apparmor.d/abstractions/libvirt-qemu ] || return 0

  if ! { [ -f "$APPARMOR_LOCAL" ] && grep -qF "$APPARMOR_MARK" "$APPARMOR_LOCAL"; }; then
    log "Adding AppArmor exception for virtnbdbackup sockets to ${APPARMOR_LOCAL}…"
    install -d -m 0755 "$(dirname "$APPARMOR_LOCAL")"
    {
      echo "$APPARMOR_MARK"
      echo "/var/tmp/virtnbdbackup.* rw,"
    } >>"$APPARMOR_LOCAL"
  fi
  # Reparse, and re-apply to running guests so no VM restart is needed.
  if have_systemd; then systemctl reload apparmor 2>/dev/null || true; fi
  local prof
  for prof in /etc/apparmor.d/libvirt/libvirt-*; do
    [ -f "$prof" ] || continue
    case "$prof" in *.files) continue ;; esac
    apparmor_parser -r "$prof" 2>/dev/null || true
  done
}

# File-restore mounts map a backup chain to /dev/nbdN, so the host needs the nbd
# module with partition scanning, also after a reboot.
step_nbd() {
  install -d -m 0755 "$(dirname "$NBD_MODULES_LOAD")" "$(dirname "$NBD_MODPROBE_CONF")"
  echo "nbd" >"$NBD_MODULES_LOAD"
  echo "options nbd max_part=${NBD_MAX_PART}" >"$NBD_MODPROBE_CONF"
  # Loaded without partition support: reload (only possible when unused).
  if [ -r /sys/module/nbd/parameters/max_part ] && [ "$(cat /sys/module/nbd/parameters/max_part)" -lt 1 ]; then
    modprobe -r nbd 2>/dev/null || warn "nbd module in use; reboot to apply max_part."
  fi
  modprobe nbd max_part="${NBD_MAX_PART}" 2>/dev/null \
    || warn "could not load the nbd module; file-restore mounts will be unavailable."
}

# ---- nc-backup configs + certificates ------------------------------------------
step_config() {
  # Dirs that hold private keys are root-only.
  install -d -m 700 "$(dirname "$API_CONFIG_OUT")" "$(dirname "$GATEWAY_CONFIG_OUT")" \
    "$SSH_DIR" "$PKI_DIR" "$QEMU_TLS_DIR" "$TLS_DIR" "$GATEWAY_MTLS_DIR"
  # Always overwritten: the installed files are copies of the in-repo examples
  # (edit the source). 0600: the gateway file carries its session secret.
  log "Installing the lab configs under ${NCB_ROOT}…"
  install -m 600 "$API_CONFIG_SRC" "$API_CONFIG_OUT"
  install -m 600 "$GATEWAY_CONFIG_SRC" "$GATEWAY_CONFIG_OUT"

  # tls init: the server cert both listeners present + its CA. pki init: the
  # client CA + client certs, and the gateway's staged mTLS bundle, which holds
  # a copy of the server CA; so tls init runs first. Both leave existing
  # certificates alone.
  if ! "$NCB_PY" -c 'import nc_backup' >/dev/null 2>&1; then
    warn "nc_backup is not importable with ${NCB_PY} (set NCB_PY): no certificates generated; serve-api will not start without them."
    return 0
  fi
  "$NCB_PY" -m nc_backup.cli --config "$API_CONFIG_OUT" tls init --gateway-config "$GATEWAY_CONFIG_OUT"
  "$NCB_PY" -m nc_backup.cli --config "$API_CONFIG_OUT" pki init
  # The gateway config lists this host twice (local/local2); bundle paths are
  # derived from the id.
  local id
  for id in local local2; do
    install -d -m 700 "${GATEWAY_MTLS_DIR}/${id}"
    install -m 644 "${GATEWAY_MTLS_DIR}/gateway.pem" "${GATEWAY_MTLS_DIR}/${id}/client.pem"
    install -m 600 "${GATEWAY_MTLS_DIR}/gateway.key" "${GATEWAY_MTLS_DIR}/${id}/client.key"
    install -m 644 "${GATEWAY_MTLS_DIR}/cacert.pem" "${GATEWAY_MTLS_DIR}/${id}/cacert.pem"
  done
}

step_summary() {
  local ip; ip="$(host_ip)"
  cat <<EOF

==> Hypervisor ready.
    ${QCOW_OFF}      (${QCOW_OFF_UUID})  $(virsh -c "$URI" domstate "$QCOW_OFF" 2>/dev/null)   vda qcow2
    ${QCOW_ON}       (${QCOW_ON_UUID})  $(virsh -c "$URI" domstate "$QCOW_ON" 2>/dev/null)   vda qcow2
    ${QCOW_TWO}  (${QCOW_TWO_UUID})  $(virsh -c "$URI" domstate "$QCOW_TWO" 2>/dev/null)   vda + vdb qcow2
    restore pool:    ${RESTORE_POOL} (${IMAGES_DIR}/${RESTORE_POOL})
    api config:      ${API_CONFIG_OUT}
    gateway config:  ${GATEWAY_CONFIG_OUT}
    local URI:       qemu+ssh://root@localhost/system  (key + known_hosts in ${SSH_DIR})
    remote URI:      qemu+ssh://root@${ip:-<this-host-ip>}/system  (authorize the server's key with KEY= or KEY_FILE=)

Back them up with nc-backup (sudo: the ssh client key is root-only):

  sudo python -m nc_backup serve-api --config-file ${API_CONFIG_OUT} &   # API on https://localhost:8443
  # Optional web UI (via the gateway): https://localhost:9443
  # sudo python -m nc_backup serve-gateway --config-file ${GATEWAY_CONFIG_OUT} &
  sudo python -m nc_backup.cli backup ${QCOW_OFF_UUID} --level copy    # offline copy
  sudo python -m nc_backup.cli backup ${QCOW_ON_UUID} --level full     # then --level inc
EOF
}

# Guests + disks, the restore pool, backup storage, the generated certificates,
# and every host change above. Keeps packages, libvirtd/sshd, the SSH keys, the config files
# and the CirrOS image.
step_teardown() {
  local name dir
  for name in "${FILE_GUESTS[@]}"; do
    log "Destroying + undefining ${name}…"
    virsh -c "$URI" destroy "$name" 2>/dev/null || true
    virsh -c "$URI" undefine "$name" 2>/dev/null || true
    rm -f "${IMAGES_DIR}/${name}.qcow2" "${IMAGES_DIR}/${name}-vdb.qcow2"
  done
  virsh -c "$URI" pool-destroy "$RESTORE_POOL" >/dev/null 2>&1 || true
  virsh -c "$URI" pool-undefine "$RESTORE_POOL" >/dev/null 2>&1 || true
  rm -rf "${IMAGES_DIR:?}/${RESTORE_POOL:?}"
  # ${QEMU_TLS_DIR} is kept: operator-supplied. Guarded so an empty or root
  # override can never remove the filesystem.
  for dir in "$BACKUP_DIR" "$PKI_DIR" "$TLS_DIR" "$GATEWAY_MTLS_DIR"; do
    case "$dir" in
      ""|/) warn "refusing to remove '${dir}'." ;;
      *) [ ! -d "$dir" ] || { log "Removing ${dir}…"; rm -rf "${dir:?}"; } ;;
    esac
  done
  rm -f "$SUDOERS_FILE" "$NBD_MODULES_LOAD" "$NBD_MODPROBE_CONF"
  if [ "$(readlink "$ROOT_KNOWN_HOSTS" 2>/dev/null)" = "${SSH_DIR}/known_hosts" ]; then
    rm -f "$ROOT_KNOWN_HOSTS"
  fi
  if [ -f "$SSHD_DROPIN" ]; then
    rm -f "$SSHD_DROPIN"
    if have_systemd; then systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true; fi
  fi
  if [ -f "$APPARMOR_LOCAL" ] && grep -qF "$APPARMOR_MARK" "$APPARMOR_LOCAL"; then
    # Our marker line and the rule after it. '@' delimiter: the mark starts with '#'.
    sed -i "\@^${APPARMOR_MARK}\$@,+1d" "$APPARMOR_LOCAL"
    [ -s "$APPARMOR_LOCAL" ] || rm -f "$APPARMOR_LOCAL"
    if have_systemd; then systemctl reload apparmor 2>/dev/null || true; fi
  fi
  # Stays loaded while a device is mapped.
  [ ! -d /sys/module/nbd ] || modprobe -r nbd 2>/dev/null || true
}

# ---- Ceph (MicroCeph) ----------------------------------------------------------
# Pools with the rbd application, and a cephx user confined to them.
ceph_pools_and_user() {  # <user> <pool>…
  local user="$1" pool osd=""
  shift
  for pool in "$@"; do
    if ! "$CEPH" osd pool ls | grep -xF "$pool" >/dev/null; then
      log "Creating RBD pool ${pool}…"
      "$CEPH" osd pool create "$pool" >/dev/null
    fi
    # Blocks until the pool's PGs are active; bounded so a sick cluster can't hang.
    timeout 180 "$RBD" pool init "$pool"
    osd="${osd:+${osd}, }profile rbd pool=${pool}"
  done
  "$CEPH" auth get "client.${user}" >/dev/null 2>&1 \
    || "$CEPH" auth get-or-create "client.${user}" >/dev/null
  "$CEPH" auth caps "client.${user}" mon 'profile rbd' osd "$osd" >/dev/null
}

# A libvirt storage pool over a Ceph pool, named after it: what nc-backup
# lists as the targets of a Ceph RBD restore.
ceph_libvirt_pool() {  # <ceph pool>
  local xml
  if ! virsh -c "$URI" pool-info "$1" >/dev/null 2>&1; then
    xml="$(mktemp)"
    cat >"$xml" <<EOF
<pool type='rbd'>
  <name>${1}</name>
  <source>
    <name>${1}</name>
    <host name='$(ceph_mon)'/>
    <auth type='ceph' username='${CEPH_USER}'><secret uuid='${CEPH_SECRET_UUID}'/></auth>
  </source>
</pool>
EOF
    virsh -c "$URI" pool-define "$xml" >/dev/null
    rm -f "$xml"
  fi
  virsh -c "$URI" pool-autostart "$1" >/dev/null
  virsh -c "$URI" pool-info "$1" | grep '^State: *running' >/dev/null \
    || virsh -c "$URI" pool-start "$1" >/dev/null
}

# The lab user's key in a libvirt secret: qemu reads it to open the disks, and
# nc-backup reads it on the host to run rbd. The key goes through a 0600 file,
# never a command line; the snap's output comes through a pipe because its
# confinement can't write to arbitrary host paths.
ceph_libvirt_secret() {
  local xml keyfile
  if ! virsh -c "$URI" secret-dumpxml "$CEPH_SECRET_UUID" >/dev/null 2>&1; then
    xml="$(mktemp)"
    cat >"$xml" <<XML
<secret ephemeral='no' private='no'>
  <uuid>${CEPH_SECRET_UUID}</uuid>
  <usage type='ceph'><name>client.${CEPH_USER} secret</name></usage>
</secret>
XML
    virsh -c "$URI" secret-define "$xml" >/dev/null
    rm -f "$xml"
  fi
  keyfile="$(mktemp)"
  "$CEPH" auth get-key "client.${CEPH_USER}" >"$keyfile"
  virsh -c "$URI" secret-set-value "$CEPH_SECRET_UUID" --file "$keyfile" >/dev/null
  rm -f "$keyfile"
}

# The monitor's real address: the host IP may differ from the one the cluster
# was bootstrapped with.
ceph_mon() {
  local dump
  dump="$("$CEPH" mon dump 2>/dev/null)" || return 0
  grep -oE 'v[12]:[0-9.]+' <<<"$dump" | head -1 | cut -d: -f2 || true
}

step_ceph_cluster() {
  have_systemd || die "MicroCeph is a snap and needs systemd."
  local mon_ip="${CEPH_MON_IP:-$(host_ip)}"
  [ -n "$mon_ip" ] || die "no host IP for the Ceph monitor (set CEPH_MON_IP)."

  local had_driver=1
  dpkg -s libvirt-daemon-driver-storage-rbd >/dev/null 2>&1 || had_driver=0
  apt_install "${CEPH_PKGS[@]}"
  if [ "$had_driver" = 0 ]; then
    # libvirtd loads its rbd storage driver at start; running guests are unaffected.
    systemctl restart libvirtd
    for _ in $(seq 1 30); do virsh -c "$URI" version >/dev/null 2>&1 && break; sleep 0.5; done
  fi

  if ! snap list microceph >/dev/null 2>&1; then
    log "Installing the MicroCeph snap (${MICROCEPH_CHANNEL})…"
    snap install microceph --channel="$MICROCEPH_CHANNEL"
  fi
  # Ceph upgrades are deliberate, not a background snap refresh.
  snap refresh --hold microceph >/dev/null 2>&1 || true

  local try
  if ! "$MICROCEPH" cluster list >/dev/null 2>&1; then
    # On a host IP, not loopback, so other hosts and a CloudStack management
    # server can reach it.
    log "Bootstrapping a single-node Ceph cluster (monitor ${mon_ip})…"
    # Retried: right after the snap install its daemon may not be listening yet.
    for try in 1 2 3 4 5; do
      "$MICROCEPH" cluster bootstrap --mon-ip "$mon_ip" && break
      [ "$try" != 5 ] || die "microceph bootstrap failed."
      sleep 5
    done
  fi

  local osds want need avail disks=() d up=0
  osds="$("$CEPH" osd ls | wc -l)"
  if [ -n "$CEPH_OSD_DISKS" ]; then
    read -r -a disks <<<"$CEPH_OSD_DISKS"
    want="${#disks[@]}"
    # Only into an OSD-less cluster: --wipe must never reach a disk in use.
    if [ "$osds" -eq 0 ]; then
      for d in "${disks[@]}"; do [ -b "$d" ] || die "${d} is not a block device."; done
      log "Adding OSDs on ${disks[*]} (wiped)…"
      "$MICROCEPH" disk add "${disks[@]}" --wipe
    fi
  else
    want="$CEPH_OSD_COUNT"
    if [ "$osds" -lt "$want" ]; then
      need=$(( $(to_bytes "$CEPH_OSD_SIZE") * (want - osds) + 1073741824 ))
      avail="$(df --output=avail -B1 /var/snap | tail -1 | tr -d ' ')"
      [ "$avail" -ge "$need" ] \
        || die "not enough free space for the Ceph OSDs (need $(( need >> 30 ))G under /var/snap)."
      log "Adding $(( want - osds )) loop-file OSD(s) of ${CEPH_OSD_SIZE}…"
      "$MICROCEPH" disk add "loop,${CEPH_OSD_SIZE},$(( want - osds ))"
    fi
  fi
  for _ in $(seq 1 60); do
    up="$("$CEPH" osd stat -f json 2>/dev/null | grep -oE '"num_up_osds": *[0-9]+' | grep -oE '[0-9]+$' || true)"
    [ "${up:-0}" -ge "$want" ] && break
    sleep 2
  done
  [ "${up:-0}" -ge "$want" ] || die "the Ceph OSDs did not come up."

  ceph_pools_and_user "$CEPH_USER" "$CEPH_POOL" "$CEPH_RESTORE_POOL"
  ceph_pools_and_user "$CS_USER" "$CS_POOL"
  ceph_libvirt_secret
  ceph_libvirt_pool "$CEPH_POOL"
  ceph_libvirt_pool "$CEPH_RESTORE_POOL"
  cat <<EOF

==> Ceph ready: $("$CEPH" health)
    monitor:     $(ceph_mon)
    lab:         pools ${CEPH_POOL} and ${CEPH_RESTORE_POOL} (also libvirt pools), user client.${CEPH_USER}
                 (libvirt secret ${CEPH_SECRET_UUID})
    cloudstack:  primary storage with protocol RBD: pool ${CS_POOL}, user ${CS_USER};
                 its secret: sudo ${CEPH} auth get-key client.${CS_USER}
EOF
}

# An RBD image built from stdin (a pipe: the snap can't read host files).
# Existing images are kept.
rbd_import() {  # <image>   (data on stdin)
  if "$RBD" info "${CEPH_POOL}/$1" >/dev/null 2>&1; then cat >/dev/null; return 0; fi
  "$RBD" import --no-progress - "${CEPH_POOL}/$1"
}

rbd_disk_xml() {  # <dev> <image> <monitor>
  printf "    <disk type='network' device='disk'>\n      <driver name='qemu' type='raw'/>\n      <auth username='%s'>\n        <secret type='ceph' uuid='%s'/>\n      </auth>\n      <source protocol='rbd' name='%s/%s'>\n        <host name='%s'/>\n      </source>\n      <target dev='%s' bus='virtio'/>\n    </disk>\n" \
    "$CEPH_USER" "$CEPH_SECRET_UUID" "$CEPH_POOL" "$2" "$3" "$1"
}

# The file guests' three on RBD (librbd network disks).
step_ceph_guests() {
  local mon raw name
  mon="$(ceph_mon)"
  [ -n "$mon" ] || die "no Ceph cluster on this host."
  ensure_base
  raw="$(mktemp)"
  qemu-img convert -f qcow2 -O raw "$BASE" "$raw"
  # Through a pipe: the snap may not read a host file, even as its stdin.
  for name in "${RBD_GUESTS[@]}"; do cat "$raw" | rbd_import "${name}-vda"; done
  rm -f "$raw"
  # Random data, so the disk has allocated extents to back up.
  head -c "$(to_bytes "$DATA_DISK_SIZE")" /dev/urandom | rbd_import "${RBD_TWO}-vdb"
  define_guest "$RBD_OFF" "$RBD_OFF_UUID" 0 "$(rbd_disk_xml vda "${RBD_OFF}-vda" "$mon")"
  define_guest "$RBD_ON" "$RBD_ON_UUID" 1 "$(rbd_disk_xml vda "${RBD_ON}-vda" "$mon")"
  define_guest "$RBD_TWO" "$RBD_TWO_UUID" 1 \
    "$(rbd_disk_xml vda "${RBD_TWO}-vda" "$mon")$(rbd_disk_xml vdb "${RBD_TWO}-vdb" "$mon")"
  for name in "${RBD_GUESTS[@]}"; do log "${name} $(virsh -c "$URI" domstate "$name")"; done
}

# The path nc-backup takes: the host's own rbd, as the lab user, with the key
# read from the libvirt secret.
rbd_as_lab_user() {  # <rbd args>…
  local keyfile rc=0
  keyfile="$(mktemp)"
  virsh -c "$URI" secret-get-value "$CEPH_SECRET_UUID" >"$keyfile"
  rbd -m "$(ceph_mon)" --id "$CEPH_USER" --keyfile "$keyfile" "$@" 2>/dev/null || rc=$?
  rm -f "$keyfile"
  return "$rc"
}

step_ceph_check() {
  local health images
  health="$("$CEPH" health)"
  case "$health" in HEALTH_ERR*) die "Ceph: ${health}" ;; esac
  images="$(rbd_as_lab_user ls "$CEPH_POOL" || true)"
  grep -qxF "${RBD_TWO}-vdb" <<<"$images" \
    || die "client.${CEPH_USER} cannot list ${RBD_TWO}-vdb in pool ${CEPH_POOL}."
  rbd_as_lab_user ls "$CEPH_RESTORE_POOL" >/dev/null \
    || die "client.${CEPH_USER} cannot use pool ${CEPH_RESTORE_POOL}."
  ! rbd_as_lab_user ls "$CS_POOL" >/dev/null \
    || die "client.${CEPH_USER} can read pool ${CS_POOL}: its caps are too wide."
  local name
  for name in "$RBD_ON" "$RBD_TWO"; do
    [ "$(virsh -c "$URI" domstate "$name")" = running ] || die "${name} is not running."
  done
  log "Ceph OK: ${health}; client.${CEPH_USER} confined to ${CEPH_POOL} and ${CEPH_RESTORE_POOL}; guests running."
}

# The RBD guests, their images, the libvirt pools and the libvirt secret. The
# cluster stays.
step_ceph_teardown() {
  local name image pool
  for name in "${RBD_GUESTS[@]}"; do
    virsh -c "$URI" destroy "$name" 2>/dev/null || true
    virsh -c "$URI" undefine "$name" 2>/dev/null || true
  done
  for pool in "$CEPH_POOL" "$CEPH_RESTORE_POOL"; do
    virsh -c "$URI" pool-destroy "$pool" >/dev/null 2>&1 || true
    virsh -c "$URI" pool-undefine "$pool" >/dev/null 2>&1 || true
  done
  if [ -x "$RBD" ]; then
    for image in "${RBD_OFF}-vda" "${RBD_ON}-vda" "${RBD_TWO}-vda" "${RBD_TWO}-vdb"; do
      # Snapshots first (nc-backup leaves one per image), or the image stays.
      "$RBD" snap purge --no-progress "${CEPH_POOL}/${image}" >/dev/null 2>&1 || true
      "$RBD" rm --no-progress "${CEPH_POOL}/${image}" >/dev/null 2>&1 || true
    done
  fi
  virsh -c "$URI" secret-undefine "$CEPH_SECRET_UUID" >/dev/null 2>&1 || true
}

# The whole cluster, with every pool and image in it.
step_ceph_purge() {
  step_ceph_teardown
  snap remove microceph --purge
}

# ---- CloudStack (management server + database containers) ---------------------
CS_DB="${CLOUDSTACK_NAME}-db"

# Runs in the management server container in place of the image's entrypoint,
# which boots systemd and so needs --privileged: database setup on the first
# start, then the server in the foreground as its own user, as the package's
# unit starts it.
# shellcheck disable=SC2016
CS_START='set -eu
if [ ! -e /etc/cloudstack/management/key ]; then
  until MYSQL_PWD="$DB_ROOT_PASSWORD" mysqladmin -h "$DB_HOST" -uroot --silent ping; do sleep 2; done
  cloudstack-setup-databases "cloud:${DB_PASSWORD}@${DB_HOST}" "--deploy-as=root:${DB_ROOT_PASSWORD}" \
    -e file -m "$MANAGEMENT_KEY" -k "$DATABASE_KEY" -i "$(hostname)"
fi
set -a; . /etc/default/cloudstack-management; set +a
cd /var/log/cloudstack/management
/usr/share/cloudstack-common/scripts/installer/pre-check.sh
exec runuser -u cloud -- /usr/bin/java $JAVA_OPTS -cp "$CLASSPATH" "$BOOTSTRAP_CLASS"'

cs_url() {
  local host="$CLOUDSTACK_BIND"
  [ "$host" != 0.0.0.0 ] || host=127.0.0.1
  echo "http://${host}:${CLOUDSTACK_PORT}/client/api"
}

cs_exists() { "$DOCKER" container inspect "$1" >/dev/null 2>&1; }

# The expressions are the literals in this file; the JSON is only data to them.
json() {  # <python expression over the document `d`>   (JSON on stdin)
  python3 -c 'import json, sys; d = json.load(sys.stdin); print(eval(sys.argv[1]))' "$1"
}

# A session as admin, by the fresh install's password.
cs_login() {
  local reply
  CS_JAR="$(mktemp)"
  trap 'rm -f "$CS_JAR"' EXIT
  reply="$(curl -fsS -c "$CS_JAR" -d 'command=login&username=admin&password=password&response=json' "$(cs_url)")"
  CS_SESSION="$(json 'd["loginresponse"]["sessionkey"]' <<<"$reply")"
  CS_ADMIN_ID="$(json 'd["loginresponse"]["userid"]' <<<"$reply")"
}

cs_session_call() {  # <query>
  curl -fsS -b "$CS_JAR" --get "$(cs_url)" --data-urlencode "sessionkey=${CS_SESSION}" --data "response=json&$1"
}

step_cloudstack() {
  local waited=0 url
  url="$(cs_url)"
  "$DOCKER" network inspect "$CLOUDSTACK_NAME" >/dev/null 2>&1 \
    || "$DOCKER" network create "$CLOUDSTACK_NAME" >/dev/null
  # The passwords and keys are made here and reach the containers through the
  # environment, not a command line. The database is not published.
  if cs_exists "$CS_DB"; then
    "$DOCKER" start "$CS_DB" >/dev/null
  else
    log "Starting ${CLOUDSTACK_DB_IMAGE} as ${CS_DB}…"
    MYSQL_ROOT_PASSWORD="$(openssl rand -hex 16)" "$DOCKER" run -d --name "$CS_DB" \
      --network "$CLOUDSTACK_NAME" --restart unless-stopped -e MYSQL_ROOT_PASSWORD "$CLOUDSTACK_DB_IMAGE" \
      --innodb-rollback-on-timeout=1 --innodb-lock-wait-timeout=600 --max-connections=350 \
      --log-bin=mysql-bin --binlog-format=ROW --server-id=1 >/dev/null
  fi
  if cs_exists "$CLOUDSTACK_NAME"; then
    "$DOCKER" start "$CLOUDSTACK_NAME" >/dev/null
  else
    log "Starting ${CLOUDSTACK_IMAGE%@*} as ${CLOUDSTACK_NAME}…"
    DB_HOST="$CS_DB" DB_ROOT_PASSWORD="$("$DOCKER" exec "$CS_DB" printenv MYSQL_ROOT_PASSWORD)" \
      DB_PASSWORD="$(openssl rand -hex 16)" MANAGEMENT_KEY="$(openssl rand -hex 16)" \
      DATABASE_KEY="$(openssl rand -hex 16)" "$DOCKER" run -d --name "$CLOUDSTACK_NAME" \
      --hostname cloudstack --network "$CLOUDSTACK_NAME" --restart unless-stopped \
      -p "${CLOUDSTACK_BIND}:${CLOUDSTACK_PORT}:8080" \
      -e DB_HOST -e DB_ROOT_PASSWORD -e DB_PASSWORD -e MANAGEMENT_KEY -e DATABASE_KEY \
      --entrypoint /bin/bash "$CLOUDSTACK_IMAGE" -c "$CS_START" >/dev/null
  fi
  log "Waiting for the management server (up to ${CLOUDSTACK_TIMEOUT}s)…"
  # Up when it refuses an unsigned call.
  until [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "${url}?command=listCapabilities")" = 401 ]; do
    [ "$waited" -lt "$CLOUDSTACK_TIMEOUT" ] \
      || die "the management server did not come up: ${DOCKER} logs ${CLOUDSTACK_NAME}"
    sleep 10; waited=$(( waited + 10 ))
  done
  cs_login
  if [ "$(cs_session_call "command=getUserKeys&id=${CS_ADMIN_ID}" | json '"apikey" in d["getuserkeysresponse"]["userkeys"]')" = False ]; then
    cs_session_call "command=registerUserKeys&id=${CS_ADMIN_ID}" >/dev/null
  fi
  log "CloudStack ready: API ${url}, UI ${url%/api}/ (admin / password). Keys: make cloudstack-env"
}

# The admin's API keys, as nc-backup's cluster link takes them.
step_cloudstack_env() {
  cs_login
  echo "CLOUDSTACK_URL=$(cs_url)"
  cs_session_call "command=getUserKeys&id=${CS_ADMIN_ID}" \
    | json '"CLOUDSTACK_API_KEY={apikey}\nCLOUDSTACK_SECRET_KEY={secretkey}".format(**d["getuserkeysresponse"]["userkeys"])'
}

# A signed request: lower-cased sorted query, HMAC-SHA1. The secret reaches
# python through the environment, not a command line.
step_cloudstack_check() {
  local url="" key="" secret="" name value query sig version
  while IFS='=' read -r name value; do
    case "$name" in
      CLOUDSTACK_URL) url="$value" ;;
      CLOUDSTACK_API_KEY) key="$value" ;;
      CLOUDSTACK_SECRET_KEY) secret="$value" ;;
    esac
  done < <(step_cloudstack_env)
  [ -n "$key" ] && [ -n "$secret" ] || die "no admin API keys."
  query="apikey=${key}&command=listCapabilities&response=json"
  sig="$(CS_SECRET="$secret" python3 -c '
import base64, hashlib, hmac, os, sys
mac = hmac.new(os.environ["CS_SECRET"].encode(), sys.argv[1].lower().encode(), hashlib.sha1)
print(base64.b64encode(mac.digest()).decode())' "$query")"
  version="$(curl -fsS --get "$url" --data "$query" --data-urlencode "signature=${sig}" \
    | json 'd["listcapabilitiesresponse"]["capability"]["cloudstackversion"]')"
  ! curl -fsS "${url}?command=listCapabilities&response=json" >/dev/null 2>&1 \
    || die "the API answered an unsigned request."
  log "CloudStack OK: ${version} answers a signed API call and refuses an unsigned one."
}

# Both containers with their data.
step_cloudstack_down() {
  "$DOCKER" rm -f -v "$CLOUDSTACK_NAME" "$CS_DB" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$CLOUDSTACK_NAME" >/dev/null 2>&1 || true
}

step="step_${1:-}"
declare -F "$step" >/dev/null || die "unknown step '${1:-}' (see scripts/Makefile)"
"$step"
