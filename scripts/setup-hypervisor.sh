#!/usr/bin/env bash
#
# Turn THIS machine (a plain Ubuntu/Debian VM) into a libvirt/qemu hypervisor
# that nc-backup can target, with four guest VMs that exercise different backup
# paths. Idempotent — safe to re-run.
#
#   sudo ./scripts/setup-hypervisor.sh                     # install + define + boot guests
#   sudo ./scripts/setup-hypervisor.sh --key "ssh-ed25519 AAAA... backup"   # + authorize a remote key
#   sudo ./scripts/setup-hypervisor.sh --key-file /path/to/id.pub
#   sudo ./scripts/setup-hypervisor.sh --no-sudoers        # skip the passwordless-sudo drop-in
#   sudo ./scripts/setup-hypervisor.sh recreate            # full teardown, then rebuild from scratch
#   sudo ./scripts/setup-hypervisor.sh teardown            # destroy guests + disks + wipe backup dir + TLS/PKI certs
#
# Guests defined:
#   * guest-off       — shut off, single disk        (offline 'copy' backups)
#   * guest-twodisk   — running, two qcow2 disks      (multi-disk / disk selection)
#   * guest-raw       — running, qcow2 + a raw disk   (--raw: raw disks full-copied)
#   * guest-manual    — running, qcow2 + a 2G disk    (manual backups, no schedule)
#
# What it does:
#   * installs libvirt/qemu/virtnbdbackup (+ openssh-server for the qemu+ssh path)
#   * starts libvirtd (systemd if present, else daemon) and the default NAT network
#   * uses KVM when /dev/kvm is available, otherwise falls back to TCG emulation
#   * boots the running guests from a tiny CirrOS image (full/incremental backups
#     need a *running* domain with qcow2 dirty bitmaps); the disk contents don't
#     matter — the guests exist only to be backed up
#   * is idempotent: existing guests are left as-is unless `recreate` is given,
#     which runs a full teardown (guests, disks, backup storage, TLS/PKI certs,
#     host changes) and then rebuilds everything from scratch
#   * sets up ssh-to-localhost for nc-backup: reuses the SSH key of the current
#     login session if you have one on disk (ssh-to-localhost authenticates
#     through the same sshd/authorized_keys as your session — the same thing
#     under the hood), else generates a dedicated key; authorizes it for root
#     and seeds known_hosts. The generated config targets
#     qemu+ssh://root@localhost/system, exercising the same ssh/host-key path a
#     remote hypervisor would use — and verifies that key auth actually works
#   * optionally authorizes an extra SSH public key for root (a SEPARATE
#     nc-backup server; trust its host keys there via 'hostkeys scan/confirm')
#   * grants the invoking (non-root) user passwordless sudo for virsh/virtnbdbackup/
#     virtnbdrestore so the generated `sudo …` runner config works unattended
#   * adds an AppArmor exception (if AppArmor is active) so the guest qemu may
#     create virtnbdbackup's NBD sockets under /var/tmp (else the backup fails)
#   * loads the nbd kernel module (max_part) so nc-backup can map a backup chain
#     to /dev/nbdN and mount it read-only for file-level restores (Browse files)
#   * copies the example configs (scripts/hypervisor-api-config.yaml naming the
#     cluster + all four guests, and hypervisor-gateway-config.yaml) to the
#     nc-backup api/ and gateway/ config paths
set -euo pipefail

