#!/usr/bin/env bash
#
# Set up LOCAL libvirt "hypervisors" with tiny shut-off VMs for testing
# nc-backup end-to-end inside this dev container. Idempotent — safe to re-run.
#
#   ./scripts/setup-test-hypervisor.sh            # install, start libvirtd+sshd, define VMs
#   ./scripts/setup-test-hypervisor.sh teardown   # undefine VMs + remove disks
#
# It exercises BOTH access paths against the one local libvirtd:
#   * cluster "local" — qemu:///system (unix socket, no SSH)         -> testvm
#   * cluster "ssh"   — qemu+ssh://root@localhost/system (SSH)       -> testvm2
#
# For the SSH path it installs an ssh server and a fixed root key (generated
# once at /root/.ssh/id_ed25519, reused thereafter) authorized for root login,
# mirroring what `nc-backup register` does for known_hosts.
#
# Notes: no /dev/kvm in the container, so domains use TCG (type='qemu'); they
# are only ever *defined*, never booted (offline `copy` backups don't need it).
set -euo pipefail

VM1_NAME="${VM1_NAME:-testvm}"
VM1_UUID="${VM1_UUID:-11111111-2222-3333-4444-555555555555}"
VM2_NAME="${VM2_NAME:-testvm2}"
VM2_UUID="${VM2_UUID:-22222222-3333-4444-5555-666666666666}"
# A qcow2 VM that is *started* so full/incremental (auto) backups can be tested
# (incrementals need a running domain + qcow2 dirty bitmaps).
VM3_NAME="${VM3_NAME:-livevm}"
VM3_UUID="${VM3_UUID:-44444444-5555-6666-7777-888888888888}"
DISK_SIZE="${DISK_SIZE:-10M}"
URI="qemu:///system"
CONFIG_OUT="${CONFIG_OUT:-/tmp/nc-test-config.yaml}"
PKGS=(virtnbdbackup libvirt-daemon-system libvirt-clients qemu-utils qemu-system-x86 nbdkit openssh-server)

log() { echo "==> $*"; }
disk_path() { echo "/var/lib/libvirt/images/$1.qcow2"; }

define_vm() {
  local name="$1" uuid="$2" disk
  disk="$(disk_path "$name")"
  sudo test -f "$disk" || sudo qemu-img create -f qcow2 "$disk" "$DISK_SIZE" >/dev/null
  if ! sudo virsh -c "$URI" dominfo "$name" >/dev/null 2>&1; then
    local tmp
    tmp="$(mktemp)"
    cat >"$tmp" <<XML
<domain type='qemu'>
  <name>${name}</name>
  <uuid>${uuid}</uuid>
  <memory unit='MiB'>128</memory>
  <vcpu>1</vcpu>
  <os><type arch='x86_64' machine='pc'>hvm</type><boot dev='hd'/></os>
  <devices>
    <emulator>/usr/bin/qemu-system-x86_64</emulator>
    <disk type='file' device='disk'>
      <driver name='qemu' type='qcow2'/>
      <source file='${disk}'/>
      <target dev='vda' bus='virtio'/>
    </disk>
  </devices>
</domain>
XML
    sudo virsh -c "$URI" define "$tmp"
    rm -f "$tmp"
  fi
}

relax_libvirt_security() {
  # Containers can't set the security xattrs libvirt uses, which blocks
  # *starting* a domain. Disable them so livevm can run (idempotent).
  if ! grep -qE '^security_driver' /etc/libvirt/qemu.conf 2>/dev/null; then
    sudo tee -a /etc/libvirt/qemu.conf >/dev/null <<'CONF'

# --- nc-backup dev-container overrides (unprivileged FS) ---
security_driver = "none"
remember_owner = 0
dynamic_ownership = 0
namespaces = []
CONF
  fi
}

teardown() {
  log "Undefining VMs + removing disks…"
  for name in "$VM1_NAME" "$VM2_NAME" "$VM3_NAME"; do
    sudo virsh -c "$URI" destroy "$name" 2>/dev/null || true
    sudo virsh -c "$URI" undefine "$name" 2>/dev/null || true
    sudo rm -f "$(disk_path "$name")"
  done
  log "Done. (sshd/libvirtd left running.)"
}

if [ "${1:-setup}" = "teardown" ]; then
  teardown
  exit 0
fi

log "Installing packages (if missing)…"
missing=()
for p in "${PKGS[@]}"; do dpkg -s "$p" >/dev/null 2>&1 || missing+=("$p"); done
if [ "${#missing[@]}" -gt 0 ]; then
  sudo apt-get update
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends "${missing[@]}"
else
  log "  all packages present."
