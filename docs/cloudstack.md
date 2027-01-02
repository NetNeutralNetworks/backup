# CloudStack

A cluster can be a CloudStack zone: its hypervisors and VMs are read from
the CloudStack management server, not added by hand. Backups still run
against the KVM hosts; CloudStack is asked what exists and, for a restore,
to take the disks back.

## The management server

Add it on **Virtual infrastructure → Add CloudStack server**, or in the API
config:

```yaml
backup_server:
  virtual_infrastructure:
    - type: cloudstack
      name: cloudstack                           # clusters refer to it
      url: https://cloud.example.com/client/api  # https; http only to a loopback address
      api_key: "<key>"
      secret_key: "<secret>"
      ca_cert: |                                 # optional: trusted instead of the system store
        -----BEGIN CERTIFICATE-----
        ...
```

- Requests are signed and expire after 5 minutes; the secret key is never
  sent. Keep the backup server's clock in sync.
- A new `url` is refused unless both keys come with it.
- A server is not removed while a cluster takes a zone from it.

## The API key

The key needs these commands, and no others:

| For | Commands |
|---|---|
| Inventory and backup | `listVirtualMachines`, `listSystemVms`, `listRouters`, `listHosts`, `listStoragePools`, `listZones` |
| Restore as volumes | `importVolume`, `queryAsyncJobResult` |
| Restore replacing the VM's disks | the above, `listVolumes`, `detachVolume`, `attachVolume` |
| Restore as a new VM | the above, `deployVirtualMachine`, `deleteVolume`; `startVirtualMachine` to start it |
| Choosing a restore's owner, offering, template or networks | `listDomains`, `listAccounts`, `listProjects`, `listNetworks`, `listServiceOfferings`, `listTemplates` |

The built-in *Read-Only Admin* role is enough for backups; restores fail
with it. For restores, give the key's account a role of type *Admin* with
one `allow` rule per command and a last rule `*` `deny`. Without that last
rule, CloudStack grants an Admin role every command no rule names.

## Backing up a zone

On the server's page, **Set up…** a zone; or in the config:

```yaml
  clusters:
    - name: zone-a
      cloudstack:
        server: cloudstack
        zone: zone-a                          # its name in CloudStack; one cluster per zone
        uri: "qemu+ssh://root@{fqdn}/system"  # for every host of the zone
        address: name                         # name | ip: what becomes {fqdn}
        nbd_tls: false
        max_concurrent_backups: 2             # per host; unset: the system default
        hosts:                                # optional, by CloudStack host name
          kvm01: { fqdn: kvm01.example.com, nbd_ip: 10.0.0.11 }
      protection:
        mode: all
        skip_stopped: true
```

- **`address`:** `name` connects to the host name CloudStack reports, which
  must resolve on the backup server; `ip` to the host's IP address in
  CloudStack.
- Every KVM host CloudStack lists in the zone is a hypervisor of the cluster;
  `hypervisors` stays empty. Rules can match a CloudStack `project` or
  `account`.
- A stopped CloudStack VM has no libvirt domain, so its scheduled run fails;
  with `skip_stopped: true` it is recorded as skipped.
- VMs on Ceph RBD primary storage are backed up as in [Ceph RBD](ceph.md);
  the others with virtnbdbackup.

**Reading.** Every `system.inventory_refresh_seconds` (default 300) the API
reads each server's VMs (project VMs included), system VMs, routers, KVM
hosts, storage pools and zones; **Refresh** in the web UI reads at once.
Views show the last read, which is kept across restarts.

- **A failed read** keeps the last good one, shows the error on the server and
  its clusters, and is retried after 60 seconds at the earliest. A zone the
  server does not have is an error too.
