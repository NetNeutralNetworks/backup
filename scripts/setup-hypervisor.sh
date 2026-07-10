#!/usr/bin/env bash
#
# Turn THIS machine (a plain Ubuntu/Debian VM) into a libvirt/qemu hypervisor
# that nc-backup can target, with three guest VMs that exercise different backup
# paths. Idempotent — safe to re-run.
#
#   sudo ./scripts/setup-hypervisor.sh                     # install + define + boot guests
#   sudo ./scripts/setup-hypervisor.sh --key "ssh-ed25519 AAAA... backup"   # + authorize a remote key
#   sudo ./scripts/setup-hypervisor.sh --key-file /path/to/id.pub
#   sudo ./scripts/setup-hypervisor.sh teardown            # destroy+undefine guests, remove disks
#
# Guests defined:
#   * guest-off       — shut off, single disk        (offline 'copy' backups)
#   * guest-twodisk   — running, two qcow2 disks      (multi-disk / disk selection)
#   * guest-raw       — running, qcow2 + a raw disk   (--raw: raw disks full-copied)
#
# What it does:
#   * installs libvirt/qemu/virtnbdbackup (+ openssh-server for the qemu+ssh path)
#   * starts libvirtd (systemd if present, else daemon) and the default NAT network
#   * uses KVM when /dev/kvm is available, otherwise falls back to TCG emulation
#   * boots the running guests from a tiny CirrOS image (full/incremental backups
#     need a *running* domain with qcow2 dirty bitmaps); the disk contents don't
#     matter — the guests exist only to be backed up
#   * optionally authorizes an SSH public key for root (remote qemu+ssh access)
#   * writes an example nc-backup config naming this hypervisor + all three guests
set -euo pipefail

# name  uuid                                    start  extra-disk
# guest-off      shut off, no extra disk
# guest-twodisk  running, extra qcow2 (vdb)
# guest-raw      running, extra raw   (vdb)
OFF_NAME="${OFF_NAME:-guest-off}";         OFF_UUID="${OFF_UUID:-cafe0000-0000-4000-8000-000000000001}"
TWO_NAME="${TWO_NAME:-guest-twodisk}";     TWO_UUID="${TWO_UUID:-cafe0000-0000-4000-8000-000000000002}"
RAW_NAME="${RAW_NAME:-guest-raw}";         RAW_UUID="${RAW_UUID:-cafe0000-0000-4000-8000-000000000003}"

GUEST_MEM_MIB="${GUEST_MEM_MIB:-256}"          # CirrOS wants >=128; 256 is comfortable
EXTRA_DISK_SIZE="${EXTRA_DISK_SIZE:-64M}"      # size of the secondary data disks
CIRROS_VERSION="${CIRROS_VERSION:-0.6.2}"
CIRROS_URL="${CIRROS_URL:-https://download.cirros-cloud.net/${CIRROS_VERSION}/cirros-${CIRROS_VERSION}-x86_64-disk.img}"
CONFIG_OUT="${CONFIG_OUT:-/tmp/nc-hypervisor-config.yaml}"
URI="qemu:///system"
IMAGES_DIR="/var/lib/libvirt/images"
PKGS=(virtnbdbackup libvirt-daemon-system libvirt-clients qemu-utils qemu-system-x86 nbdkit openssh-server curl)

ALL_NAMES=("$OFF_NAME" "$TWO_NAME" "$RAW_NAME")
AUTHORIZED_KEY=""
AUTHORIZED_KEY_FILE=""
ACTION="setup"

log()  { echo "==> $*"; }
warn() { echo "WARN: $*" >&2; }
die()  { echo "ERROR: $*" >&2; exit 1; }

# ---- argument parsing --------------------------------------------------------
while [ $# -gt 0 ]; do
  case "$1" in
    teardown)          ACTION="teardown"; shift ;;
    --key)             AUTHORIZED_KEY="${2:-}"; shift 2 ;;
    --key-file)        AUTHORIZED_KEY_FILE="${2:-}"; shift 2 ;;
    -h|--help)         sed -n '2,33p' "$0"; exit 0 ;;
    *)                 die "unknown argument: $1" ;;
  esac
done
[ -n "$AUTHORIZED_KEY_FILE" ] && AUTHORIZED_KEY="$(cat "$AUTHORIZED_KEY_FILE")"

# Re-exec under sudo if not root (all the libvirt/apt/ssh work needs it).
if [ "$(id -u)" -ne 0 ]; then
  exec sudo -E "$0" "$@"
fi

teardown() {
  for name in "${ALL_NAMES[@]}"; do
    log "Destroying + undefining ${name}…"
    virsh -c "$URI" destroy "$name" 2>/dev/null || true
    virsh -c "$URI" undefine "$name" 2>/dev/null || true
    rm -f "${IMAGES_DIR}/${name}".qcow2 "${IMAGES_DIR}/${name}"-*.qcow2 "${IMAGES_DIR}/${name}"-*.raw
  done
  log "Done. (libvirtd/sshd left running.)"
}

