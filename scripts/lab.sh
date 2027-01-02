#!/usr/bin/env bash
#
# The steps behind scripts/Makefile: `lab.sh <step>` runs one. Use the Makefile;
# it orders the steps and lists the settings (`make -C scripts help`).
# Every step is idempotent. Settings come from the environment.
set -euo pipefail
# A failure inside $(…) fails the command around it too.
shopt -s inherit_errexit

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
# The admin's password is made here and kept in the management server's
# container; the port is published on loopback unless CLOUDSTACK_BIND says
# otherwise.
CLOUDSTACK_IMAGE="${CLOUDSTACK_IMAGE:-weizhouapache/cloudstack-management:4.23.0.0-ubuntu26@sha256:8c1a8e468781d9ba202e1423000e97a5faeafe1f09c7a94e5c56f769c89b0fd3}"
CLOUDSTACK_DB_IMAGE="${CLOUDSTACK_DB_IMAGE:-mysql:8.4}"
CLOUDSTACK_NAME="${CLOUDSTACK_NAME:-nc-backup-cloudstack}"
CLOUDSTACK_BIND="${CLOUDSTACK_BIND:-127.0.0.1}"
CLOUDSTACK_PORT="${CLOUDSTACK_PORT:-8080}"
CLOUDSTACK_TIMEOUT="${CLOUDSTACK_TIMEOUT:-900}"   # seconds to wait for the API
DOCKER="${DOCKER:-docker}"
# The agent, from the project's signed apt repository (key pinned by fingerprint).
CLOUDSTACK_VERSION="${CLOUDSTACK_VERSION:-4.23}"
CLOUDSTACK_REPO="https://download.cloudstack.org"
CLOUDSTACK_KEY_FPR="549A7B269985045A6CA8F3343D62B837F100E758"
# The management network: the containers' Docker network, on bridge cloudbr0.
# This machine is CS_NET_IP (.1) on it, the management server .2. Agents reach
# it directly, so it sees their own addresses: it checks each against the
# agent's certificate. Docker hands out .16-.31 to the other containers.
CS_NET_IP="${CS_NET_IP:-10.252.0.1}"
CS_NET_PREFIX="${CS_NET_IP%.*}"
CS_MGMT_IP="${CS_NET_PREFIX}.2"
# The KVM host CloudStack manages: a guest hypervisor on cloudbr0, which keeps
# the agent's host changes off this machine.
CS_GUEST="${CS_GUEST:-cs-kvm}"
CS_GUEST_UUID="cafe0000-0000-4000-8000-000000000031"
CS_GUEST_IP="${CS_NET_PREFIX}.10"
CS_GUEST_MEM_MIB="${CS_GUEST_MEM_MIB:-3072}"
CS_GUEST_DISK="${CS_GUEST_DISK:-20G}"
CS_GUEST_KEY="/root/.ssh/${CS_GUEST}"
CS_GUEST_KNOWN="/root/.ssh/${CS_GUEST}.known_hosts"
UBUNTU_IMAGES="${UBUNTU_IMAGES:-https://cloud-images.ubuntu.com/resolute/current}"
UBUNTU_IMAGE="resolute-server-cloudimg-amd64.img"
# The CloudStack VM: CirrOS, which the KVM host downloads itself (direct
# download), so no secondary storage or system VMs are needed.
CS_VM="${CS_VM:-cs-lab}"
CIRROS_IMAGE="cirros-0.6.3-x86_64-disk.img"
CIRROS_URL="https://github.com/cirros-dev/cirros/releases/download/0.6.3/${CIRROS_IMAGE}"
CIRROS_SHA256="7d6355852aeb6dbcd191bcda7cd74f1536cfe5cbf8a10495a7283a8396e4b75b"
CS_TEMPLATE_PORT="${CS_TEMPLATE_PORT:-8090}"
# The same VM on the host's other primary storages: NFS, exported by the KVM
# host to itself, and the host's local disk.
CS_NFS_VM="${CS_NFS_VM:-cs-nfs}"
CS_LOCAL_VM="${CS_LOCAL_VM:-cs-local}"
CS_NFS_EXPORT="/export/cloudstack-primary"
# nc-backup's client certificate from CloudStack's CA, for qemu+tls and NBD TLS.
CS_TLS_DAYS="${CS_TLS_DAYS:-365}"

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
dockerfile_arg() { sed -n "s/^ARG $1=//p" "${SCRIPT_DIR}/../Dockerfile"; }

step_packages() {
  apt_install "${PKGS[@]}"
  # virtnbdbackup is the one the image ships, by the Dockerfile's pins: a
  # release .deb, or one built from a commit of a fork when repo and ref are
  # set. Read here: a copy of this script on its own runs its other steps.
  # apt installs the .deb so its compiled deps (python3-libnbd/-libvirt) resolve
  # from the archive.
  local version repo ref cur deb url tmp
  version="${VIRTNBDBACKUP_VERSION:-$(dockerfile_arg VIRTNBDBACKUP_VERSION)}"
  repo="${VIRTNBDBACKUP_REPO-$(dockerfile_arg VIRTNBDBACKUP_REPO)}"
  ref="${VIRTNBDBACKUP_REF-$(dockerfile_arg VIRTNBDBACKUP_REF)}"
  cur="$(dpkg-query -W -f '${Version}' virtnbdbackup 2>/dev/null || true)"
  tmp="$(mktemp -d)"
  deb="${tmp}/virtnbdbackup.deb"
  if [ -n "${repo}${ref}" ]; then
    # The fork's build names its commit in the package version.
    case "$cur" in *"+g${ref:0:12}") rmdir "$tmp"; return 0 ;; esac
    log "Building virtnbdbackup from ${repo} at ${ref}…"
    "${SCRIPT_DIR}/../deploy/virtnbdbackup-deb.sh" "$repo" "$ref" "$deb" \
      || die "could not build virtnbdbackup"
  else
    [ "$cur" != "${version}-1" ] || { rmdir "$tmp"; return 0; }
    url="https://github.com/abbbi/virtnbdbackup/releases/download/v${version}/virtnbdbackup_${version}-1_all.deb"
    log "Installing virtnbdbackup ${version} from ${url}…"
    curl -fsSL -o "$deb" "$url" || die "could not download ${url}"
  fi
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends --allow-downgrades "$deb" \
    || die "failed to install virtnbdbackup"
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
  # The gateway refuses empty and example passwords: give the lab users a random one.
  local password
  password="$(head -c 18 /dev/urandom | base64 | tr '+/' '-_')"
  sed -i "s/password: \"\"/password: \"${password}\"/" "$GATEWAY_CONFIG_OUT"
  log "Web UI login (admin and operator): ${password} (shown once)"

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