# Directory this script lives in — used to find the config template alongside it
# (resolved before the sudo re-exec, and again after, since the script reruns).
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Python that can import nc_backup: the repo venv when present (sudo strips the
# venv from PATH, which used to silently skip the pki-init/staging steps), else
# whatever `python` resolves to.
NCB_PY="${NCB_PY:-${SCRIPT_DIR}/../.venv/bin/python}"
[ -x "$NCB_PY" ] || NCB_PY="python"

# name  uuid                                    start  extra-disk
# guest-off      shut off, no extra disk
# guest-twodisk  running, extra qcow2 (vdb)
# guest-raw      running, extra raw   (vdb)
OFF_NAME="${OFF_NAME:-guest-off}";         OFF_UUID="${OFF_UUID:-cafe0000-0000-4000-8000-000000000001}"
TWO_NAME="${TWO_NAME:-guest-twodisk}";     TWO_UUID="${TWO_UUID:-cafe0000-0000-4000-8000-000000000002}"
RAW_NAME="${RAW_NAME:-guest-raw}";         RAW_UUID="${RAW_UUID:-cafe0000-0000-4000-8000-000000000003}"
MAN_NAME="${MAN_NAME:-guest-manual}";      MAN_UUID="${MAN_UUID:-cafe0000-0000-4000-8000-000000000004}"

GUEST_MEM_MIB="${GUEST_MEM_MIB:-256}"          # CirrOS wants >=128; 256 is comfortable
EXTRA_DISK_SIZE="${EXTRA_DISK_SIZE:-64M}"      # size of the secondary data disks
MAN_DISK_SIZE="${MAN_DISK_SIZE:-2G}"           # guest-manual's data disk
# Random data written into each vdb. Empty (default) fills the whole disk, so a
# backup actually moves data; set a size (e.g. 64M, <= disk size) to fill less.
DATA_FILL="${DATA_FILL:-}"
CIRROS_VERSION="${CIRROS_VERSION:-0.6.2}"
CIRROS_URL="${CIRROS_URL:-https://download.cirros-cloud.net/${CIRROS_VERSION}/cirros-${CIRROS_VERSION}-x86_64-disk.img}"
API_CONFIG_OUT="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}/api/config.yaml"           # serve-api's config path (fixed)
GATEWAY_CONFIG_OUT="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}/gateway/config.yaml"  # serve-gateway's config path (fixed)
API_CONFIG_SRC="${API_CONFIG_SRC:-${SCRIPT_DIR}/hypervisor-api-config.yaml}"          # copied → API_CONFIG_OUT
GATEWAY_CONFIG_SRC="${GATEWAY_CONFIG_SRC:-${SCRIPT_DIR}/hypervisor-gateway-config.yaml}" # copied → GATEWAY_CONFIG_OUT
# Backup storage (matches the default repository's dir in hypervisor-api-config.yaml). Wiped by teardown.
BACKUP_DIR="${BACKUP_DIR:-/var/lib/nc-backup}"
URI="qemu:///system"              # this script's own virsh calls (local root)
# The service-owned tree is fixed; NC_BACKUP_ROOT moves it whole (the services
# read the same variable, so overriding it here keeps everything in agreement).
NCB_ROOT="${NC_BACKUP_ROOT:-/etc/ncubed/nc-backup}"
SSH_DIR="${NCB_ROOT}/api/qemu-ssh"       # nc-backup's client key / known_hosts / authorized_keys
PKI_DIR="${NCB_ROOT}/api/pki"            # CA cert + admin/gateway/metrics client certs
QEMU_TLS_DIR="${NCB_ROOT}/api/qemu-tls"  # client certs for qemu+tls://
TLS_DIR="${NCB_ROOT}/tls"                # server cert/key + CA copy (shared tls)
GATEWAY_MTLS_DIR="${NCB_ROOT}/gateway/mtls"   # gateway bundles: staged + one dir per enrolled server
SSHD_DROPIN="${SSHD_DROPIN:-/etc/ssh/sshd_config.d/10-nc-backup.conf}"
IMAGES_DIR="/var/lib/libvirt/images"
SUDOERS_FILE="${SUDOERS_FILE:-/etc/sudoers.d/nc-backup}"
APPARMOR_LOCAL="${APPARMOR_LOCAL:-/etc/apparmor.d/local/abstractions/libvirt-qemu}"
APPARMOR_MARK="# nc-backup: allow virtnbdbackup NBD sockets/scratch"
# nc-backup's read-only file-restore mounts (Browse files) map a backup chain to
# /dev/nbdN with virtnbdmap, so the host needs the nbd module loaded WITH
# partition scanning. Persisted here so it survives a reboot; reverted by teardown.
NBD_MODULES_LOAD="${NBD_MODULES_LOAD:-/etc/modules-load.d/nbd.conf}"
NBD_MODPROBE_CONF="${NBD_MODPROBE_CONF:-/etc/modprobe.d/nbd.conf}"
NBD_MAX_PART="${NBD_MAX_PART:-16}"
# virtnbdbackup is installed from the project's pinned .deb (below), not apt:
# the archive lags and misses --ssh-private-key (2.48), which nc-backup needs
# for the qemu+ssh data path.
VIRTNBDBACKUP_VERSION="${VIRTNBDBACKUP_VERSION:-2.48}"
PKGS=(libvirt-daemon-system libvirt-clients qemu-utils qemu-system-x86 nbdkit openssh-server curl)

ALL_NAMES=("$OFF_NAME" "$TWO_NAME" "$RAW_NAME" "$MAN_NAME")
AUTHORIZED_KEY=""
AUTHORIZED_KEY_FILE=""
SETUP_SUDOERS=1
ACTION="setup"

log()  { echo "==> $*"; }
warn() { echo "WARN: $*" >&2; }
die()  { echo "ERROR: $*" >&2; exit 1; }

# ---- argument parsing --------------------------------------------------------
# Kept for the sudo re-exec below: the loop shifts "$@" empty, and the root pass
# re-parses from scratch, so without this `teardown`/`--no-sudoers` are dropped.
ORIG_ARGS=("$@")
while [ $# -gt 0 ]; do
  case "$1" in
    teardown)          ACTION="teardown"; shift ;;
    recreate)          ACTION="recreate"; shift ;;
    --key)             AUTHORIZED_KEY="${2:-}"; shift 2 ;;
    --key-file)        AUTHORIZED_KEY_FILE="${2:-}"; shift 2 ;;
    --no-sudoers)      SETUP_SUDOERS=0; shift ;;
    -h|--help)         sed -n '2,44p' "$0"; exit 0 ;;  # through the header's last bullet
    *)                 die "unknown argument: $1" ;;
  esac
done
[ -n "$AUTHORIZED_KEY_FILE" ] && AUTHORIZED_KEY="$(cat "$AUTHORIZED_KEY_FILE")"

# Re-exec under sudo if not root (all the libvirt/apt/ssh work needs it).
if [ "$(id -u)" -ne 0 ]; then
  exec sudo -E "$0" ${ORIG_ARGS[@]+"${ORIG_ARGS[@]}"}
fi

# Destroy + undefine the guest domains and delete their disk images. Leaves
# packages, network, sudoers, AppArmor and the base CirrOS image untouched, so
# a subsequent define recreates the guests quickly. Idempotent.
teardown_guests() {
  for name in "${ALL_NAMES[@]}"; do
    log "Destroying + undefining ${name}…"
    virsh -c "$URI" destroy "$name" 2>/dev/null || true
    virsh -c "$URI" undefine "$name" 2>/dev/null || true
    rm -f "${IMAGES_DIR}/${name}".qcow2 "${IMAGES_DIR}/${name}"-*.qcow2 "${IMAGES_DIR}/${name}"-*.raw
  done
}

