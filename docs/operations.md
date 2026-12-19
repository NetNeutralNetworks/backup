# Operations

nc-backup is managed with `make` from the repository
(`/opt/ncubed/servers/nc-backup/app`). Run it with `sudo`; `make help` lists
the targets. The host's role (`api`, `gateway` or `all`) is saved in
`../env/.env` at install, and every target acts on that role's containers.

| Target | Does |
|---|---|
| `make up` | Build and start, wait until healthy |
| `make restart` | Restart the containers |
| `make stop` / `make down` | Stop; `down` also removes the containers. `../volumes` is kept. |
| `make ps` | Container status |
| `make logs` | Follow the logs; `SERVICE=nc-backup-api` or `nc-backup-gateway` for one |
| `make shell` | A shell in the API container, or `SERVICE=…` |
| `make update` | `git pull`, build, restart |
| `make deploy` | `make backup`, then `make update` |
| `make backup` | Archive configs, certificates and databases |
| `make restore` | Restore such an archive |
| `make version` | The checkout's version |

## Running jobs

A restart ends running backups, restores and file-restore mounts. `restart`,
`update` and `deploy` therefore refuse while the API has any, and say so;
`FORCE=1` restarts anyway. To restart only the gateway, which runs no jobs:

```bash
sudo docker restart nc-backup-gateway
```

## Updates

```bash
sudo make deploy
```

This backs up, pulls the latest commit (fast-forward only, refused with local
changes), builds the image and restarts. On separate hosts, update each one.

## Backing up nc-backup

```bash
sudo make backup
```

writes `../volumes/backups/nc-backup-<date>.tar.gz`: the configs, both
certificate sets, the SSH key and known_hosts, and a consistent copy of the
databases. It is safe while jobs run. **The archive holds private keys**;
copy it off the host and keep it safe. The backups themselves (the
repositories) are not in it.

To roll back an update, restore the archive taken before it, on the version
it came from:

```bash
sudo make restore FILE=nc-backup-20261219-101500.tar.gz REF=v0.3.0 CONFIRM=yes
```

`make restore` refuses while jobs run (`FORCE=1` overrides). It then checks
the archive: plain files only, and the certificates, configuration and
databases this host's role needs. With `REF`, it checks out that version; it refuses with
uncommitted changes in the tree. It then stops the containers and moves the
current `../volumes/{tls,api,gateway}` and databases to
`../volumes/pre-restore-<date>/`. It unpacks the archive, builds the image
from the checkout and starts it. Any failure stops it there; what it moved
is still in `pre-restore-<date>/`. Delete that directory once the restored
version runs well: it holds private keys too.

Without `REF`, the checkout stays as it is. Back on the newest version later:
`git checkout main && sudo make update`.

## Replacing a lost host

With an archive from `make backup` (copied off the host), a replacement host
takes over without changes elsewhere: the archive holds its certificates,
so gateways and browsers trust it, and its SSH key, so hypervisors let it in.

1. Give the new host the old host's name. Update DNS, or the `extra_hosts`
   entries that point at it, if its address changed.
2. For a backup server, attach the backup storage at `/mnt/nc-backup`. The
   repositories are not in the archive; without them, only history and
   configuration come back.
3. Install with the old role and name, e.g.
   `sudo make install ROLE=api FQDN=backup1.example.com`.
4. Copy the archive to `../volumes/backups/` and restore it:
   `sudo make restore FILE=nc-backup-20261219-101500.tar.gz CONFIRM=yes`.
5. Check: `sudo make ps` shows the containers healthy, the gateway's
   **Backup servers** page shows the server reachable, and a backup of one VM
   succeeds.

Without an archive, install afresh and set the host up as new: enroll it in
the gateway again, add its new SSH key to the hypervisors, confirm their host
keys, and add its clusters and VMs. A repository pointed at the old storage
shows the backups on it: under their VMs once those are added again, as
orphaned backups until then. Both can be restored; see [Restore](restore.md).

## Site specifics

Put local changes, such as Traefik labels, other ports, `extra_hosts` or extra
bind mounts, in `compose.override.yaml` next to `compose.yaml`. `make` runs
plain `docker compose`, which merges it, and git does not track it. Apply it
with `sudo make up`.

## Logs and health

- `sudo make logs` follows both services.
- `sudo make ps` shows each container's health. The health checks call
  `/health` on each service.
- The web UI's **Backup servers** page shows every backup server's status, and the
  **Jobs** page every job's log.
- Failed backups raise alerts in Jira Service Management when `notifications`
  is configured in the API config.
- Prometheus can scrape each backup API; see
  [Networking and DNS](networking.md#prometheus).