# ---- CloudStack (management server, KVM host, zone) ----------------------------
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

# The id of the object a response carries: a create's, an async job's result,
# or a list's first item ("" for an empty list).
CS_ID='next(((x[0] if isinstance(x, list) else x)["id"] for x in (lambda r: r.get("jobresult", r))(next(iter(d.values()))).values() if isinstance(x, (list, dict)) and x), "")'

cs_wait() {
  local waited=0 url
  url="$(cs_url)"
  log "Waiting for the management server (up to ${CLOUDSTACK_TIMEOUT}s)…"
  # Up when it refuses an unsigned call.
  until [ "$(curl -s -o /dev/null -m 5 -w '%{http_code}' "${url}?command=listCapabilities")" = 401 ]; do
    [ "$waited" -lt "$CLOUDSTACK_TIMEOUT" ] \
      || die "the management server did not come up: ${DOCKER} logs ${CLOUDSTACK_NAME}"
    sleep 10; waited=$(( waited + 10 ))
  done
}

# The admin's password, in the management server's container (root only).
CS_ADMIN_PASSWORD_FILE=/etc/cloudstack/management/lab-admin-password

cs_admin_password() { "$DOCKER" exec "$CLOUDSTACK_NAME" cat "$CS_ADMIN_PASSWORD_FILE"; }

# A session as admin. The password reaches curl through a file, not a command line.
cs_session() {  # <file holding the password>
  local reply
  CS_JAR="${CS_JAR:-$(mktemp)}"
  trap 'rm -f "$CS_JAR"' EXIT
  reply="$(curl -fsS -c "$CS_JAR" -d 'command=login&username=admin&response=json' \
    --data-urlencode "password@$1" "$(cs_url)")" || return 1
  CS_SESSION="$(json 'd["loginresponse"]["sessionkey"]' <<<"$reply")"
  CS_ADMIN_ID="$(json 'd["loginresponse"]["userid"]' <<<"$reply")"
}

# A fresh install's admin has the password every CloudStack install starts
# with: replace it by a random one before anything else is done as admin.
cs_login() {
  local initial=password
  if ! "$DOCKER" exec "$CLOUDSTACK_NAME" test -s "$CS_ADMIN_PASSWORD_FILE"; then
    cs_session <(printf %s "$initial") || die "no admin password in ${CLOUDSTACK_NAME}, and the install's own is refused."
    openssl rand -hex 16 | tr -d '\n' | "$DOCKER" exec -i "$CLOUDSTACK_NAME" \
      sh -c 'umask 077; cat >"$1"' sh "$CS_ADMIN_PASSWORD_FILE"
    # A subshell: a refusal must not leave a password behind that was never set.
    ( cs_session_call command=updateUser "id=${CS_ADMIN_ID}" "password@"<(cs_admin_password) \
        "currentpassword@"<(printf %s "$initial") >/dev/null ) || {
      "$DOCKER" exec "$CLOUDSTACK_NAME" rm -f "$CS_ADMIN_PASSWORD_FILE"
      die "could not replace the admin's password."
    }
    # stderr: cloudstack_env's output is parsed
    log "Replaced the CloudStack admin's password by a random one." >&2
  fi
  cs_session <(cs_admin_password) || die "CloudStack refused the admin login."
}

# Each argument is name=value, or name@file to read the value from a file.
cs_session_call() {  # <name=value>…
  local arg args=() reply
  for arg in "$@"; do args+=(--data-urlencode "$arg"); done
  reply="$(curl -sS -b "$CS_JAR" --get "$(cs_url)" --data-urlencode "sessionkey=${CS_SESSION}" \
    --data response=json "${args[@]}")"
  [ "$(json '"errortext" not in next(iter(d.values()))' <<<"$reply")" = True ] || die "CloudStack: ${reply}"
  echo "$reply"
}

# cs_session_call, waiting out an async job.
cs_call() {  # <name=value>…
  local reply job status
  reply="$(cs_session_call "$@")"
  job="$(json 'next(iter(d.values())).get("jobid", "")' <<<"$reply")"
  while [ -n "$job" ]; do
    reply="$(cs_session_call command=queryAsyncJobResult "jobid=${job}")"
    status="$(json 'd["queryasyncjobresultresponse"]["jobstatus"]' <<<"$reply")"
    case "$status" in
      0) sleep 2 ;;
      1) break ;;
      *) die "CloudStack job ${job}: ${reply}" ;;
    esac
  done
  echo "$reply"
}

cs_id() { local reply; reply="$(cs_call "$@")"; json "$CS_ID" <<<"$reply"; }

