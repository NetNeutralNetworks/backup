# nc-backup gateway

The gateway (`nc_backup.gateway`) serves the web UI and reverse-proxies to
one or more backup APIs. It runs as its own process (`nc-backup
serve-gateway`) with its own config file, `<root>/gateway/config.yaml`.

Operator documentation: [Web UI and sign-in](../../../docs/web-ui.md),
[Certificates](../../../docs/certificates.md).

## How it works

The backup API speaks only HTTPS with mandatory mTLS, and a browser cannot
present a client certificate. The gateway:

- serves the static web UI (`static/`);
- authenticates users (local accounts or OIDC) and keeps their sessions in
  its SQLite store;
- forwards `/s/{server}/api/*` and `/s/{server}/health` to each enrolled
  backend with that server's `gateway` client certificate, adding a signed
  Ed25519 assertion that carries the user and role, and streams SSE through;
- mirrors the backends' read models into a disposable fleet cache for the
  all-servers views (`/fleet/*`).

Certificates and secrets stay on the host.

## Static UI layout

The SPA is native ES modules under `static/js/`, with no build step.
`index.html` loads `js/main.js` (routing, theme, auth, boot); each view lives
in its own module (`dashboard.js`, `vms.js`, `jobs.js`, …) over shared
plumbing (`core.js` helpers and API, `charts.js` ECharts, `components.js`
dialogs and the cron editor, `live.js` SSE). Shared mutable state lives in
`state.js`: imported bindings are read-only, so cross-module writes go
through its setters.

The gateway serves `index.html` with its files under `/static/<stamp>/` and a
`modulepreload` link per module. The stamp is taken from the files' names,
sizes and change times on every page load, and a file under it is
`immutable`: a browser fetches each once per change. The page itself is
`Cache-Control: no-cache` and revalidates by ETag. The vendored ECharts stays
a classic script; modules use the `echarts` global.

The Config and Fleet settings forms are generated from the pydantic models:
the gateway serves `AppConfig`'s JSON schema at `/ui/schema`.

## Run

```sh
nc-backup serve-gateway --config-file /etc/ncubed/nc-backup/gateway/config.yaml
```

`--host`/`--port` override the listener.