- **New hosts:** their SSH host keys are collected and wait for confirmation
  ([Host keys](hypervisors.md#host-keys)). A host whose name is unsafe to hand
  to `ssh`, or that has no IP with `address: ip`, is listed with the reason and
  never contacted.
- **Restore pools** are the zone's primary storage reaching the host: RBD,
  NFS, Filesystem and SharedMountPoint. CloudStack's pool id is the libvirt
  pool's name on the host.

## Host requirements

Each KVM host needs what [Hypervisors](hypervisors.md#what-each-hypervisor-needs)
lists. In addition, **the name `virsh hostname` reports must resolve on the
backup server**, also with `address: ip`: virtnbdbackup opens its own SSH
session to that name. With `address: ip`, add that name's checked key to the
trust store yourself. SSH stays required with `qemu+tls://`.

**Libvirt and NBD over TLS** use CloudStack's CA. For
`uri: "qemu+tls://root@{fqdn}/system"` (port 16514), on each host:

```bash
[ -e /etc/pki/qemu ] || ln -s libvirt-vnc /etc/pki/qemu   # the agent's host certificate
grep -qx 'LIBVIRTD_ARGS="--listen"' /etc/default/libvirtd \
  || echo 'LIBVIRTD_ARGS="--listen"' >> /etc/default/libvirtd
systemctl restart libvirtd
```

Ubuntu's libvirtd unit ignores the agent's `libvirtd_opts='-l'`: without
`LIBVIRTD_ARGS` nothing listens on 16514. The agent restarts with libvirtd;
wait until CloudStack shows the host `Up` before acting on its VMs. The link
keeps `/etc/pki/qemu` on the certificate CloudStack renews, which also serves
NBD with `nbd_tls` ([Encryption](networking.md#encryption)).

Issue nc-backup's client certificate for a CSR, so its key stays on the
backup server:

```bash
openssl req -new -newkey rsa:3072 -nodes -subj /CN=nc-backup \
  -keyout clientkey.pem -out csr.pem
```

Send `csr.pem`, as PEM, in the `csr` parameter of CloudStack's
`issueCertificate` API call, as a root admin (`duration` sets the days). The
call is asynchronous: its job result holds `certificates.certificate` and
`certificates.cacertificates`. Save them as `clientcert.pem` and `cacert.pem`.
Put the three files, mode 0600, in `<root>/api/qemu-tls/`
(`../volumes/api/qemu-tls/` on a Docker host). The hosts accept any
certificate of CloudStack's CA.

## Restoring into a zone

A zone takes these modes and `files_only`; `define` is refused. The disks are
written as for `files_only`, then handed to CloudStack:

| Mode | In CloudStack |
|---|---|
| `volumes` | Each disk becomes a volume `<vm>-restored-<YYYYmmdd-HHMMSS>-<dev>`, owned by the VM's account or project |
| `replace` | The volumes are attached to the VM in place of its own, by device (`vda` 0, `vdb` 1, …). The VM must be `Stopped`. Its own volumes stay, detached; a swap that fails puts them back |
| `new_vm` | A VM `<vm>-restored-<YYYYmmdd-HHMMSS>` is deployed like the original and gets the volumes in place of the empty disks it was deployed with. It is started only with `start`. Takes every disk; needs `vda` |

- **`cloudstack.json`**, saved in the chain with each backup, describes the
  VM: zone, offering, template, NICs (network, IP, MAC), security groups,
  owner, boot type and a custom offering's CPU and memory. `new_vm` uses it
  when CloudStack no longer has the VM. A backup does not fail without it; the
  job log says so.
- **Choices** (the web UI's restore steps, or [`nbctl restore`](cli.md#restore)):
  `name`; `owner`, a domain and account or a project (`volumes`, `new_vm`);
  `offering`, `template` and per NIC a `network`, an `ip` and whether to keep
  the MAC (`new_vm`). Each defaults to the original. Another owner gets its
  own security groups and SSH key pairs. A custom offering is accepted only as
  the VM's own.
- **Checked before any disk is written:** the VM (or its saved description),
  that each target pool is an `Up` pool of the zone, the owner, offering,
  template and networks, an IP within its network, no IP or MAC the VM still
  holds there, and for a UEFI VM a host of the zone that can start one.
- **A VM CloudStack does not describe** (from a KVM cluster, or without
  `cloudstack.json`) restores as `volumes`, or as `new_vm` with an owner,
  offering, template and a network per NIC. **Another zone** of the same
  server takes a network per NIC and a template available there.
- CloudStack imports no volume under 1 GiB, and deploys a VM only while its
  template exists.
- **A hand-over that fails** keeps the restored disks and the volumes imported
  so far, named in the job's error. nc-backup stops and deletes no VM, and starts
  only a new one it was asked to.

See [Restore](restore.md) for restores in general.