step_cloudstack() {
  local subnet
  if ! "$DOCKER" network inspect "$CLOUDSTACK_NAME" >/dev/null 2>&1; then
    "$DOCKER" network create -o com.docker.network.bridge.name=cloudbr0 \
      --subnet "${CS_NET_PREFIX}.0/24" --ip-range "${CS_NET_PREFIX}.16/28" \
      --gateway "$CS_NET_IP" "$CLOUDSTACK_NAME" >/dev/null
  fi
  subnet="$("$DOCKER" network inspect "$CLOUDSTACK_NAME" -f '{{range .IPAM.Config}}{{.Subnet}}{{end}}')"
  [ "$subnet" = "${CS_NET_PREFIX}.0/24" ] \
    || die "Docker network ${CLOUDSTACK_NAME} is ${subnet}, not ${CS_NET_PREFIX}.0/24 (make cloudstack-down)."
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
      --hostname cloudstack --network "$CLOUDSTACK_NAME" --ip "$CS_MGMT_IP" --restart unless-stopped \
      -p "${CLOUDSTACK_BIND}:${CLOUDSTACK_PORT}:8080" \
      -e DB_HOST -e DB_ROOT_PASSWORD -e DB_PASSWORD -e MANAGEMENT_KEY -e DATABASE_KEY \
      --entrypoint /bin/bash "$CLOUDSTACK_IMAGE" -c "$CS_START" >/dev/null
  fi
  cs_wait
  cs_login
  if [ "$(cs_session_call command=getUserKeys "id=${CS_ADMIN_ID}" | json '"apikey" in d["getuserkeysresponse"]["userkeys"]')" = False ]; then
    cs_session_call command=registerUserKeys "id=${CS_ADMIN_ID}" >/dev/null
  fi
  # Agents connect to the address in `host`, which the server reads at start.
  if [ "$(cs_session_call command=listConfigurations name=host \
      | json 'next(c["value"] for c in d["listconfigurationsresponse"]["configuration"] if c["name"] == "host")')" != "$CS_MGMT_IP" ]; then
    cs_session_call command=updateConfiguration name=host "value=${CS_MGMT_IP}" >/dev/null
    log "Restarting the management server for host=${CS_MGMT_IP}…"
    "$DOCKER" restart "$CLOUDSTACK_NAME" >/dev/null
    cs_wait
  fi
  log "CloudStack ready: API $(cs_url), UI $(cs_url | sed 's|/api$||')/ (admin; password: ${DOCKER} exec ${CLOUDSTACK_NAME} cat ${CS_ADMIN_PASSWORD_FILE}). Keys: make cloudstack-env"
}

# The KVM agent on this machine: run in the guest hypervisor. CloudStack's
# addHost then sets it up over SSH: libvirt's AppArmor profiles off, guests as
# root, a libvirt TLS listener. Its ufw dependency removes netfilter-persistent.
step_cloudstack_agent() {
  local keyring=/usr/share/keyrings/cloudstack.gpg tmp fpr suite
  ! dpkg -s netfilter-persistent >/dev/null 2>&1 \
    || die "installing the agent would remove netfilter-persistent here: it belongs in the guest hypervisor (make cloudstack-guest)."
  if [ ! -s "$keyring" ]; then
    tmp="$(mktemp -d)"
    curl -fsSL -o "${tmp}/release.asc" "${CLOUDSTACK_REPO}/release.asc"
    fpr="$(gpg --show-keys --with-colons "${tmp}/release.asc" | awk -F: '$1 == "fpr" {print $10; exit}')"
    if [ "$fpr" != "$CLOUDSTACK_KEY_FPR" ]; then
      rm -rf "$tmp"
      die "CloudStack's signing key is ${fpr:-unreadable}, expected ${CLOUDSTACK_KEY_FPR}."
    fi
    gpg --dearmor <"${tmp}/release.asc" >"$keyring"
    rm -rf "$tmp"
  fi
  suite="$(. /etc/os-release && echo "$VERSION_CODENAME")"
  echo "deb [signed-by=${keyring}] ${CLOUDSTACK_REPO}/ubuntu ${suite} ${CLOUDSTACK_VERSION}" \
    >/etc/apt/sources.list.d/cloudstack.list
  apt_install cloudstack-agent qemu-block-extra qemu-utils openssh-server
  if have_systemd; then systemctl enable --now ssh >/dev/null 2>&1 || true; fi
  log "CloudStack agent $(dpkg-query -W -f '${Version}' cloudstack-agent) installed."
}

cs_ssh() {
  ssh -i "$CS_GUEST_KEY" -o IdentitiesOnly=yes -o BatchMode=yes -o ConnectTimeout=5 \
    -o UserKnownHostsFile="$CS_GUEST_KNOWN" -o StrictHostKeyChecking=yes "root@${CS_GUEST_IP}" "$@"
}

# The Ubuntu cloud image on RBD, checked against its signed checksums.
cs_guest_disk() {  # <work dir>
  local dir="$1"
  "$RBD" info "${CEPH_POOL}/${CS_GUEST}-vda" >/dev/null 2>&1 && return 0
  log "Downloading ${UBUNTU_IMAGE}…"
  curl -fsSL -o "${dir}/SHA256SUMS" "${UBUNTU_IMAGES}/SHA256SUMS"
  curl -fsSL -o "${dir}/SHA256SUMS.gpg" "${UBUNTU_IMAGES}/SHA256SUMS.gpg"
  gpgv --keyring /usr/share/keyrings/ubuntu-cloudimage-keyring.gpg "${dir}/SHA256SUMS.gpg" "${dir}/SHA256SUMS" 2>/dev/null \
    || die "the signature on ${UBUNTU_IMAGES}/SHA256SUMS does not verify."
  curl -fL --retry 3 -o "${dir}/${UBUNTU_IMAGE}" "${UBUNTU_IMAGES}/${UBUNTU_IMAGE}"
  (cd "$dir" && grep -E " \*?${UBUNTU_IMAGE}\$" SHA256SUMS | sha256sum -c --quiet -) \
    || die "${UBUNTU_IMAGE} does not match its checksum."
  qemu-img convert -f qcow2 -O raw "${dir}/${UBUNTU_IMAGE}" "${dir}/vda.raw"
  cat "${dir}/vda.raw" | rbd_import "${CS_GUEST}-vda"
  "$RBD" resize --no-progress --size "$CS_GUEST_DISK" "${CEPH_POOL}/${CS_GUEST}-vda"
}

