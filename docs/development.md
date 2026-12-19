# Development

```bash
python -m venv .venv && .venv/bin/pip install -e .[dev]
.venv/bin/python -m pytest
.venv/bin/ruff format && .venv/bin/ruff check
```

The tests stub `virtnbdbackup`, `virtnbdrestore` and libvirt discovery; no
hypervisor is needed.

- [SPEC.md](../SPEC.md): the full specification.
- [ARCHITECTURE.md](../ARCHITECTURE.md): design decisions and their reasons.
- [src/nc_backup/gateway/README.md](../src/nc_backup/gateway/README.md): how
  the gateway and the web UI are built.
- API reference: [backup API](openapi.api.yaml),
  [gateway](openapi.gateway.yaml).

Run the services from the checkout:

```bash
nc-backup serve-api --config-file /etc/ncubed/nc-backup/api/config.yaml
nc-backup serve-gateway --config-file /etc/ncubed/nc-backup/gateway/config.yaml
```

`NC_BACKUP_ROOT` and `NC_BACKUP_STATE_DIR` move the config tree and the state
to a scratch directory. For the web UI without signing in, set
`auth.mode: none` in the gateway config; it then serves only loopback clients.