# The full teardown: guests + disks, backup storage, the TLS/PKI certificates,
# and every host-level change the setup makes (sudoers, sshd drop-in, AppArmor).
# Shared by the `teardown` and `recreate` subcommands (recreate tears everything
# down, then rebuilds — tls/pki init then mint fresh certificates), so both take the exact
# same path. Leaves libvirtd/sshd, the SSH keys in ${SSH_DIR} and the config
# files in place.
teardown_all() {
  teardown_guests
  # Wipe the backup storage (all backups + the job DB). Guarded against an
  # empty or root path so a mis-set BACKUP_DIR can never nuke the filesystem.
  case "${BACKUP_DIR:-}" in
    ""|/) warn "refusing to remove backup dir '${BACKUP_DIR:-}' — skipping." ;;
    *)
      if [ -d "$BACKUP_DIR" ]; then
        log "Removing backup storage ${BACKUP_DIR}…"
        rm -rf "${BACKUP_DIR:?}"
      fi
      ;;
  esac
  # Remove the material `tls init` and `pki init` generated — the server cert +
  # its CA, the client CA and the admin/gateway/metrics client bundles, plus the
  # staged gateway bundle. All hold private keys, so a torn-down lab shouldn't
  # leave them behind. ${QEMU_TLS_DIR} is kept: the script never generates
  # certs there (operator-supplied qemu+tls material). Guarded like BACKUP_DIR
  # so an empty/root override can never nuke the filesystem.
  for dir in "$PKI_DIR" "$TLS_DIR" "$GATEWAY_MTLS_DIR"; do
    case "$dir" in
      ""|/) warn "refusing to remove cert dir '${dir}' — skipping." ;;
      *)
        if [ -d "$dir" ]; then
          log "Removing certificates in ${dir}…"
          rm -rf "${dir:?}"
        fi
        ;;
    esac
  done
  if [ -f "$SUDOERS_FILE" ]; then
    log "Removing passwordless-sudo drop-in ${SUDOERS_FILE}…"
    rm -f "$SUDOERS_FILE"
  fi
  if [ -f "$SSHD_DROPIN" ]; then
    log "Removing sshd drop-in ${SSHD_DROPIN}… (keys in ${SSH_DIR} are kept)"
    rm -f "$SSHD_DROPIN"
    if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
      systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    fi
  fi
  if [ -f "$APPARMOR_LOCAL" ] && grep -qF "$APPARMOR_MARK" "$APPARMOR_LOCAL"; then
    log "Removing AppArmor qemu exception from ${APPARMOR_LOCAL}…"
    # Drop our marker line and the rule that follows it; keep any other content.
    # Delimiter is '@', not '#': APPARMOR_MARK starts with '#', which would
    # otherwise close the address early ("extra characters after command").
    sed -i "\@^${APPARMOR_MARK}\$@,+1d" "$APPARMOR_LOCAL"
    [ -s "$APPARMOR_LOCAL" ] || rm -f "$APPARMOR_LOCAL"
    if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
      systemctl reload apparmor 2>/dev/null || true
    fi
  fi
  for f in "$NBD_MODULES_LOAD" "$NBD_MODPROBE_CONF"; do
    if [ -f "$f" ]; then
      log "Removing nbd module config ${f}…"
      rm -f "$f"
    fi
  done
  # Best-effort unload; kept if a device is still mapped (harmless to leave).
  if [ -d /sys/module/nbd ]; then
    modprobe -r nbd 2>/dev/null || true
  fi
}

if [ "$ACTION" = "teardown" ]; then
  teardown_all
  log "Done. (libvirtd/sshd left running.)"
  exit 0
fi

# Grant the invoking (non-root) user passwordless sudo for exactly the commands
# the generated config runs as root (`sudo virsh/virtnbdbackup/virtnbdrestore`),
# so nc-backup can drive backups/discovery/recovery unattended. Installed as a
# validated /etc/sudoers.d drop-in; removed by teardown.
setup_passwordless_sudo() {
  local user="${SUDO_USER:-}"
  if [ -z "$user" ] || [ "$user" = "root" ]; then
    warn "no unprivileged invoking user (SUDO_USER unset) — skipping passwordless-sudo setup."
    warn "  invoke as: sudo ./scripts/setup-hypervisor.sh   (so SUDO_USER names the nc-backup user)"
    return
  fi

  local cmds=() c p
  for c in virsh virtnbdbackup virtnbdrestore; do
    p="$(command -v "$c" 2>/dev/null || true)"
    if [ -n "$p" ]; then
      cmds+=("$p")
    else
      warn "  ${c} not found on PATH — omitted from the sudoers rule"
    fi
  done
  if [ "${#cmds[@]}" -eq 0 ]; then
    warn "none of virsh/virtnbdbackup/virtnbdrestore found — skipping passwordless-sudo setup."
    return
  fi

  local joined; joined="$(IFS=,; echo "${cmds[*]}")"
  log "Granting ${user} passwordless sudo for: ${cmds[*]}"

  local tmp; tmp="$(mktemp)"
  {
    echo "# Managed by nc-backup setup-hypervisor.sh — passwordless runner access."
    echo "# Remove with: sudo ./scripts/setup-hypervisor.sh teardown"
    echo "${user} ALL=(root) NOPASSWD: ${joined}"
  } >"$tmp"
  chmod 0440 "$tmp"

  # Validate before installing so a bad rule can never lock sudo out.
  if visudo -cf "$tmp" >/dev/null 2>&1; then
    install -m 0440 -o root -g root "$tmp" "$SUDOERS_FILE"
    log "  wrote ${SUDOERS_FILE}"
  else
    warn "generated sudoers file failed 'visudo -c' validation — NOT installing. Contents were:"
    sed 's/^/  /' "$tmp" >&2
  fi
  rm -f "$tmp"
}