# cloud-init's NoCloud seed: root's key, a host key made here (so it is pinned
# from the first connection), the NAT NIC for packages and its own cloudbr0
# on this machine's.
cs_guest_seed() {  # <work dir> <seed path>
  local dir="$1" seed="$2"
  [ -f "$CS_GUEST_KEY" ] || ssh-keygen -q -t ed25519 -N "" -C "lab@$(hostname -s)" -f "$CS_GUEST_KEY"
  ssh-keygen -q -t ed25519 -N "" -C "$CS_GUEST" -f "${dir}/host"
  echo "${CS_GUEST_IP} $(cut -d' ' -f1,2 "${dir}/host.pub")" >"$CS_GUEST_KNOWN"
  printf 'instance-id: %s\nlocal-hostname: %s\n' "$CS_GUEST" "$CS_GUEST" >"${dir}/meta-data"
  cat >"${dir}/user-data" <<EOF
#cloud-config
disable_root: false
ssh_pwauth: false
ssh_authorized_keys: ["$(cat "${CS_GUEST_KEY}.pub")"]
ssh_deletekeys: true
ssh_genkeytypes: []
ssh_keys:
  ed25519_private: |
$(sed 's/^/    /' "${dir}/host")
  ed25519_public: $(cat "${dir}/host.pub")
EOF
  cat >"${dir}/network-config" <<EOF
version: 2
ethernets:
  nat:
    match: {macaddress: "52:54:00:c5:00:01"}
    dhcp4: true
  cs:
    match: {macaddress: "52:54:00:c5:00:02"}
bridges:
  cloudbr0:
    interfaces: [cs]
    addresses: ["${CS_GUEST_IP}/24"]
    parameters: {stp: false}
EOF
  truncate -s 4M "$seed"
  chmod 600 "$seed"
  mkfs.vfat -n CIDATA "$seed" >/dev/null
  mkdir "${dir}/mnt"
  mount -o loop "$seed" "${dir}/mnt"
  cp "${dir}/meta-data" "${dir}/user-data" "${dir}/network-config" "${dir}/mnt/"
  umount "${dir}/mnt"
}

# The guest hypervisor: Ubuntu on RBD, nested KVM, with the agent.
step_cloudstack_guest() {
  local mon dir seed="${IMAGES_DIR}/${CS_GUEST}-seed.img" xml
  [ -e /dev/kvm ] || die "no /dev/kvm: the guest hypervisor needs (nested) KVM."
  [ -d /sys/class/net/cloudbr0/bridge ] || die "no bridge cloudbr0 (make cloudstack)."
  mon="$(ceph_mon)"
  [ -n "$mon" ] || die "no Ceph cluster on this host (make ceph-cluster)."
  if ! virsh -c "$URI" dominfo "$CS_GUEST" >/dev/null 2>&1; then
    apt_install dosfstools gpgv ubuntu-keyring
    dir="$(mktemp -d -p "$IMAGES_DIR")"
    cs_guest_disk "$dir"
    cs_guest_seed "$dir" "$seed"
    xml="${dir}/domain.xml"
    cat >"$xml" <<XML
<domain type='kvm'>
  <name>${CS_GUEST}</name>
  <uuid>${CS_GUEST_UUID}</uuid>
  <memory unit='MiB'>${CS_GUEST_MEM_MIB}</memory>
  <vcpu>2</vcpu>
  <os><type arch='x86_64' machine='q35'>hvm</type><boot dev='hd'/></os>
  <features><acpi/></features>
  <cpu mode='host-passthrough' check='none'/>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
$(rbd_disk_xml vda "${CS_GUEST}-vda" "$mon")
$(disk_xml vdb raw "$seed")
    <interface type='network'><source network='default'/><mac address='52:54:00:c5:00:01'/><model type='virtio'/></interface>
    <interface type='bridge'><source bridge='cloudbr0'/><mac address='52:54:00:c5:00:02'/><model type='virtio'/></interface>
    <serial type='pty'><target port='0'/></serial>
    <console type='pty'><target type='serial' port='0'/></console>
  </devices>
</domain>
XML
    virsh -c "$URI" define "$xml" >/dev/null
    rm -rf "$dir"
  fi
  [ "$(virsh -c "$URI" domstate "$CS_GUEST")" = running ] || virsh -c "$URI" start "$CS_GUEST" >/dev/null
  log "Waiting for ${CS_GUEST} at ${CS_GUEST_IP}…"
  for _ in $(seq 1 60); do cs_ssh true 2>/dev/null && break; sleep 5; done
  cs_ssh true || die "no SSH to ${CS_GUEST} (virsh console ${CS_GUEST})."
  # The seed holds the guest's private host key; cloud-init has read it.
  if [ -f "$seed" ]; then
    virsh -c "$URI" detach-disk "$CS_GUEST" vdb --config >/dev/null
    rm -f "$seed"
  fi
  cs_ssh 'cat >/root/lab.sh' <"${SCRIPT_DIR}/lab.sh"
  cs_ssh "CLOUDSTACK_VERSION=${CLOUDSTACK_VERSION} bash /root/lab.sh cloudstack_agent"
}

cs_wait_state() {  # <list command> <id> <state> [tries, 5 s apart]
  local state=""
  for _ in $(seq 1 "${4:-60}"); do
    state="$(cs_call "command=$1" "id=$2" | json 'next(v[0]["state"] for v in next(iter(d.values())).values() if isinstance(v, list))')"
    [ "$state" = "$3" ] && return 0
    sleep 5
  done
  die "$1 ${2}: ${state}, not $3."
}

