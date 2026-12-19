# Hypervisors

The backup API reaches each hypervisor over SSH (`qemu+ssh://`, as root by
default) and copies disk data over an NBD channel the hypervisor's qemu
opens.

![The backup API reaches a hypervisor over SSH and NBD, after an admin confirms its host key](images/hypervisors.svg)

## What each hypervisor needs

- **libvirt**, with the VMs as libvirt domains.
- **The API's SSH public key** in root's `authorized_keys`. Show it in the web
  UI (**Backup servers → Open → SSH key**) or with
  `docker exec nc-backup-api nbctl ssh-key show`.
- **A name the API resolves.** The libvirt URI defaults to
  `qemu+ssh://root@{fqdn}/system`. See [Networking and DNS](networking.md).
- **Open ports, from the backup server:** 22/tcp, and the NBD range
  20000-20099/tcp (`system.nbd_port_first`..`nbd_port_last` in the API
  config). Each running backup or restore uses one port; keep the range as
  narrow as the concurrency caps allow.
- **For Ceph RBD VMs:** `rbd` with access to the pools, and an active libvirt
  rbd pool for each Ceph pool a restore writes to. See [Ceph RBD](ceph.md).

The SSH key is generated on the API's first start
(`<root>/api/qemu-ssh/id_ed25519`). To use your own, put it there first
(`id_ed25519`, else `id_ecdsa` or `id_rsa`); it is never replaced.

## Host keys

The API trusts a hypervisor only after an admin confirms its host key. The
trust store is `<root>/api/qemu-ssh/known_hosts`; nc-backup's connections to a
host whose key is not trusted fail, and a `no_verify` in a URI is ignored.
One connection is the exception; see below.

Adding a hypervisor (web UI or API) collects its key automatically; so does
**Scan host keys** on a cluster in the web UI. The page then lists the pending
fingerprints. Check each against the hypervisor
(`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` there) and confirm it.

From the CLI:

```bash
nbctl hostkeys scan [--cluster C [--hypervisor H]]  # collect keys (trusts nothing)
nbctl hostkeys pending                              # fingerprints awaiting review
nbctl hostkeys confirm SHA256:...                   # trust, after checking it
nbctl hostkeys reject --host hv1.example.com        # or drop them
nbctl hostkeys list                                 # what is trusted
```

- Confirming or rejecting needs the `hostkey.trust` permission (the admin
  role, or the admin certificate). Scanning does not.
- A key that differs from the trusted one is flagged `changed` (possibly a
  man in the middle) and shows the old fingerprint; confirming it replaces the
  old key.
- To seed the trust store, copy an existing `known_hosts` into
  `<root>/api/qemu-ssh/`.

**Which connections check it.** nc-backup's own commands on the hypervisor
(`rbd`, `qemu-img`, reading VM state) use this file directly. `virsh` and
`virtnbdbackup` read `~/.ssh/known_hosts` instead, so the Docker image links
that to the trust store at start; it leaves a real file there alone, and
then those two trust that file.

**virtnbdbackup's own session.** During a backup or restore, virtnbdbackup
opens a second SSH session to the name the hypervisor reports with
`virsh hostname`, which can differ from its `fqdn`. That session reads the same
trust store but **accepts a key it does not know**; it refuses only a key that
differs from a trusted one for that name. So use the name `virsh hostname`
reports as the hypervisor's `fqdn` where you can: the key you confirm then
covers both sessions. Where the names differ (as with CloudStack's
`address: ip`), add that name's checked key to the trust store yourself. That
name must also resolve on the backup server.

## CloudStack

A cluster can be a CloudStack zone, its hosts and VMs read from the management
server. See [CloudStack](cloudstack.md) for the API key's permissions, the
hosts' extra requirements and restores.
