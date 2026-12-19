# NC-Backup

Backup service for KVM/QEMU virtual machines, built around
[virtnbdbackup](https://github.com/abbbi/virtnbdbackup). A long-lived service
owns the schedule and exposes a control-plane **HTTPS API with mandatory
mTLS**, a **CLI client** (`nbctl`) and a **web UI**. YAML is the source of
truth for configuration.

![The nc-backup dashboard across two backup servers](docs/images/dashboard.png)

- VMs belong to a **cluster** (a set of hypervisors), not to a single host, and
  are identified by their **libvirt domain UUID**: backup history and
  checkpoints survive a VM moving between hypervisors.
- Backups are written to **repositories** (named directories). One is the
  default, each caps its concurrent backups, and a VM writes to its assigned
  repository. Browse, restore and retention work across all of them.
- Within a repository, backups are self-contained **chains** (a full plus its
  incrementals) under `{repository.dir}/{uuid}/{rotation}/{chain}/`, browsable,
  restorable and deletable per chain, directly from the filesystem.
- Retention (count- or age-based) runs after each successful backup and never
  deletes the newest restorable chain.
- Failed or cancelled runs are cleaned up on the hypervisor so the next backup
  starts clean; failures are reported to the notifications provider (Jira
  Service Management).

There are two services. The **backup API** (`nc-backup-api`, port 8443) runs
the backups and sits next to the hypervisors. The **gateway**
(`nc-backup-gateway`, port 9443) serves the web UI and reaches one or more
backup APIs over mTLS. They run on one host or on separate hosts.

![One gateway serving two backup servers, each with its own hypervisors](docs/images/install-separate-hosts.svg)

| VM detail | Virtual infrastructure |
|---|---|
| ![VM detail](docs/images/vm-detail.png) | ![Virtual infrastructure](docs/images/virtual-infrastructure.png) |
| **Jobs** | **Metrics** |
| ![Jobs](docs/images/jobs.png) | ![Metrics](docs/images/metrics.png) |

More in [Web UI and sign-in](docs/web-ui.md#pages).

## Documentation

**Install**

- [Quick install: one host](docs/install-single-host.md): the API and the web
  UI together.
- [Quick install: separate hosts](docs/install-separate-hosts.md): backup
  servers near the hypervisors, one web UI elsewhere.

**Set up**

- [Hypervisors](docs/hypervisors.md): SSH access, host keys, firewall.
- [CloudStack](docs/cloudstack.md): zones, the API key's permissions, hosts.
- [Ceph RBD](docs/ceph.md): RBD disks, snapshots, restores.
- [Networking and DNS](docs/networking.md): every connection, its port and
  the names it needs.
- [Certificates](docs/certificates.md): the server certificate, the client
  PKI, browsers.
- [Web UI and sign-in](docs/web-ui.md): local users, OIDC, backup servers, the
  pages.

**Use and operate**

- [Backups](docs/backups.md): backup types, chains, rotation, retention,
  schedules.
- [Restore](docs/restore.md): VMs, disks and files, from the web UI or `nbctl`.
- [CLI](docs/cli.md): `nbctl`, day to day.
- [Configuration](docs/configuration.md): the config files, fixed paths,
  repositories, notifications.
- [Operations](docs/operations.md): updates, backing up nc-backup itself,
  replacing a lost host, logs.
- [Troubleshooting](docs/troubleshooting.md): common failures and their fixes.
- [Manual restore](docs/manual-restore.md): restoring without the service.

**Reference**

- [SPEC.md](SPEC.md): the full specification.
- [ARCHITECTURE.md](ARCHITECTURE.md): design decisions and their reasons.
- API reference: [backup API](docs/openapi.api.yaml),
  [gateway](docs/openapi.gateway.yaml).
- [Development](docs/development.md).