# On AppArmor systems the guest's qemu is confined and cannot create the NBD
# socket/scratch files virtnbdbackup places under /var/tmp — the backup fails
# with "nbd-server-start: Failed to bind socket … Permission denied". Add a
# local override to the libvirt-qemu abstraction and reload. No-op when
# AppArmor isn't in use. Idempotent; removed by teardown.
setup_apparmor() {
  # Only relevant if AppArmor is actually enabled on this host.
  if ! command -v apparmor_parser >/dev/null 2>&1; then
    return
  fi
  if command -v aa-enabled >/dev/null 2>&1 && ! aa-enabled --quiet 2>/dev/null; then
    log "AppArmor not enabled — no qemu socket exception needed."
    return
  fi
  # Nothing to do if the qemu abstraction the override targets isn't present.
  [ -e /etc/apparmor.d/abstractions/libvirt-qemu ] || return

  if [ -f "$APPARMOR_LOCAL" ] && grep -qF "$APPARMOR_MARK" "$APPARMOR_LOCAL"; then
    log "AppArmor qemu exception already present (${APPARMOR_LOCAL})."
  else
    log "Adding AppArmor exception for virtnbdbackup sockets to ${APPARMOR_LOCAL}…"
    install -d -m 0755 "$(dirname "$APPARMOR_LOCAL")"
    {
      echo "$APPARMOR_MARK"
      echo "/var/tmp/virtnbdbackup.* rw,"
    } >>"$APPARMOR_LOCAL"
  fi

  # Reparse profiles (picks up the local override) and re-apply to the already
  # running guests' qemu so the change takes effect without a VM restart.
  if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
    systemctl reload apparmor 2>/dev/null || true
  fi
  for prof in /etc/apparmor.d/libvirt/libvirt-*; do
    [ -f "$prof" ] || continue
    case "$prof" in *.files) continue ;; esac   # skip the .files include lists
    apparmor_parser -r "$prof" 2>/dev/null || true
  done
  log "  AppArmor reloaded."
}

# Load the nbd kernel module with partition scanning so nc-backup can map a
# backup chain to a partitioned /dev/nbdN and mount it read-only (Browse files).
# Persists the module + its max_part option across reboots. Idempotent; the
# config files are removed by teardown. No-op-friendly: warns (doesn't fail) if
# the module can't be loaded, since backups themselves don't need it.
setup_nbd_module() {
  log "Enabling the nbd kernel module (max_part=${NBD_MAX_PART}) for file-restore mounts…"
  install -d -m 0755 "$(dirname "$NBD_MODULES_LOAD")" "$(dirname "$NBD_MODPROBE_CONF")"
  echo "nbd" >"$NBD_MODULES_LOAD"
  echo "options nbd max_part=${NBD_MAX_PART}" >"$NBD_MODPROBE_CONF"
  # If it's already loaded without partition support, reload to pick up max_part
  # (only possible when no device is in use — otherwise leave it for next boot).
  if [ -r /sys/module/nbd/parameters/max_part ]; then
    if [ "$(cat /sys/module/nbd/parameters/max_part)" -lt 1 ]; then
      modprobe -r nbd 2>/dev/null || warn "nbd module in use; reboot to apply max_part."
    fi
  fi
  modprobe nbd max_part="${NBD_MAX_PART}" 2>/dev/null \
    && log "  nbd module ready (/dev/nbd* available)." \
    || warn "could not load the nbd module — file-restore mounts will be unavailable."
}