# A zone with one pod, cluster and KVM host, and the Ceph pool CS_POOL as
# primary storage. Disabled until cloudstack_vm: there is no secondary storage
# and there are no system VMs.
step_cloudstack_zone() {
  local ip mon pub zone pn type pod cluster host pool urlfile rc=0
  ip="$CS_GUEST_IP"
  mon="$(ceph_mon)"
  [ -n "$mon" ] || die "no Ceph cluster on this host (make ceph-cluster)."
  # addHost logs in as root with the management server's key (an empty password
  # says so): from its address only.
  pub="$("$DOCKER" exec "$CLOUDSTACK_NAME" sh -c 'cat ~cloud/.ssh/id_rsa.pub')"
  [ -n "$pub" ] || die "no management server (make cloudstack)."
  # shellcheck disable=SC2016
  printf 'from="%s" %s\n' "$CS_MGMT_IP" "$pub" | cs_ssh 'line="$(cat)"; f=/root/.ssh/authorized_keys
    install -d -m 700 /root/.ssh; touch "$f"; chmod 600 "$f"
    grep -qxF "$line" "$f" || echo "$line" >>"$f"'

  cs_login
  zone="$(cs_id command=listZones name=lab)"
  [ -n "$zone" ] || zone="$(cs_id command=createZone name=lab networktype=Advanced \
    dns1=1.1.1.1 "internaldns1=${CS_NET_IP}" guestcidraddress=10.1.1.0/24)"
  pn="$(cs_id command=listPhysicalNetworks "zoneid=${zone}")"
  [ -n "$pn" ] || pn="$(cs_id command=createPhysicalNetwork "zoneid=${zone}" name=physnet \
    isolationmethods=VLAN vlan=100-199)"
  for type in Management Guest Public; do
    [ "$(cs_call command=listTrafficTypes "physicalnetworkid=${pn}" \
      | json "any(t['traffictype'] == '${type}' for t in d['listtraffictypesresponse'].get('traffictype', []))")" = True ] \
      || cs_call command=addTrafficType "physicalnetworkid=${pn}" "traffictype=${type}" kvmnetworklabel=cloudbr0 >/dev/null
  done
  cs_call command=updatePhysicalNetwork "id=${pn}" state=Enabled >/dev/null
  pod="$(cs_id command=listPods "zoneid=${zone}" name=pod1)"
  [ -n "$pod" ] || pod="$(cs_id command=createPod "zoneid=${zone}" name=pod1 "gateway=${CS_NET_IP}" \
    netmask=255.255.255.0 "startip=${CS_NET_PREFIX}.100" "endip=${CS_NET_PREFIX}.150")"
  cluster="$(cs_id command=listClusters "zoneid=${zone}" name=cluster1)"
  [ -n "$cluster" ] || cluster="$(cs_id command=addCluster "zoneid=${zone}" "podid=${pod}" \
    clustername=cluster1 hypervisor=KVM clustertype=CloudManaged)"
  host="$(cs_id command=listHosts "zoneid=${zone}" type=Routing)"
  if [ -z "$host" ]; then
    log "Adding the KVM host ${ip}…"
    host="$(cs_id command=addHost "zoneid=${zone}" "podid=${pod}" "clusterid=${cluster}" \
      hypervisor=KVM "url=http://${ip}" username=root password=)"
  fi
  cs_wait_state listHosts "$host" Up
  pool="$(cs_id command=listStoragePools "zoneid=${zone}" name=ceph)"
  if [ -z "$pool" ]; then
    # The key goes through a 0600 file, never a command line.
    urlfile="$(mktemp)"
    printf 'rbd://%s:%s@%s/%s' "$CS_USER" "$("$CEPH" auth get-key "client.${CS_USER}")" "$mon" "$CS_POOL" >"$urlfile"
    pool="$(cs_id command=createStoragePool "zoneid=${zone}" "podid=${pod}" "clusterid=${cluster}" \
      scope=cluster name=ceph tags=ceph "url@${urlfile}")" || rc=$?
    rm -f "$urlfile"
    [ "$rc" = 0 ] || exit "$rc"
  fi
  cs_wait_state listStoragePools "$pool" Up
  log "CloudStack zone lab: KVM host ${ip} Up, primary storage ${CS_POOL} Up."
}

CS_HTTP='import functools, http.server, socketserver, sys
handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=sys.argv[3])
socketserver.TCPServer.allow_reuse_address = True
socketserver.TCPServer((sys.argv[1], int(sys.argv[2])), handler).serve_forever()'

# The image, checked here, served from the KVM host's cloudbr0 address while
# CloudStack registers it and the host downloads it: as is, and gzipped. For an
# RBD pool the agent extracts every download, and takes only an archive. Prints
# the archive's SHA-256, which the host checks the download against.
cs_serve_template() {  # <host ip>
  local dir
  dir="$(mktemp -d)"
  curl -fsSL --retry 3 -o "${dir}/cirros.qcow2" "$CIRROS_URL"
  echo "${CIRROS_SHA256}  ${dir}/cirros.qcow2" | sha256sum -c --quiet - >&2 \
    || { rm -rf "$dir"; die "${CIRROS_IMAGE} does not match its checksum."; }
  gzip -kn "${dir}/cirros.qcow2"
  tar -C "$dir" -c cirros.qcow2 cirros.qcow2.gz \
    | cs_ssh "install -d -m 755 /var/lib/nc-backup-lab && tar -C /var/lib/nc-backup-lab -x"
  sha256sum "${dir}/cirros.qcow2.gz" | cut -d' ' -f1
  rm -rf "$dir"
  # TCPServer, not http.server's, which looks its own name up in DNS first.
  cs_ssh "systemctl stop nc-backup-lab-templates 2>/dev/null; systemctl reset-failed nc-backup-lab-templates 2>/dev/null
    systemd-run -q --collect --unit=nc-backup-lab-templates \
    python3 -c '$CS_HTTP' $1 ${CS_TEMPLATE_PORT} /var/lib/nc-backup-lab
    for _ in \$(seq 1 20); do curl -fsI -o /dev/null http://$1:${CS_TEMPLATE_PORT}/cirros.qcow2.gz && exit 0; sleep 0.5; done
    exit 1" || die "the template server on ${1} did not answer."
}

