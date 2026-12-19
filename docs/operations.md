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

To roll back an update, check out the previous version and restore the
archive taken before it:

```bash
git checkout v0.3.0
sudo make restore FILE=nc-backup-20261219-101500.tar.gz CONFIRM=yes
```

`make restore` stops the containers, replaces `../volumes/{tls,api,gateway}`
and the databases, and starts them again.

## Site specifics

Put local changes, such as Traefik labels, other ports, `extra_hosts` or extra
bind mounts, in `compose.override.yaml` next to `compose.yaml`. `make` runs
plain `docker compose`, which merges it, and git does not track it. Apply it
with `sudo make up`.

## Logs and health

- `sudo make logs` follows both services.
- `sudo make ps` shows each container's health. The health checks call
  `/health` on each service.
- The web UI's **Servers** page shows every backup server's status, and the
  **Jobs** page every job's log.
- Failed backups raise alerts in Jira Service Management when `notifications`
  is configured in the API config.
- Prometheus can scrape each backup API; see
  [Networking and DNS](networking.md#prometheus).