# ---- packages ----------------------------------------------------------------
command -v apt-get >/dev/null || die "this script targets apt-based distros (Ubuntu/Debian)"
log "Installing packages (if missing)…"
missing=()
for p in "${PKGS[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ "${#missing[@]}" -gt 0 ]; then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
else
  log "  all packages present."
fi

# virtnbdbackup from the project's pinned .deb (>= 2.48 for --ssh-private-key,
# which nc-backup passes for the qemu+ssh data path). apt installs the .deb so
# its compiled deps (python3-libnbd/-libvirt) resolve from the archive.
cur_ver="$(command -v virtnbdbackup >/dev/null && virtnbdbackup --version 2>&1 | grep -oE '[0-9]+\.[0-9]+' | head -1 || true)"
if [ "$cur_ver" != "$VIRTNBDBACKUP_VERSION" ]; then
  deb="virtnbdbackup_${VIRTNBDBACKUP_VERSION}-1_all.deb"
  url="https://github.com/abbbi/virtnbdbackup/releases/download/v${VIRTNBDBACKUP_VERSION}/${deb}"
  log "Installing virtnbdbackup ${VIRTNBDBACKUP_VERSION} from ${url}…"
  tmp="$(mktemp -d)"
  if curl -fsSL -o "${tmp}/${deb}" "$url"; then
    apt-get update
    DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${tmp}/${deb}" \
      || die "failed to install ${deb}"
  else
    die "could not download ${url}"
  fi
  rm -rf "$tmp"
else
  log "  virtnbdbackup ${cur_ver} already present"
fi

# ---- libvirt daemon + network ------------------------------------------------
log "Ensuring libvirtd + virtlogd are running…"
if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
  systemctl enable --now virtlogd.socket 2>/dev/null || systemctl enable --now virtlogd 2>/dev/null || true
  systemctl enable --now libvirtd 2>/dev/null \
    || systemctl enable --now libvirtd.socket 2>/dev/null \
    || die "could not start libvirtd via systemd"
else
  # No systemd (e.g. minimal image) — launch the daemons directly.
  pgrep -x virtlogd >/dev/null || virtlogd -d
  pgrep -x libvirtd >/dev/null || libvirtd -d
fi
for _ in $(seq 1 30); do [ -S /var/run/libvirt/libvirt-sock ] && break; sleep 0.5; done
virsh -c "$URI" version >/dev/null || die "libvirt is not reachable at ${URI}"

log "Ensuring the default NAT network is active…"
NET_OK=0
if virsh -c "$URI" net-info default >/dev/null 2>&1; then
  virsh -c "$URI" net-autostart default >/dev/null 2>&1 || true
  virsh -c "$URI" net-start default >/dev/null 2>&1 || true   # already-active is fine
  NET_OK=1
else
  warn "no 'default' network defined; guests will boot without a NIC"
fi

# ---- acceleration: KVM if available, else TCG --------------------------------
if [ -e /dev/kvm ] && [ -w /dev/kvm ]; then
  DOMTYPE="kvm"; CPU_XML="<cpu mode='host-passthrough' check='none'/>"
  log "Using KVM acceleration (/dev/kvm present)."
else
  DOMTYPE="qemu"; CPU_XML=""
  warn "/dev/kvm not available — using slow TCG emulation (enable nested virt for speed)."
fi

net_iface=""
[ "$NET_OK" = "1" ] && net_iface="<interface type='network'><source network='default'/><model type='virtio'/></interface>"

# ---- CirrOS base image (boot disk source) ------------------------------------
mkdir -p "$IMAGES_DIR"
base="${IMAGES_DIR}/cirros-${CIRROS_VERSION}-x86_64.qcow2"
if [ ! -f "$base" ]; then
  log "Downloading CirrOS ${CIRROS_VERSION} (~20MB)…"
  curl -fL --retry 3 -o "${base}.part" "$CIRROS_URL" || die "CirrOS download failed: $CIRROS_URL"
  mv "${base}.part" "$base"
fi

# ---- guest builders ----------------------------------------------------------
boot_disk() {  # <name> -> standalone bootable qcow2 from CirrOS
  local path="${IMAGES_DIR}/$1.qcow2"
  [ -f "$path" ] || qemu-img convert -f qcow2 -O qcow2 "$base" "$path"
  echo "$path"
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
# Fill <total> bytes of a disk with random data (/dev/urandom), format-aware via
# qemu-io so it works for qcow2 as well as raw (a raw dd would corrupt a qcow2
# header). Chunked because qemu-io's `write` buffers the whole length in memory,
# so a single multi-GB write would try to allocate multiple GB.
FILL_CHUNK_BYTES=$(( 64 * 1048576 ))
fill_disk() {  # <path> <fmt> <total-bytes>
  local path="$1" fmt="$2" total="$3" off=0 len
  while [ "$off" -lt "$total" ]; do
    len=$(( total - off < FILL_CHUNK_BYTES ? total - off : FILL_CHUNK_BYTES ))
    qemu-io -f "$fmt" -c "write -s /dev/urandom $off $len" "$path" >/dev/null
    off=$(( off + len ))
  done
}
data_disk() {  # <name> <fmt> [size] -> secondary disk (vdb), seeded with data
  local size="${3:-$EXTRA_DISK_SIZE}"
  local path="${IMAGES_DIR}/$1-vdb.$2"
  if [ ! -f "$path" ]; then
    qemu-img create -f "$2" "$path" "$size" >/dev/null
    # Seed random data so the disk has allocated extents to back up: a
    # fully-sparse disk reports zero allocation and virtnbdbackup skips it.
    # Default fills the whole disk (DATA_FILL empty) so backups are substantial.
    # Written before the domain is defined/started, so the live guest is never
    # touched.
    fill_disk "$path" "$2" "$(to_bytes "${DATA_FILL:-$size}")"
  fi
  echo "$path"
}
disk_xml() {   # <dev> <fmt> <path>
  printf "    <disk type='file' device='disk'>\n      <driver name='qemu' type='%s'/>\n      <source file='%s'/>\n      <target dev='%s' bus='virtio'/>\n    </disk>\n" "$2" "$3" "$1"
}

define_guest() {  # <name> <uuid> <start:0|1> <disks_xml>
  local name="$1" uuid="$2" start="$3" disks_xml="$4"
  if ! virsh -c "$URI" dominfo "$name" >/dev/null 2>&1; then
    local tmp; tmp="$(mktemp)"
    cat >"$tmp" <<XML
<domain type='${DOMTYPE}'>
  <name>${name}</name>
  <uuid>${uuid}</uuid>
  <memory unit='MiB'>${GUEST_MEM_MIB}</memory>
  <vcpu>1</vcpu>
  <os><type arch='x86_64' machine='pc'>hvm</type><boot dev='hd'/></os>
  <features><acpi/></features>
  ${CPU_XML}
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
      && log "  ${name} running" \
      || warn "could not start ${name} (see /var/log/libvirt/qemu/${name}.log)"
  fi
}

# recreate: run the SAME full teardown as the `teardown` subcommand (guests +
# disks, backup storage, certs, sudoers/sshd/AppArmor), then let the rest of
# this script rebuild everything from scratch. libvirt is already up by here, so
# the guest destroy works; the base CirrOS image is kept, so the rebuild is fast.
if [ "$ACTION" = "recreate" ]; then
  log "Recreating from scratch: full teardown first…"
  teardown_all
fi

log "Defining guests…"

# 1) shut off, single disk.
define_guest "$OFF_NAME" "$OFF_UUID" 0 \
  "$(disk_xml vda qcow2 "$(boot_disk "$OFF_NAME")")"

# 2) running, two qcow2 disks (boot + data).
define_guest "$TWO_NAME" "$TWO_UUID" 1 \
  "$(disk_xml vda qcow2 "$(boot_disk "$TWO_NAME")")$(disk_xml vdb qcow2 "$(data_disk "$TWO_NAME" qcow2)")"

# 3) running, qcow2 boot + a raw secondary disk.
define_guest "$RAW_NAME" "$RAW_UUID" 1 \
  "$(disk_xml vda qcow2 "$(boot_disk "$RAW_NAME")")$(disk_xml vdb raw "$(data_disk "$RAW_NAME" raw)")"

# 4) running, qcow2 boot + a 2G qcow2 data disk — backed up manually (no schedule).
define_guest "$MAN_NAME" "$MAN_UUID" 1 \
  "$(disk_xml vda qcow2 "$(boot_disk "$MAN_NAME")")$(disk_xml vdb qcow2 "$(data_disk "$MAN_NAME" qcow2 "$MAN_DISK_SIZE")")"

virsh -c "$URI" list --all

# ---- SSH access: nc-backup connects as root@localhost -------------------------
# The generated config uses qemu+ssh://root@localhost/system — the same path a
# remote nc-backup server would take — so the ssh transport and host-key trust
# are exercised even in this single-host lab. Everything lives in ${SSH_DIR}:
# the service's client key (picked up as keyfile= by nc-backup), known_hosts
# (pre-seeded: scanning your own loopback can't be MITMed), and authorized_keys
# (honored for root via an sshd drop-in). A remote server's key passed with
# --key lands in the same authorized_keys; its OWN known_hosts is populated via
# 'nbctl hostkeys scan/confirm' from that server.
authorize_key() {
  grep -qxF "$1" "${SSH_DIR}/authorized_keys" || echo "$1" >>"${SSH_DIR}/authorized_keys"
}

# Reuse the SSH key of the current login session if the operator has one on
# disk (id_ed25519/ecdsa/rsa under their ~/.ssh). ssh-to-localhost authenticates
# through the same sshd + authorized_keys as the current session, so reusing that
# key means the localhost connection rides the exact credential that already
# logs you in — no separate key to manage. The private key must be a file (an
# agent-only/forwarded key can't be exported, and the root runner can't reach a
# user's agent), so an agent-only session falls back to a generated key.
# Copies the key into ${SSH_DIR} (root-owned) so nc-backup's qemu_ssh dir stays
# self-contained. Sets NCB_KEY to the resolved private-key path.
NCB_KEY="${SSH_DIR}/id_ed25519"
reuse_session_key() {
  local u="${SUDO_USER:-}" home k
  [ -n "$u" ] && [ "$u" != "root" ] || return 1
  home="$(getent passwd "$u" | cut -d: -f6)"
  [ -n "$home" ] && [ -d "${home}/.ssh" ] || return 1
  for k in id_ed25519 id_ecdsa id_rsa; do
    if [ -f "${home}/.ssh/${k}" ] && [ -f "${home}/.ssh/${k}.pub" ]; then
      install -m 600 "${home}/.ssh/${k}" "${SSH_DIR}/${k}"
      install -m 644 "${home}/.ssh/${k}.pub" "${SSH_DIR}/${k}.pub"
      NCB_KEY="${SSH_DIR}/${k}"
      log "Reusing your current-session SSH key (${home}/.ssh/${k})."
      return 0
    fi
  done
  return 1
}

setup_ssh_localhost() {
  install -d -m 700 "$SSH_DIR"
  touch "${SSH_DIR}/authorized_keys" && chmod 600 "${SSH_DIR}/authorized_keys"

  # An existing nc-backup key wins (idempotent re-runs); else reuse the current
  # session's key; else generate a dedicated one.
  if [ -f "${SSH_DIR}/id_ed25519" ]; then
    NCB_KEY="${SSH_DIR}/id_ed25519"
  elif ! reuse_session_key; then
    log "Generating nc-backup's SSH client key (${SSH_DIR}/id_ed25519)…"
    ssh-keygen -q -t ed25519 -N "" -C "nc-backup@$(hostname -s)" -f "${SSH_DIR}/id_ed25519"
    NCB_KEY="${SSH_DIR}/id_ed25519"
  fi
  authorize_key "$(cat "${NCB_KEY}.pub")"
  if [ -n "$AUTHORIZED_KEY" ]; then
    log "Authorizing the provided remote key for root (qemu+ssh access)…"
    authorize_key "$AUTHORIZED_KEY"
  fi

  # Key-only root login, reading authorized_keys from the nc-backup dir (in
  # addition to the default) — keeps all nc-backup ssh state in one place.
  if [ ! -f "$SSHD_DROPIN" ]; then
    log "Installing sshd drop-in ${SSHD_DROPIN}…"
    install -d -m 755 "$(dirname "$SSHD_DROPIN")"
    cat >"$SSHD_DROPIN" <<CONF
# Managed by nc-backup setup-hypervisor.sh — remove with '$0 teardown'.
PermitRootLogin prohibit-password
Match User root
    AuthorizedKeysFile .ssh/authorized_keys ${SSH_DIR}/authorized_keys
CONF
    if command -v sshd >/dev/null 2>&1 && ! sshd -t 2>/dev/null; then
      warn "sshd rejected the generated drop-in — removing it. Contents were:"
      sed 's/^/  /' "$SSHD_DROPIN" >&2
      rm -f "$SSHD_DROPIN"
    fi
  fi
  if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
    systemctl enable --now ssh 2>/dev/null || systemctl enable --now sshd 2>/dev/null || true
    systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
  else
    pgrep -x sshd >/dev/null || /usr/sbin/sshd
  fi

  # Pre-trust this host's own keys so the first backup needs no confirm step.
  local scanned=""
  scanned="$(ssh-keyscan -T 5 localhost 2>/dev/null || true)"
  if [ -n "$scanned" ]; then
    touch "${SSH_DIR}/known_hosts" && chmod 600 "${SSH_DIR}/known_hosts"
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      grep -qxF "$line" "${SSH_DIR}/known_hosts" || echo "$line" >>"${SSH_DIR}/known_hosts"
    done <<<"$scanned"
    log "localhost host keys trusted in ${SSH_DIR}/known_hosts:"
    ssh-keygen -lf "${SSH_DIR}/known_hosts" 2>/dev/null | sed 's/^/    /' || true
  else
    warn "ssh-keyscan localhost returned nothing — trust it later with: nbctl hostkeys scan"
  fi
}

# Prove the qemu+ssh auth path end-to-end: key-only auth as root@localhost
# against the pre-trusted known_hosts — exactly the credentials nc-backup's
# runner uses. BatchMode forbids prompts, so a broken drop-in/key/permission
# fails here instead of at the first backup. One retry covers sshd still
# reloading the drop-in.
verify_ssh_localhost() {
  if [ ! -s "${SSH_DIR}/known_hosts" ]; then
    warn "skipping SSH auth check — no trusted host keys (see the keyscan warning above)."
    return 0
  fi
  local attempt
  for attempt in 1 2; do
    if ssh -i "$NCB_KEY" \
        -o BatchMode=yes -o IdentitiesOnly=yes \
        -o UserKnownHostsFile="${SSH_DIR}/known_hosts" \
        -o StrictHostKeyChecking=yes \
        -o ConnectTimeout=10 \
        root@localhost true 2>/dev/null; then
      log "SSH auth verified (root@localhost, key ${NCB_KEY})."
      return 0
    fi
    [ "$attempt" = 1 ] && sleep 2
  done
  die "SSH key auth to root@localhost failed — qemu+ssh backups would fail the same way.
Check the sshd drop-in (${SSHD_DROPIN}) and ${SSH_DIR}/authorized_keys, then debug with:
  ssh -v -i ${NCB_KEY} -o IdentitiesOnly=yes -o UserKnownHostsFile=${SSH_DIR}/known_hosts root@localhost true"
}

setup_ssh_localhost
verify_ssh_localhost

# ---- passwordless sudo + AppArmor exception for the nc-backup runner ---------
if [ "$SETUP_SUDOERS" = "1" ]; then
  setup_passwordless_sudo
else
  log "Skipping passwordless-sudo setup (--no-sudoers)."
fi
setup_apparmor
setup_nbd_module

# Best-effort primary IP for the qemu+ssh URI hint.
HOST_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')"
HOST_IP="${HOST_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
HOST_IP="${HOST_IP:-<this-host-ip>}"

# ---- nc-backup directory tree ------------------------------------------------
# Create every directory the config references up front so nothing downstream has
# to. The dirs that hold private keys are 0700 (root-only); `nbctl tls init` and
# `nbctl pki init` re-assert 0700 on tls/pki when they run. qemu-ssh is created by the SSH step
# above; re-created here idempotently in case that was skipped.
install -d -m 700 "$(dirname "$API_CONFIG_OUT")" "$(dirname "$GATEWAY_CONFIG_OUT")" \
  "$SSH_DIR" "$PKI_DIR" "$QEMU_TLS_DIR" "$TLS_DIR" "$GATEWAY_MTLS_DIR"

# ---- example nc-backup config ------------------------------------------------
# Each service reads its own file. Always overwrite: the configs are copies of
# the in-repo examples, so a re-run picks up their latest form (edit the source,
# not the installed copy). 0600: the gateway file carries the gateway's session
# secret + local password (hashed on first serve).
install_config() {  # <src> <dst>
  if [ ! -f "$1" ]; then
    warn "config file not found ($1) — skipping."
  else
    log "Installing nc-backup config $1 → $2"
    install -m 600 "$1" "$2"
  fi
}
install_config "$API_CONFIG_SRC" "$API_CONFIG_OUT"
install_config "$GATEWAY_CONFIG_SRC" "$GATEWAY_CONFIG_OUT"

# ---- TLS/PKI bootstrap -------------------------------------------------------
# Two independent generators, neither of which the servers ever run themselves
# (both idempotent — existing certs are left untouched):
#   tls init  — the server cert both listeners present + the CA that signed it,
#               under <root>/tls. SANs come from both configs' tls.server_names.
#   pki init  — the client CA + admin/gateway/metrics client certs under
#               <root>/api/pki (what the API verifies clients against). It also
#               stages the gateway's mTLS bundle
#               (gateway/mtls/{gateway.pem,gateway.key,cacert.pem}) so the
#               gateway never reads the private PKI itself.
# Order matters: staging copies the *server* CA from <root>/tls, so tls init runs
# first. Run here when nc-backup is importable; otherwise generate the certs
# manually before starting serve-api (it refuses to start without them).
if "$NCB_PY" -c 'import nc_backup' >/dev/null 2>&1; then
  log "Bootstrapping the server certificate (nbctl tls init)…"
  "$NCB_PY" -m nc_backup.cli --config "${API_CONFIG_OUT}" tls init \
    --gateway-config "${GATEWAY_CONFIG_OUT}" \
    || warn "tls init failed — run '${NCB_PY} -m nc_backup.cli --config ${API_CONFIG_OUT} tls init' before serve-api."
  log "Bootstrapping the client PKI (nbctl pki init)…"
  "$NCB_PY" -m nc_backup.cli --config "${API_CONFIG_OUT}" pki init \
    || warn "pki init failed — run '${NCB_PY} -m nc_backup.cli --config ${API_CONFIG_OUT} pki init' before serve-api."
  # The gateway config ships with two servers[] entries (local/local2 — this
  # same host, so the lab exercises the multi-server picker). Bundle paths are
  # derived from the id, so stage the pki-init gateway bundle at each entry's
  # <mtls>/<id>/ directory. Idempotent: plain copies of managed material.
  for id in local local2; do
    if [ -f "${GATEWAY_MTLS_DIR}/gateway.pem" ]; then
      install -d -m 700 "${GATEWAY_MTLS_DIR}/${id}"
      install -m 644 "${GATEWAY_MTLS_DIR}/gateway.pem" "${GATEWAY_MTLS_DIR}/${id}/client.pem"
      install -m 600 "${GATEWAY_MTLS_DIR}/gateway.key" "${GATEWAY_MTLS_DIR}/${id}/client.key"
      install -m 644 "${GATEWAY_MTLS_DIR}/cacert.pem" "${GATEWAY_MTLS_DIR}/${id}/cacert.pem"
      log "Staged gateway server bundle ${GATEWAY_MTLS_DIR}/${id}/"
    else
      warn "no staged gateway bundle in ${GATEWAY_MTLS_DIR} — gateway server '${id}' has no mTLS bundle."
    fi
  done
else
  warn "nc-backup not importable (tried ${NCB_PY}) — run 'tls init' then 'pki init' before serve-api to generate the certificates, then re-run this script so the gateway server bundles are staged."
fi

cat <<EOF

==> Hypervisor ready.
    ${OFF_NAME}  (${OFF_UUID})  $(virsh -c "$URI" domstate "$OFF_NAME" 2>/dev/null)   single disk
    ${TWO_NAME}  (${TWO_UUID})  $(virsh -c "$URI" domstate "$TWO_NAME" 2>/dev/null)   vda+vdb qcow2
    ${RAW_NAME}  (${RAW_UUID})  $(virsh -c "$URI" domstate "$RAW_NAME" 2>/dev/null)   vda qcow2 + vdb raw
    ${MAN_NAME}  (${MAN_UUID})  $(virsh -c "$URI" domstate "$MAN_NAME" 2>/dev/null)   vda qcow2 + vdb ${MAN_DISK_SIZE} (manual)
    accel:       ${DOMTYPE}
    api config:  ${API_CONFIG_OUT}
    gateway config: ${GATEWAY_CONFIG_OUT}
    sudoers:     $( [ "$SETUP_SUDOERS" = "1" ] && { [ -f "$SUDOERS_FILE" ] && echo "${SUDOERS_FILE} (${SUDO_USER:-?} → NOPASSWD virsh/virtnbdbackup/virtnbdrestore)" || echo "not written (see warnings above)"; } || echo "skipped (--no-sudoers)" )
    local URI:   qemu+ssh://root@localhost/system  (key ${NCB_KEY}, host keys pre-trusted)
    remote URI:  qemu+ssh://root@${HOST_IP}/system  $( [ -n "$AUTHORIZED_KEY" ] && echo "(key authorized)" || echo "(pass --key to enable)" )

Back them up with nc-backup (sudo: the ssh client key in ${SSH_DIR} is root-only):

  # Certificates were bootstrapped above (nbctl tls init + pki init); serve-api can start.
  sudo python -m nc_backup serve-api --config-file ${API_CONFIG_OUT} &   # API on https://localhost:8443
  # Optional web UI (via the gateway): https://localhost:9443
  # sudo python -m nc_backup serve-gateway --config-file ${GATEWAY_CONFIG_OUT} &
  sudo python -m nc_backup.cli backup ${OFF_UUID} --level copy    # offline copy
  sudo python -m nc_backup.cli backup ${TWO_UUID} --level full    # then --level inc
  sudo python -m nc_backup.cli backup ${RAW_UUID} --level full    # raw disk full-copied
  sudo python -m nc_backup.cli backup ${MAN_UUID} --level full    # manual (no schedule)

Tear down with:  sudo $0 teardown   # destroys guests + disks, wipes ${BACKUP_DIR} + the TLS/PKI certs
EOF