# A running CloudStack VM on the Ceph primary storage, on an L2 network (no
# virtual router), and nc-backup's key and known_hosts for its KVM host.
step_cloudstack_vm() {
  local ip zone vm tmpl sum os offering l2 net line
  ip="$CS_GUEST_IP"
  cs_login
  zone="$(cs_id command=listZones name=lab)"
  [ -n "$zone" ] || die "no zone lab (make cloudstack-zone)."
  vm="$(cs_id command=listVirtualMachines listall=true "name=${CS_VM}")"
  if [ -z "$vm" ]; then
    cs_call command=updateZone "id=${zone}" allocationstate=Enabled >/dev/null
    tmpl="$(cs_id command=listTemplates templatefilter=all name=cirros)"
    if [ -z "$tmpl" ]; then
      sum="$(cs_serve_template "$ip")"
      os="$(cs_call command=listOsTypes | json 'next(o["id"] for o in d["listostypesresponse"]["ostype"] if o["description"] == "Other Linux (64-bit)")')"
      tmpl="$(cs_id command=registerTemplate name=cirros displaytext=CirrOS format=QCOW2 hypervisor=KVM \
        "ostypeid=${os}" "zoneids=${zone}" "url=http://${ip}:${CS_TEMPLATE_PORT}/cirros.qcow2.gz" \
        directdownload=true "checksum={SHA-256}${sum}" ispublic=true)"
    fi
    offering="$(cs_id command=listServiceOfferings name=lab-tiny)"
    [ -n "$offering" ] || offering="$(cs_id command=createServiceOffering name=lab-tiny \
      displaytext=lab-tiny cpunumber=1 cpuspeed=500 memory=256 tags=ceph)"
    l2="$(cs_call command=listNetworkOfferings guestiptype=L2 state=Enabled \
      | json 'next(o["id"] for o in d["listnetworkofferingsresponse"]["networkoffering"] if o["name"] == "DefaultL2NetworkOffering")')"
    net="$(cs_id command=listNetworks "zoneid=${zone}" name=lab-l2)"
    [ -n "$net" ] || net="$(cs_id command=createNetwork "zoneid=${zone}" "networkofferingid=${l2}" \
      name=lab-l2 displaytext=lab-l2)"
    log "Deploying ${CS_VM}…"
    # A root disk of 1 GiB: CloudStack imports no smaller volume.
    vm="$(cs_id command=deployVirtualMachine "zoneid=${zone}" "templateid=${tmpl}" rootdisksize=1 \
      "serviceofferingid=${offering}" "networkids=${net}" "name=${CS_VM}" "displayname=CloudStack lab VM")"
    cs_ssh "systemctl stop nc-backup-lab-templates 2>/dev/null || true"
  fi
  cs_wait_state listVirtualMachines "$vm" Running

  # nc-backup reaches the KVM host as root with its own key; rbd runs there.
  cs_ssh 'command -v rbd >/dev/null || { apt-get update -q >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get install -yq ceph-common >/dev/null; }'
  # shellcheck disable=SC2016
  cs_ssh 'line="$(cat)"; f=/root/.ssh/authorized_keys
    grep -qxF "$line" "$f" || echo "$line" >>"$f"' <"$(client_key).pub"
  line="$(cat "$CS_GUEST_KNOWN")"
  # libvirt's ssh transport reads root's known_hosts, not nc-backup's.
  local file keys="$line"
  for file in "${SSH_DIR}/known_hosts" "$ROOT_KNOWN_HOSTS"; do
    touch "$file" && chmod 600 "$file"
    while IFS= read -r line; do
      grep -qxF "$line" "$file" || echo "$line" >>"$file"
    done <<<"$keys"
  done
  log "CloudStack VM ${CS_VM} (${vm}) Running on ${ip}; nc-backup trusted there."
}

# The same VM on NFS and on local primary storage, from the plain qcow2: only an
# RBD pool needs the archive.
step_cloudstack_qcow() {
  local ip zone pod cluster host pool tmpl offering net vm name opt
  ip="$CS_GUEST_IP"
  cs_login
  zone="$(cs_id command=listZones name=lab)"
  net="$(cs_id command=listNetworks "zoneid=${zone}" name=lab-l2)"
  [ -n "$net" ] || die "no network lab-l2 (make cloudstack-vm)."
  pod="$(cs_id command=listPods "zoneid=${zone}" name=pod1)"
  cluster="$(cs_id command=listClusters "zoneid=${zone}" name=cluster1)"
  host="$(cs_id command=listHosts "zoneid=${zone}" type=Routing)"

  cs_ssh "command -v exportfs >/dev/null || { apt-get update -q >/dev/null \
      && DEBIAN_FRONTEND=noninteractive apt-get install -yq nfs-kernel-server >/dev/null; }
    install -d -m 755 ${CS_NFS_EXPORT}
    line='${CS_NFS_EXPORT} ${ip}(rw,sync,no_subtree_check,no_root_squash)'
    grep -qxF \"\$line\" /etc/exports || echo \"\$line\" >>/etc/exports
    exportfs -ra"
  pool="$(cs_id command=listStoragePools "zoneid=${zone}" name=nfs)"
  [ -n "$pool" ] || pool="$(cs_id command=createStoragePool "zoneid=${zone}" "podid=${pod}" \
    "clusterid=${cluster}" scope=cluster name=nfs tags=nfs "url=nfs://${ip}${CS_NFS_EXPORT}")"
  cs_wait_state listStoragePools "$pool" Up

  # The host reports its local storage when it connects to a zone that has it.
  if [ "$(cs_call command=listZones "id=${zone}" | json 'd["listzonesresponse"]["zone"][0]["localstorageenabled"]')" != True ]; then
    cs_call command=updateZone "id=${zone}" localstorageenabled=true >/dev/null
  fi
  pool="$(cs_id command=listStoragePools "zoneid=${zone}" scope=HOST)"
  if [ -z "$pool" ]; then
    cs_call command=reconnectHost "id=${host}" >/dev/null
    cs_wait_state listHosts "$host" Up
    pool="$(cs_id command=listStoragePools "zoneid=${zone}" scope=HOST)"
    [ -n "$pool" ] || die "the KVM host reported no local storage."
  fi
  cs_wait_state listStoragePools "$pool" Up

  tmpl="$(cs_id command=listTemplates templatefilter=all name=cirros-qcow2)"
  if [ -z "$tmpl" ]; then
    cs_serve_template "$ip" >/dev/null
    tmpl="$(cs_id command=registerTemplate name=cirros-qcow2 displaytext=CirrOS format=QCOW2 hypervisor=KVM \
      "ostypeid=$(cs_call command=listOsTypes | json 'next(o["id"] for o in d["listostypesresponse"]["ostype"] if o["description"] == "Other Linux (64-bit)")')" \
      "zoneids=${zone}" "url=http://${ip}:${CS_TEMPLATE_PORT}/cirros.qcow2" \
      directdownload=true "checksum={SHA-256}${CIRROS_SHA256}" ispublic=true)"
  fi
  for name in nfs local; do
    if [ "$name" = local ]; then vm="$CS_LOCAL_VM" opt=storagetype=local; else vm="$CS_NFS_VM" opt=tags=nfs; fi
    offering="$(cs_id command=listServiceOfferings "name=lab-${name}")"
    [ -n "$offering" ] || offering="$(cs_id command=createServiceOffering "name=lab-${name}" \
      "displaytext=lab-${name}" cpunumber=1 cpuspeed=500 memory=256 "$opt")"
    if [ -z "$(cs_id command=listVirtualMachines listall=true "name=${vm}")" ]; then
      log "Deploying ${vm}…"
      cs_id command=deployVirtualMachine "zoneid=${zone}" "templateid=${tmpl}" rootdisksize=1 \
        "serviceofferingid=${offering}" "networkids=${net}" "name=${vm}" \
        "displayname=CloudStack ${name} VM" >/dev/null
    fi
    cs_wait_state listVirtualMachines "$(cs_id command=listVirtualMachines listall=true "name=${vm}")" Running
  done
  cs_ssh "systemctl stop nc-backup-lab-templates 2>/dev/null || true"
  log "CloudStack VMs ${CS_NFS_VM} (NFS) and ${CS_LOCAL_VM} (local storage) Running on ${ip}."
}