fi

log "Relaxing libvirt security (so domains can start in the container)…"
relax_libvirt_security

log "Ensuring libvirtd + virtlogd are running…"
if ! pgrep -x libvirtd >/dev/null 2>&1; then
  sudo libvirtd -d
  for _ in $(seq 1 20); do [ -S /var/run/libvirt/libvirt-sock ] && break; sleep 0.5; done
fi
sudo pgrep -x virtlogd >/dev/null || sudo virtlogd -d   # needed to start domains
sudo virsh -c "$URI" version >/dev/null

log "Setting up ssh server + fixed root key (for the qemu+ssh path)…"
sudo mkdir -p /run/sshd
sudo ssh-keygen -A >/dev/null            # host keys (idempotent)
sudo install -d -m 700 /root/.ssh
sudo test -f /root/.ssh/id_ed25519 || \
  sudo ssh-keygen -t ed25519 -N '' -C 'nc-backup-test' -f /root/.ssh/id_ed25519 >/dev/null
sudo bash -c 'cat /root/.ssh/id_ed25519.pub > /root/.ssh/authorized_keys; chmod 600 /root/.ssh/authorized_keys'
pgrep -x sshd >/dev/null || sudo /usr/sbin/sshd
# Trust localhost's host key (what `nc-backup register` does).
sudo bash -c 'ssh-keyscan -t ed25519 localhost 127.0.0.1 ::1 2>/dev/null > /root/.ssh/known_hosts'
sudo ssh -o BatchMode=yes -o ConnectTimeout=5 root@localhost true \
  && log "  root SSH to localhost by key: OK" \
  || { echo "ERROR: root SSH to localhost failed"; exit 1; }

log "Defining VMs…"
define_vm "$VM1_NAME" "$VM1_UUID"
define_vm "$VM2_NAME" "$VM2_UUID"
define_vm "$VM3_NAME" "$VM3_UUID"

log "Starting ${VM3_NAME} (for full/incremental tests)…"
if [ "$(sudo virsh -c "$URI" domstate "$VM3_NAME" 2>/dev/null)" != "running" ]; then
  sudo virsh -c "$URI" start "$VM3_NAME" \
    && log "  ${VM3_NAME} running" \
    || log "  WARN: could not start ${VM3_NAME} — full/incremental tests unavailable"
fi
sudo virsh -c "$URI" list --all

log "Writing example nc-backup config to ${CONFIG_OUT}"
cat >"$CONFIG_OUT" <<YAML
# Local test config for nc-backup (generated by setup-test-hypervisor.sh).
backup:
  dir: /tmp/nc-backups
runner:
  # Run the tools as root so they can reach libvirt/SSH in this container.
  backup_command: "sudo virtnbdbackup"
  restore_command: "sudo virtnbdrestore"
  virsh_command: "sudo virsh"
clusters:
  - name: local                       # local unix-socket path (no SSH)
    hypervisors:
      - name: localhost-local
        fqdn: localhost
        uri: "qemu:///system"
    vms:
      - uuid: ${VM1_UUID}
        name: ${VM1_NAME}
        type: copy
  - name: ssh                         # SSH transport to the same libvirtd
    hypervisors:
      - name: localhost-ssh
        fqdn: localhost
        uri: "qemu+ssh://root@{fqdn}/system"
    vms:
      - uuid: ${VM2_UUID}
        name: ${VM2_NAME}
        type: copy
  - name: live                        # a running VM for full/incremental (auto)
    hypervisors:
      - name: localhost-live
        fqdn: localhost
        uri: "qemu:///system"
    vms:
      - uuid: ${VM3_UUID}
        name: ${VM3_NAME}
        type: auto
YAML

cat <<EOF

==> Test hypervisors ready:
    local (qemu:///system, shut off)    -> ${VM1_NAME}  ${VM1_UUID}
    ssh   (qemu+ssh, shut off)          -> ${VM2_NAME}  ${VM2_UUID}
    live  (qemu:///system, running)     -> ${VM3_NAME}  ${VM3_UUID}

Run backups through nc-backup:

  .venv/bin/python -m nc_backup serve --config-file ${CONFIG_OUT} --port 8080 &
  .venv/bin/python -m nc_backup client backup ${VM1_UUID} --level copy   # local, offline copy
  .venv/bin/python -m nc_backup client backup ${VM2_UUID} --level copy   # SSH, offline copy
  # full then incremental against the running VM:
  .venv/bin/python -m nc_backup client backup ${VM3_UUID} --level full
  .venv/bin/python -m nc_backup client backup ${VM3_UUID} --level inc
  ls -lR /tmp/nc-backups
EOF