if [ "$ACTION" = "teardown" ]; then
  teardown
  exit 0
fi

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

# virtnbdbackup >= 2.30 is required for the broken-chain auto-fallback-to-full.
if command -v virtnbdbackup >/dev/null; then
  ver="$(virtnbdbackup --version 2>&1 | grep -oE '[0-9]+\.[0-9]+' | head -1 || true)"
  [ -n "$ver" ] && log "  virtnbdbackup ${ver} detected"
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
data_disk() {  # <name> <fmt> -> blank secondary disk (vdb)
  local path="${IMAGES_DIR}/$1-vdb.$2"
  [ -f "$path" ] || qemu-img create -f "$2" "$path" "$EXTRA_DISK_SIZE" >/dev/null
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

virsh -c "$URI" list --all

# ---- SSH access for a remote nc-backup server --------------------------------
if [ -n "$AUTHORIZED_KEY" ]; then
  log "Authorizing the provided key for root (qemu+ssh access)…"
  install -d -m 700 /root/.ssh
  touch /root/.ssh/authorized_keys && chmod 600 /root/.ssh/authorized_keys
  grep -qxF "$AUTHORIZED_KEY" /root/.ssh/authorized_keys || echo "$AUTHORIZED_KEY" >>/root/.ssh/authorized_keys
  if ! grep -qE '^\s*PermitRootLogin' /etc/ssh/sshd_config; then
    echo 'PermitRootLogin prohibit-password' >>/etc/ssh/sshd_config
    if command -v systemctl >/dev/null && [ -d /run/systemd/system ]; then
      systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || true
    fi
  fi
fi

# Best-effort primary IP for the qemu+ssh URI hint.
HOST_IP="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{print $7; exit}')"
HOST_IP="${HOST_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
HOST_IP="${HOST_IP:-<this-host-ip>}"

# ---- example nc-backup config ------------------------------------------------
log "Writing example nc-backup config to ${CONFIG_OUT}"
cat >"$CONFIG_OUT" <<YAML
# nc-backup config for the hypervisor set up by setup-hypervisor.sh.
backup:
  dir: /var/lib/nc-backup            # adjust to your backup volume
runner:
  backup_command: "sudo virtnbdbackup"
  restore_command: "sudo virtnbdrestore"
  virsh_command: "sudo virsh"
clusters:
  - name: lab
    hypervisors:
      # If nc-backup runs on THIS host, use the local socket:
      - name: $(hostname -s)
        fqdn: ${HOST_IP}
        uri: "qemu:///system"
        # If nc-backup runs on a SEPARATE host, use qemu+ssh instead
        # (authorize its key via --key / --key-file) and set:
        # uri: "qemu+ssh://root@{fqdn}/system"
    vms:
      - uuid: ${OFF_UUID}            # shut off -> offline copy
        name: ${OFF_NAME}
        type: copy
      - uuid: ${TWO_UUID}            # running, two disks -> full/incremental
        name: ${TWO_NAME}
        type: auto
        schedule: "*/15 * * * *"
        # disks: [vda]               # uncomment to back up only vda
      - uuid: ${RAW_UUID}            # running, has a raw disk
        name: ${RAW_NAME}
        type: auto
        raw: true                    # include the raw disk (always full-copied)
        schedule: "*/15 * * * *"
YAML

cat <<EOF

==> Hypervisor ready.
    ${OFF_NAME}  (${OFF_UUID})  $(virsh -c "$URI" domstate "$OFF_NAME" 2>/dev/null)   single disk
    ${TWO_NAME}  (${TWO_UUID})  $(virsh -c "$URI" domstate "$TWO_NAME" 2>/dev/null)   vda+vdb qcow2
    ${RAW_NAME}  (${RAW_UUID})  $(virsh -c "$URI" domstate "$RAW_NAME" 2>/dev/null)   vda qcow2 + vdb raw
    accel:       ${DOMTYPE}
    config:      ${CONFIG_OUT}
    remote URI:  qemu+ssh://root@${HOST_IP}/system  $( [ -n "$AUTHORIZED_KEY" ] && echo "(key authorized)" || echo "(pass --key to enable)" )

Back them up with nc-backup (from wherever nc-backup runs):

  python -m nc_backup serve --config-file ${CONFIG_OUT} --port 8080 &
  python -m nc_backup client backup ${OFF_UUID} --level copy    # offline copy
  python -m nc_backup client backup ${TWO_UUID} --level full    # then --level inc
  python -m nc_backup client backup ${RAW_UUID} --level full    # raw disk full-copied

Tear down with:  sudo $0 teardown
EOF