# qemu+tls and NBD over TLS to the KVM host, by CloudStack's CA. The host's
# qemu serves NBD with the certificate CloudStack issued the host: libvirt's
# default /etc/pki/qemu, linked to the agent's copy for VNC. nc-backup's client
# certificate is issued for a CSR, so its key never leaves this machine. The
# agent's setup masks libvirt's sockets and
# sets libvirtd_opts='-l', which Ubuntu's libvirtd unit does not read: without
# LIBVIRTD_ARGS=--listen nothing listens on the TLS port.
step_cloudstack_tls() {
  local tmp reply host
  # shellcheck disable=SC2016
  reply="$(cs_ssh 'test -r /etc/pki/libvirt-vnc/server-cert.pem || exit 1
    [ -e /etc/pki/qemu ] || ln -s libvirt-vnc /etc/pki/qemu
    if ! grep -qx "LIBVIRTD_ARGS=\"--listen\"" /etc/default/libvirtd; then
      echo "LIBVIRTD_ARGS=\"--listen\"" >>/etc/default/libvirtd
      systemctl restart libvirtd
      echo restarted
    fi')" || die "the KVM host has no CloudStack certificate (make cloudstack-zone), or libvirtd failed."
  if [ -n "$reply" ]; then
    # The agent restarts with libvirtd. Until it is back, CloudStack calls a VM
    # it stops by force Stopped while the host still runs it.
    cs_login
    host="$(cs_id command=listHosts type=Routing)"
    log "Waiting for the agent to reconnect…"
    for _ in $(seq 1 30); do
      [ "$(cs_call command=listHosts "id=${host}" | json 'd["listhostsresponse"]["host"][0]["state"]')" = Up ] || break
      sleep 2
    done
    # A loaded runner takes minutes to start the agent's JVM.
    cs_wait_state listHosts "$host" Up 180
  fi
  install -d -m 700 "$QEMU_TLS_DIR"
  if ! openssl x509 -checkend 86400 -noout -in "${QEMU_TLS_DIR}/clientcert.pem" >/dev/null 2>&1; then
    log "Issuing nc-backup's client certificate from CloudStack's CA…"
    tmp="$(mktemp -d)"
    openssl req -new -newkey rsa:3072 -nodes -subj /CN=nc-backup \
      -keyout "${tmp}/clientkey.pem" -out "${tmp}/csr.pem" 2>/dev/null
    cs_login
    reply="$(cs_call command=issueCertificate "csr@${tmp}/csr.pem" "duration=${CS_TLS_DAYS}")"
    json '(lambda r: r.get("jobresult", r))(next(iter(d.values())))["certificates"]["certificate"]' \
      <<<"$reply" >"${tmp}/clientcert.pem"
    json '(lambda r: r.get("jobresult", r))(next(iter(d.values())))["certificates"]["cacertificates"]' \
      <<<"$reply" >"${tmp}/cacert.pem"
    install -m 600 "${tmp}/clientkey.pem" "${tmp}/clientcert.pem" "${tmp}/cacert.pem" "$QEMU_TLS_DIR"
    rm -rf "$tmp"
  fi
  log "nc-backup's certificate from CloudStack's CA in ${QEMU_TLS_DIR}, until $(openssl x509 -enddate -noout -in "${QEMU_TLS_DIR}/clientcert.pem" | cut -d= -f2)."
}

# Runs a command (the lab tests) as nc-backup's container sees the KVM host, in
# a private mount namespace that leaves this machine as it is: the host's name
# resolves (virtnbdbackup copies the VM's files over ssh to the name libvirt
# reports), and libnbd, which reads its certificates only from /etc/pki/libnbd
# when run as root, finds nc-backup's in ${QEMU_TLS_DIR}.
step_cloudstack_exec() {  # <command>…
  local ip names tmp rc=0
  ip="$CS_GUEST_IP"
  names="$(cs_ssh 'hostname -f; hostname -s' | sort -u | tr '\n' ' ')"
  tmp="$(mktemp -d)"
  { cat /etc/hosts; echo "${ip} ${names}"; } >"${tmp}/hosts"
  [ ! -d /etc/pki ] || cp -a /etc/pki/. "${tmp}/pki"
  install -d -m 755 "${tmp}/pki/libnbd"
  ln -s "${QEMU_TLS_DIR}/cacert.pem" "${tmp}/pki/libnbd/ca-cert.pem"
  ln -s "${QEMU_TLS_DIR}/clientcert.pem" "${tmp}/pki/libnbd/client-cert.pem"
  ln -s "${QEMU_TLS_DIR}/clientkey.pem" "${tmp}/pki/libnbd/client-key.pem"
  install -d -m 755 /etc/pki
  # shellcheck disable=SC2016
  unshare -m --propagation private sh -c 'mount --bind "$1/hosts" /etc/hosts \
    && mount --bind "$1/pki" /etc/pki && shift && exec "$@"' sh "$tmp" "$@" || rc=$?
  rm -rf "$tmp"
  return "$rc"
}

# nc-backup's role: the commands it calls, and a last rule that denies the
# rest. Without it an Admin role is given every admin command no rule names.
CS_ROLE=nc-backup
CS_ROLE_RULES="listVirtualMachines listSystemVms listRouters listHosts listStoragePools listZones \
listVolumes queryAsyncJobResult importVolume detachVolume attachVolume deployVirtualMachine deleteVolume \
startVirtualMachine listDomains listAccounts listProjects listNetworks listServiceOfferings listTemplates"

# The id of that role's user, both made on first use; the role's rules are
# made again when they differ from the list.
cs_backup_user() {
  local role rule have user
  role="$(cs_id command=listRoles "name=${CS_ROLE}")"
  [ -n "$role" ] || role="$(cs_id command=createRole "name=${CS_ROLE}" type=Admin)"
  have="$(cs_session_call command=listRolePermissions "roleid=${role}" \
    | json '" ".join(p["rule"] for p in d["listrolepermissionsresponse"].get("rolepermission", []))')"
  if [ "$have" != "$(echo $CS_ROLE_RULES) *" ]; then
    for rule in $(cs_session_call command=listRolePermissions "roleid=${role}" \
        | json '" ".join(p["id"] for p in d["listrolepermissionsresponse"].get("rolepermission", []))'); do
      cs_session_call command=deleteRolePermission "id=${rule}" >/dev/null
    done
    for rule in $CS_ROLE_RULES; do
      cs_session_call command=createRolePermission "roleid=${role}" "rule=${rule}" permission=allow >/dev/null
    done
    cs_session_call command=createRolePermission "roleid=${role}" 'rule=*' permission=deny >/dev/null
  fi
  user="$(cs_session_call command=listAccounts "name=${CS_ROLE}" listall=true \
    | json 'next((a["user"][0]["id"] for a in d["listaccountsresponse"].get("account", [])), "")')"
  # The account is used by its keys only: its password is kept nowhere.
  [ -n "$user" ] || user="$(cs_session_call command=createAccount "username=${CS_ROLE}" \
      "password@"<(openssl rand -hex 16 | tr -d '\n') email=nc-backup@lab.invalid firstname=nc lastname=backup "roleid=${role}" \
    | json 'd["createaccountresponse"]["account"]["user"][0]["id"]')"
  echo "$user"
}

cs_user_keys() {  # <user id> <variable prefix>
  if [ "$(cs_session_call command=getUserKeys "id=$1" | json '"apikey" in d["getuserkeysresponse"]["userkeys"]')" = False ]; then
    cs_session_call command=registerUserKeys "id=$1" >/dev/null
  fi
  cs_session_call command=getUserKeys "id=$1" \
    | json "\"$2API_KEY={apikey}\\n$2SECRET_KEY={secretkey}\".format(**d[\"getuserkeysresponse\"][\"userkeys\"])"
}

# The keys nc-backup's server link takes, of its own role, and the admin's.
step_cloudstack_env() {
  cs_login
  echo "CLOUDSTACK_URL=$(cs_url)"
  local user
  user="$(cs_backup_user)"
  [ -n "$user" ] || die "no user with role ${CS_ROLE}."
  cs_user_keys "$user" CLOUDSTACK_
  cs_user_keys "$CS_ADMIN_ID" CLOUDSTACK_ADMIN_
}

# A signed request: lower-cased sorted query, HMAC-SHA1. The secret reaches
# python through the environment, not a command line.
step_cloudstack_check() {
  local url="" key="" secret="" name value query sig version
  while IFS='=' read -r name value; do
    case "$name" in
      CLOUDSTACK_URL) url="$value" ;;
      CLOUDSTACK_ADMIN_API_KEY) key="$value" ;;
      CLOUDSTACK_ADMIN_SECRET_KEY) secret="$value" ;;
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

# Both containers with their data and network, and the guest hypervisor with its disk.
step_cloudstack_down() {
  "$DOCKER" rm -f -v "$CLOUDSTACK_NAME" "$CS_DB" >/dev/null 2>&1 || true
  "$DOCKER" network rm "$CLOUDSTACK_NAME" >/dev/null 2>&1 || true
  virsh -c "$URI" destroy "$CS_GUEST" >/dev/null 2>&1 || true
  virsh -c "$URI" undefine "$CS_GUEST" >/dev/null 2>&1 || true
  if [ -x "$RBD" ]; then "$RBD" rm --no-progress "${CEPH_POOL}/${CS_GUEST}-vda" >/dev/null 2>&1 || true; fi
  rm -f "${IMAGES_DIR}/${CS_GUEST}-seed.img" "$CS_GUEST_KEY" "${CS_GUEST_KEY}.pub" "$CS_GUEST_KNOWN"
}

step="step_${1:-}"
declare -F "$step" >/dev/null || die "unknown step '${1:-}' (see scripts/Makefile)"
"$step" "${@:2}"
