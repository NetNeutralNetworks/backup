"""Small API client CLI (`nbctl <cmd>`).

Built in lockstep with the API: every endpoint gets a matching command here in
the same slice. Defaults to a concise, pretty-printed summary; two global flags
expose the wire:

  -v / --verbose  print the underlying API call (method, URL, redacted request
                  headers, body) and the response status + timing, to stderr.
  --raw           print the raw response body verbatim to stdout (composable
                  with -v).

Single transport — **HTTPS with mTLS**:
  * `--url` (default https://localhost:8443).
  * Client identity: `--cert`/`--key`. If omitted, the admin bundle in the
    PKI dir is auto-loaded (local admin convenience).
  * Server trust: `--cacert` (default: cacert.pem in the TLS dir);
    `--server-cert PATH` pins a specific server cert; `--insecure` skips server
    verification entirely (MITM risk — mTLS still authenticates the client).
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import ssl
import sys
import time
from typing import Any
from urllib.parse import quote

# httpx v2, published on PyPI as the `httpx2` package (same API); Starlette's
# TestClient uses it too, which clears its httpx-1 deprecation warning.
import httpx2 as httpx
import yaml

from .. import config  # from config (not pki) → no cryptography import
from ..config import SERVER_LEAF_DAYS

DEFAULT_URL = "https://localhost:8443"


def _client_identity(args: argparse.Namespace) -> tuple[str, str] | None:
    """(cert, key): explicit flags, else the local admin bundle.

    The admin bundle: cert/key live in the private PKI dir; the CA cert is the
    public one in the server-facing tls dir.
    """
    if args.cert:
        return args.cert, (args.key or args.cert)
    admin_cert = config.pki_dir() / "admin.pem"
    admin_key = config.pki_dir() / "admin.key"
    if admin_cert.is_file() and admin_key.is_file():
        return str(admin_cert), str(admin_key)
    return None


def _ssl_context(args: argparse.Namespace) -> ssl.SSLContext:
    """Build the client SSL context (client cert + server-trust policy)."""
    if args.insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif args.server_cert:
        # Pin: trust exactly this server cert, skip hostname matching.
        ctx = ssl.create_default_context(cafile=args.server_cert)
        ctx.check_hostname = False
    else:
        server_ca = config.ca_cert()
        cafile = args.cacert or (str(server_ca) if server_ca.is_file() else None)
        if cafile is None:
            # Fail closed: falling back to the system trust store would accept
            # any publicly-trusted cert for this hostname. The server cert
            # chains to a private CA, so an absent CA means we cannot verify
            # it at all.
            raise SystemExit(
                f"error: no CA certificate to verify the server with "
                f"({server_ca} not found); pass --cacert, --server-cert, or "
                f"--insecure"
            )
        ctx = ssl.create_default_context(cafile=cafile)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    identity = _client_identity(args)
    if identity:
        ctx.load_cert_chain(certfile=identity[0], keyfile=identity[1])
    return ctx


def _base_url(args: argparse.Namespace) -> str:
    return (args.url or DEFAULT_URL).rstrip("/")


def _transport(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Resolve (base_url, httpx.Client kwargs) for the HTTPS/mTLS connection."""
    return _base_url(args), {"verify": _ssl_context(args)}


def _seg(value: str) -> str:
    """HTTP clients normalize dot segments and ASGI decodes escaped slashes."""
    if value in ("", ".", "..") or "/" in value:
        raise SystemExit(f"error: invalid URL path segment {value!r}")
    return quote(value, safe="")


def _api_request(
    args: argparse.Namespace, method: str, path: str, **kwargs: Any
) -> httpx.Response:
    base, client_kwargs = _transport(args)
    url = base + path
    with httpx.Client(timeout=30.0, **client_kwargs) as client:
        request = client.build_request(method, url, **kwargs)
        started = time.monotonic()
        response = client.send(request)
        elapsed_ms = (time.monotonic() - started) * 1000

    if args.verbose:
        print(f"→ {method} {path}  [{_base_url(args)}]", file=sys.stderr)
        if request.content:
            print(f"  body: {_redacted_body(request.content)}", file=sys.stderr)
        print(
            f"← {response.status_code} {response.reason_phrase} ({elapsed_ms:.0f} ms)",
            file=sys.stderr,
        )
    return response


def _redacted_body(content: bytes) -> str:
    """A request body for -v logging, declared secret fields masked — a JSM
    api_key must not end up in shell history captures or CI logs."""
    text = content.decode(errors="replace")
    try:
        data = json.loads(text)
    except ValueError:
        return text
    from ..config import AppConfig, GatewayConfig, secret_field_paths

    names = {
        p.rsplit(".", 1)[-1]
        for cls in (AppConfig, GatewayConfig)
        for p in secret_field_paths(cls)
    }

    def walk(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: ("***" if k in names else walk(v)) for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        return value

    return json.dumps(walk(data), separators=(",", ":"))


def _format_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return str(len(value))  # a count reads better than a dumped list
    if isinstance(value, dict):
        return json.dumps(value, separators=(",", ":"))
    return str(value)


def _render_table(rows: list[dict], columns: list[str] | None = None) -> str:
    """Aligned plain-text table from a list of dicts (no external deps)."""
    if not rows:
        return "(no items)"
    if columns is None:
        # union of keys, preserving first-seen order
        columns = list(dict.fromkeys(k for row in rows for k in row))
    matrix = [[_format_cell(row.get(c)) for c in columns] for row in rows]
    widths = [
        max(len(columns[i]), max((len(r[i]) for r in matrix), default=0))
        for i in range(len(columns))
    ]

    def line(vals: list[str]) -> str:
        return "  ".join(v.ljust(widths[i]) for i, v in enumerate(vals))

    return "\n".join(
        [line(columns), line(["-" * w for w in widths]), *(line(r) for r in matrix)]
    )


def _as_table(args: argparse.Namespace, payload: Any) -> str | None:
    """Table for a list-of-dicts (curated columns if the command set them), or a
    key/value table for a single dict. None → not tabular, caller falls back."""
    columns = getattr(args, "table_columns", None)
    if isinstance(payload, list):
        if payload and not all(isinstance(x, dict) for x in payload):
            return None
        return _render_table(payload, columns)
    if isinstance(payload, dict):
        return _render_table(
            [{"field": k, "value": v} for k, v in payload.items()], ["field", "value"]
        )
    return None


def _emit(args: argparse.Namespace, response: httpx.Response) -> int:
    """Print the response body and return a process exit code."""
    rc = 0 if response.is_success else 1
    if args.raw:
        sys.stdout.write(response.text)
        if not response.text.endswith("\n"):
            sys.stdout.write("\n")
        return rc
    try:
        payload = response.json()
    except ValueError:
        print(response.text)
        return rc
    if getattr(args, "no_commands", False) and isinstance(payload, dict):
        payload.pop("commands", None)
    # Collection responses are enveloped ({"jobs": [...], ...}); list commands
    # declare `unwrap` so tables and JSON print the rows themselves.
    unwrap = getattr(args, "unwrap", None)
    if unwrap and isinstance(payload, dict) and unwrap in payload:
        payload = payload[unwrap]
    if getattr(args, "table", False):
        table = _as_table(args, payload)
        if table is not None:
            print(table)
            return rc
    print(json.dumps(payload, indent=2, sort_keys=True))
    return rc


def _service_config(args: argparse.Namespace):
    """The service config if the file exists, else defaults (pki commands)."""
    from ..config import ApiServiceConfig, load_api_config

    cfg_path = pathlib.Path(args.config)
    return load_api_config(cfg_path) if cfg_path.exists() else ApiServiceConfig()


def _cmd_pki_init(args: argparse.Namespace) -> int:
    """Generate the client CA + admin/gateway/metrics client certs (once)."""
    from . import pki  # lazy: pulls in cryptography only for pki commands

    try:
        resolved = pki.bootstrap()
    except pki.PkiIncompleteError as exc:
        print(exc, file=sys.stderr)
        return 1
    staged = pki.stage_gateway_bundle()
    print(f"client CA + admin + gateway + metrics certs under {resolved.pki_dir}")
    print(
        f"admin bundle: {resolved.admin_cert} , {resolved.admin_key} , "
        f"{resolved.ca_cert}"
    )
    print(
        f"metrics bundle: {resolved.metrics_cert} , {resolved.metrics_key} , "
        f"{resolved.ca_cert}"
    )
    if staged:
        print(f"staged gateway client bundle in {config.gateway_mtls_dir()}")
    else:
        print(
            "gateway client bundle not staged (needs the server CA — run "
            "`nbctl tls init`, then re-run this command)"
        )
    print(
        "(the CA key was not written to disk — nothing can issue further client "
        "certs for this host. To replace them, clear the PKI, re-run this "
        "command, then re-enroll gateways. The server cert is separate: "
        "`nbctl tls init`.)"
    )
    return 0


def _cmd_pki_export_gateway(args: argparse.Namespace) -> int:
    """Package this host's URL + CA + gateway bundle as one enrollment string."""
    from . import enroll, pki  # lazy: pulls in cryptography only for pki commands

    service = _service_config(args)
    try:
        payload = enroll.build(
            port=service.backup_server.config.api.port,
            configured_names=service.tls.server_names,
            url=args.url_advertise,
            server_id=args.id,
            label=args.label,
        )
    except (enroll.EnrollmentError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    token = enroll.encode(payload)
    if args.stdout:
        print(
            "warning: this string contains a private key — treat it as a credential",
            file=sys.stderr,
        )
        print(token)
    else:
        out = pathlib.Path(args.out or f"{payload.id}-enrollment.txt")
        pki.write_private(out, token + "\n", 0o600)
        print(f"wrote {out} (0600) for {payload.url}")
        print("This file contains a private key. Move it over ssh/scp, then run:")
        print(f"  nbctl gateway servers add @{out.name}")
    return 0


def _read_token(source: str) -> str:
    """An enrollment string given inline, as @file, or as - for stdin."""
    if source == "-":
        return sys.stdin.read()
    if source.startswith("@"):
        return pathlib.Path(source[1:]).read_text(encoding="utf-8")
    return source


def _gateway_config_path(args: argparse.Namespace) -> pathlib.Path:
    """The gateway config to edit, refusing a path whose directory doesn't exist.

    The default location's directory is created on demand (a fresh gateway host has
    no config yet), but an explicit --gateway-config must already have one — a typo
    would otherwise silently create a config file nothing ever reads.
    """
    path = pathlib.Path(args.gateway_config)
    if path == config.gateway_config_path() or path.parent.is_dir():
        return path
    raise SystemExit(f"error: no such directory: {path.parent}")


def _cmd_gateway_add(args: argparse.Namespace) -> int:
    """Add a backup server to the gateway config from an enrollment string."""
    from . import enroll  # lazy: pulls in cryptography

    path = _gateway_config_path(args)
    try:
        payload = enroll.decode(_read_token(args.token))
        if args.id:
            payload.id = args.id.lower()
        if args.label:
            payload.label = args.label
        if args.url_advertise:
            payload.url = args.url_advertise
        entry = enroll.install(payload, path, force=args.force)
    except (enroll.EnrollmentError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"added {entry.id} ({entry.label}) → {entry.url}")
    print(f"  bundle: {config.server_bundle(entry.id).cert.parent}")
    print(f"  config: {path}")
    # A failed probe is a warning, not a rollback: the server is configured either
    # way, so the restart hint still stands and only the exit code carries it.
    reachable = _verify_backend(entry) if args.verify else True
    print("restart serve-gateway to activate it")
    return 0 if reachable else 1


def _verify_backend(entry: Any) -> bool:
    """Probe /health over the newly written bundle.

    Checks what this bundle alone can prove: the URL resolves, the backend's cert
    verifies against the enrolled CA, and the backend accepts our client cert. A
    403 is the *expected* answer — the gateway identity is only authorized when it
    carries a per-user assertion, which just the running gateway mints. So any HTTP
    reply means the enrollment is sound; only a transport failure is a problem.
    Never blocks the write: a host that is merely down must still enroll.
    """
    bundle = config.server_bundle(entry.id)
    ctx = ssl.create_default_context(cafile=str(bundle.cacert))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    ctx.load_cert_chain(certfile=str(bundle.cert), keyfile=str(bundle.key))
    try:
        with httpx.Client(verify=ctx, timeout=10.0) as client:
            response = client.get(str(entry.url).rstrip("/") + "/health")
    except (httpx.HTTPError, ssl.SSLError, OSError) as exc:
        sys.stdout.flush()  # keep the warning in order when stdout is piped
        print(f"  verify: could not reach {entry.url}: {exc}", file=sys.stderr)
        return False
    if response.status_code == 403:
        print(
            f"  verify: mTLS accepted by {entry.url} "
            "(403 without a user assertion is expected)"
        )
    else:
        print(f"  verify: HTTP {response.status_code} from {entry.url}")
    return True


def _bundle_ok(server_id: str) -> bool:
    b = config.server_bundle(server_id)
    return all(p.is_file() for p in (b.cert, b.key, b.cacert))


def _cmd_gateway_list(args: argparse.Namespace) -> int:
    from ..config import load_gateway_config

    # A gateway with no config yet lists nothing; a path whose *directory* is wrong
    # is a typo and says so rather than reporting an empty fleet.
    path = _gateway_config_path(args)
    servers = load_gateway_config(path).gateway.servers if path.exists() else []
    rows = [
        {
            "id": s.id,
            "label": s.label,
            "url": str(s.url),
            "bundle": "ok" if _bundle_ok(s.id) else "MISSING",
        }
        for s in servers
    ]
    if args.table:
        print(_render_table(rows, ["id", "label", "url", "bundle"]))
    else:
        print(json.dumps(rows, indent=2, sort_keys=True))
    return 0


def _cmd_tls_init(args: argparse.Namespace) -> int:
    """Generate the server certificate both listeners present."""
    import socket

    from . import ca, pki  # lazy: pulls in cryptography
    from ..config import load_gateway_config

    # Both config files describe the same shared cert, so take the union of
    # their declared names — either file alone is enough. The loads fall back
    # to defaults when a file is absent, without writing one.
    api_names = _service_config(args).tls.server_names
    gateway_names = load_gateway_config(_gateway_config_path(args)).tls.server_names

    try:
        result = pki.bootstrap_tls(
            hostname=socket.gethostname(),
            server_names=[*args.name, *api_names, *gateway_names],
            days=args.days or SERVER_LEAF_DAYS,
            force=args.force,
        )
    except (pki.TlsInitError, ca.CertIssueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not result.created:
        print(f"server certificate already present: {result.cert}")
        print(f"  names:  {', '.join(result.sans)}")
        print(f"  expires {result.not_after:%Y-%m-%d}")
        print("(pass --force to reissue — mints a new CA to trust again)")
        return 0

    print(f"issued {result.cert} (CN={result.common_name})")
    print(f"  key:    {result.key}")
    print(f"  CA:     {result.cacert}")
    print(f"  names:  {', '.join(result.sans)}")
    print(f"  expires {result.not_after:%Y-%m-%d}")
    print(f"Trust {result.cacert} in the browser (or OS store) to avoid a warning;")
    print("reissuing with --force mints a new CA that must be trusted again.")
    print("restart serve-api / serve-gateway to present it")
    return 0


def _cmd_ssh_key_init(args: argparse.Namespace) -> int:
    """Generate the hypervisor login key when there is none."""
    from ..hypervisor import clientkey  # lazy: pulls in cryptography

    ssh_dir = config.qemu_ssh_dir()
    try:
        created = clientkey.ensure(ssh_dir)
        line, fp = clientkey.public_key(ssh_dir) or ("", "")
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"{'generated' if created else 'already present'}: {fp}", file=sys.stderr)
    print(line)
    return 0


def _cmd_ssh_key_show(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/api/v1/ssh-key")
    if args.raw or args.table or not response.is_success:
        return _emit(args, response)
    key = response.json()["public_key"]
    if key is None:
        print("no SSH key: run `nbctl ssh-key init` on the server", file=sys.stderr)
        return 1
    print(key)
    return 0


def _fleet_scope(args: argparse.Namespace, *, required: bool) -> list[Any]:
    """The gateway's configured servers, narrowed by --servers.

    Reads (drift) default to all servers; a write demands an explicit list —
    the same rule the gateway's own fleet endpoint enforces.
    """
    from ..config import load_gateway_config

    path = _gateway_config_path(args)
    servers = load_gateway_config(path).gateway.servers if path.exists() else []
    if not servers:
        raise SystemExit("error: no backup servers are enrolled on this gateway")
    if not args.servers:
        if required:
            raise SystemExit("error: a fleet write requires an explicit --servers list")
        return list(servers)
    by_id = {s.id: s for s in servers}
    requested = [p for v in args.servers for p in v.split(",") if p]
    unknown = sorted({s for s in requested if s not in by_id})
    if unknown:
        raise SystemExit(f"error: unknown server(s): {', '.join(unknown)}")
    return [by_id[s] for s in dict.fromkeys(requested)]


def _fleet_send(servers: list[Any]):
    """(send, close) driving `fleet_config.apply_patch` over the enrollment
    bundles: per-server mTLS client + a locally minted admin assertion (the
    bundle key is the assertion signing key — same trust as the gateway
    process itself). No CLI→gateway HTTP transport exists; this runs on the
    gateway host."""
    import asyncio
    import getpass
    from urllib.parse import urlsplit

    from joserfc.jwk import OKPKey  # lazy: pulls in cryptography

    from ..auth.security import ASSERTION_HEADER, mint_assertion

    try:
        user = getpass.getuser()
    except OSError:
        user = "nbctl"
    clients: dict[str, tuple[httpx.AsyncClient, str]] = {}
    for entry in servers:
        bundle = config.server_bundle(entry.id)
        ctx = ssl.create_default_context(cafile=str(bundle.cacert))
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(certfile=str(bundle.cert), keyfile=str(bundle.key))
        key = OKPKey.import_key(bundle.key.read_bytes())
        host = (urlsplit(str(entry.url)).hostname or "").lower()
        token = mint_assertion(key, user=f"nbctl:{user}", role="admin", server=host)
        client = httpx.AsyncClient(
            base_url=str(entry.url).rstrip("/"), verify=ctx, timeout=30.0
        )
        clients[entry.id] = (client, token)

    async def send(sid: str, method: str, path: str, body: dict | None):
        client, token = clients[sid]
        try:
            resp = await client.request(
                method,
                "/api/v1" + path,
                json=body,
                headers={ASSERTION_HEADER: token},
            )
        except Exception as exc:  # noqa: BLE001 — per-server fail soft
            sent = not isinstance(
                exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
            )
            return None, {"error": str(exc) or type(exc).__name__, "sent": sent}
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        return resp.status_code, payload

    async def close() -> None:
        await asyncio.gather(*(c.aclose() for c, _ in clients.values()))

    return send, close


def _cmd_gateway_config_drift(args: argparse.Namespace) -> int:
    """Fleet config drift: fetch each server's (redacted) config and project
    the allowlisted paths — the CLI twin of `GET /fleet/config`."""
    import asyncio

    from ..gateway import fleet_config

    servers = _fleet_scope(args, required=False)
    send, close = _fleet_send(servers)

    async def fetch() -> tuple[dict, dict]:
        pairs = await asyncio.gather(
            *(send(s.id, "GET", "/config", None) for s in servers)
        )
        results, errors = {}, {}
        for s, (status, payload) in zip(servers, pairs):
            if status == 200 and isinstance(payload, dict):
                results[s.id] = payload
            elif status is None:
                errors[s.id] = payload["error"]
            else:
                errors[s.id] = f"HTTP {status}"
        return results, errors

    try:
        results, errors = asyncio.run(_with_close(fetch(), close))
    except httpx.HTTPError as exc:
        raise SystemExit(f"error: {exc}")
    rows = fleet_config.drift(results)
    if args.table:
        table = [
            {
                "path": r["path"],
                "agree": r["agree"],
                "values": r["common"]
                if r["agree"]
                else json.dumps(r["values"], sort_keys=True),
                "missing": ", ".join(r["missing"]),
            }
            for r in rows
        ]
        print(_render_table(table, ["path", "agree", "values", "missing"]))
        for sid, err in sorted(errors.items()):
            print(f"warning: {sid}: {err}", file=sys.stderr)
    else:
        print(json.dumps({"rows": rows, "errors": errors}, indent=2, sort_keys=True))
    return 0 if not errors else 1


def _cmd_gateway_config_set(args: argparse.Namespace) -> int:
    """Fleet config write over the enrollment bundles — the same
    validate-everywhere / apply-everywhere / verify semantics as the gateway
    endpoint, via the shared `fleet_config.apply_patch`."""
    import asyncio

    from pydantic import ValidationError

    from ..gateway import fleet_config

    try:
        raw = json.loads(_read_token(args.body))
    except ValueError as exc:
        raise SystemExit(f"error: invalid JSON body: {exc}")
    nulls = fleet_config.null_paths(raw)
    if nulls:
        raise SystemExit(
            "error: null is not allowed in a fleet patch "
            f"(it would install the field's default): {', '.join(sorted(nulls))}"
        )
    try:
        patch = fleet_config.FleetConfigPatch.model_validate(raw)
    except ValidationError as exc:
        locs = "; ".join(
            ".".join(str(p) for p in e["loc"]) + ": " + e["msg"]
            for e in exc.errors(include_url=False, include_input=False)
        )
        raise SystemExit(f"error: {locs}")
    masked = fleet_config.masked_secret_paths(patch)
    if masked:
        raise SystemExit(
            "error: refusing the redaction placeholder for secret field(s): "
            f"{', '.join(masked)}; pass the real secret"
        )
    if not patch.model_dump(exclude_unset=True):
        raise SystemExit("error: empty patch")

    servers = _fleet_scope(args, required=True)
    send, close = _fleet_send(servers)
    result = asyncio.run(
        _with_close(
            fleet_config.apply_patch(patch, [s.id for s in servers], send), close
        )
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["outcome"] == "applied" else 1


async def _with_close(coro: Any, close: Any) -> Any:
    try:
        return await coro
    finally:
        await close()


def _cmd_gateway_rm(args: argparse.Namespace) -> int:
    from . import enroll  # lazy: pulls in cryptography

    path = _gateway_config_path(args)
    try:
        entry, removed = enroll.remove(args.id, path)
    except (enroll.EnrollmentError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"removed {entry.id} ({entry.url}) from {path}")
    if removed:
        print(f"  deleted bundle {removed}")
    print("restart serve-gateway to apply")
    return 0


_SIZE_UNITS = {
    "": 1,
    "B": 1,
    "K": 1000,
    "KB": 1000,
    "KIB": 1024,
    "M": 1000**2,
    "MB": 1000**2,
    "MIB": 1024**2,
    "G": 1000**3,
    "GB": 1000**3,
    "GIB": 1024**3,
    "T": 1000**4,
    "TB": 1000**4,
    "TIB": 1024**4,
    "P": 1000**5,
    "PB": 1000**5,
    "PIB": 1024**5,
}
_SIZE_RE = re.compile(r"^\s*([0-9]*\.?[0-9]+)\s*([a-zA-Z]*)\s*$")


def parse_size(text: str) -> int:
    """Parse a human size ("1MB", "2.3GiB", "500K", "1024") into whole bytes.

    Decimal units (KB/MB/GB/…) are powers of 1000 (matching the UI's fmtBytes);
    binary units (KiB/MiB/…) are powers of 1024; a bare number is bytes.
    Raises ValueError on anything unparseable.
    """
    m = _SIZE_RE.match(str(text))
    if not m:
        raise ValueError(f"invalid size: {text!r}")
    value, unit = m.group(1), m.group(2).upper()
    if unit not in _SIZE_UNITS:
        raise ValueError(f"unknown size unit in {text!r}")
    return int(float(value) * _SIZE_UNITS[unit])


def _normalize_sizes(body: Any) -> Any:
    """Convert human-size string fields to bytes before sending (API is bytes-only).

    Currently only the VM `threshold` field; a string like "1MB" becomes an int.
    A value that's already numeric (or null/absent) is left untouched.
    """
    if isinstance(body, dict) and isinstance(body.get("threshold"), str):
        body = {**body, "threshold": parse_size(body["threshold"])}
    return body


def _load_body(args: argparse.Namespace) -> Any:
    """Read a request body from --json, else --file, else stdin (YAML/JSON).

    Raises ValueError with a clean message on unreadable input or a parse error,
    so callers print `Error: ...` and exit non-zero instead of dumping a
    traceback (fails closed — no request is sent).
    """
    if getattr(args, "json", None) is not None:
        try:
            return json.loads(args.json)
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON in --json: {exc}") from exc
    source = getattr(args, "file", None) or "-"
    try:
        raw = (
            sys.stdin.read()
            if source == "-"
            else pathlib.Path(source).read_text(encoding="utf-8")
        )
    except OSError as exc:
        raise ValueError(f"cannot read {source}: {exc}") from exc
    try:
        return yaml.safe_load(raw) or {}
    except yaml.YAMLError as exc:
        raise ValueError(f"invalid YAML/JSON body: {exc}") from exc


def _config_path(section: str | None) -> str:
    return "/api/v1/config" + (f"/{_seg(section)}" if section is not None else "")


def _cmd_config_get(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", _config_path(args.section)))


def _cmd_config_set(args: argparse.Namespace) -> int:
    try:
        data = _load_body(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return _emit(args, _api_request(args, "PUT", _config_path(args.section), json=data))


def _crud(args: argparse.Namespace) -> int:
    """Generic dispatcher for clusters/hypervisors/vms commands.

    `path_template` is formatted with the parsed args (e.g. {cluster}, {uuid});
    POST/PUT read a body from --json/--file/stdin.
    """
    path = re.sub(r"\{(\w+)\}", lambda m: _seg(getattr(args, m[1])), args.path_template)
    if args.method in ("POST", "PUT"):
        try:
            kwargs = {"json": _normalize_sizes(_load_body(args))}
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
    else:
        kwargs = {}
    return _emit(args, _api_request(args, args.method, path, **kwargs))


def _cmd_backup(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {}
    if args.level:
        body["level"] = args.level
    at = getattr(args, "at", None)
    follow = getattr(args, "follow", False)
    later = at is not None  # an empty --at is the server's to refuse
    if follow and (later or len(args.uuid) > 1):  # a one-off: no job to follow yet
        print("--follow takes one VM and no --at", file=sys.stderr)
        return 2
    if later:
        body["run_at"] = at
    if len(args.uuid) > 1:
        body["uuids"] = args.uuid
        path = "/api/v1/schedules/oneoff/batch"
    elif later:
        body["uuid"] = args.uuid[0]
        path = "/api/v1/schedules/oneoff"
    else:
        path = f"/api/v1/vms/{_seg(args.uuid[0])}/backup"
    response = _api_request(args, "POST", path, json=body)
    if response.is_success and follow:
        job_id = response.json()["id"]
        print(f"== backup {job_id} started; following live output ==")
        return _stream_sse(
            args, f"/api/v1/jobs/{_seg(job_id)}/stream", reflect_status=True
        )
    return _emit(args, response)


def _warn_changed_keys(response: httpx.Response) -> None:
    """Loud stderr warning for keys that differ from the trusted one (MITM?)."""
    if not response.is_success:
        return
    try:
        payload = response.json()
    except ValueError:
        return
    if isinstance(payload, dict) and "results" in payload:
        # scan response: results[].pending[]
        entries = [p for r in payload.get("results", []) for p in r.get("pending", [])]
    else:  # pending list response ({"pending": [...]})
        entries = payload.get("pending", []) if isinstance(payload, dict) else []
    for e in entries:
        if isinstance(e, dict) and e.get("status") == "changed":
            print(
                f"WARNING: host key CHANGED for {e.get('host')} ({e.get('key_type')}): "
                f"trusted {e.get('old_fingerprint')}, offered {e.get('fingerprint')} "
                "— possible MITM, confirm only if this change is expected",
                file=sys.stderr,
            )


def _cmd_hostkeys_scan(args: argparse.Namespace) -> int:
    body: dict[str, str] = {}
    if args.cluster:
        body["cluster"] = args.cluster
    if args.hypervisor:
        body["hypervisor"] = args.hypervisor
    response = _api_request(args, "POST", "/api/v1/hostkeys/scan", json=body)
    _warn_changed_keys(response)
    return _emit(args, response)


def _cmd_hostkeys_pending(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/api/v1/hostkeys/pending")
    _warn_changed_keys(response)
    return _emit(args, response)


def _cmd_hostkeys_resolve(args: argparse.Namespace) -> int:
    """Shared confirm/reject dispatcher (`args.action` set by the parser)."""
    given = [bool(args.fingerprints), args.host is not None, args.all]
    if sum(given) != 1:
        print(
            "hostkeys: give exactly one of FINGERPRINT(s), --host or --all",
            file=sys.stderr,
        )
        return 2
    body: dict[str, object]
    if args.fingerprints:
        body = {"fingerprints": args.fingerprints}
    elif args.host is not None:
        body = {"host": args.host}
    else:
        body = {"all": True}
    return _emit(
        args, _api_request(args, "POST", f"/api/v1/hostkeys/{args.action}", json=body)
    )


def _cmd_backups_list(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{_seg(args.uuid)}/backups" if args.uuid else "/api/v1/backups"
    return _emit(args, _api_request(args, "GET", path))


def _cmd_backups_get(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{_seg(args.uuid)}/backups/{_seg(args.rotation)}/{_seg(args.chain)}"
    params = (
        {"repository": args.repository} if getattr(args, "repository", None) else {}
    )
    return _emit(args, _api_request(args, "GET", path, params=params))


def _cmd_backups_rm(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{_seg(args.uuid)}/backups/{_seg(args.rotation)}/{_seg(args.chain)}"
    params = {"force": "true"} if args.force else {}
    if getattr(args, "repository", None):
        params["repository"] = args.repository
    return _emit(args, _api_request(args, "DELETE", path, params=params))


def _cmd_cleanup(args: argparse.Namespace) -> int:
    params = {"force": "true"} if args.force else {}
    return _emit(args, _api_request(args, "POST", "/api/v1/cleanup", params=params))


def _cmd_orphans_prune(args: argparse.Namespace) -> int:
    params = {"force": "true"} if args.force else {}
    if getattr(args, "repository", None):
        params["repository"] = args.repository
    return _emit(
        args,
        _api_request(
            args, "DELETE", f"/api/v1/vms/{_seg(args.uuid)}/backups", params=params
        ),
    )


def _mount_path(args: argparse.Namespace, suffix: str = "") -> str:
    return f"/api/v1/mounts/{_seg(args.id)}{suffix}"


def _cmd_mounts_list(args: argparse.Namespace) -> int:
    params = {"uuid": args.uuid} if args.uuid else {}
    return _emit(args, _api_request(args, "GET", "/api/v1/mounts", params=params))


def _cmd_mounts_open(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "uuid": args.uuid,
        "rotation": args.rotation,
        "chain": args.chain,
    }
    for key in ("point", "disk", "repository"):
        value = getattr(args, key, None)
        if value is not None:
            body[key] = value
    return _emit(args, _api_request(args, "POST", "/api/v1/mounts", json=body))


def _cmd_mounts_get(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", _mount_path(args)))


def _cmd_mounts_ls(args: argparse.Namespace) -> int:
    params = {"path": args.path} if args.path else {}
    return _emit(
        args, _api_request(args, "GET", _mount_path(args, "/ls"), params=params)
    )


_CD_FILENAME_RE = re.compile(r'filename="([^"]+)"')


def _cmd_mounts_download(args: argparse.Namespace) -> int:
    """Stream a download to a local file. Never overwrites an existing file."""
    base, client_kwargs = _transport(args)
    url = base + _mount_path(args, "/download")
    params = [("path", p) for p in args.paths]
    with httpx.Client(timeout=None, **client_kwargs) as client:
        with client.stream("GET", url, params=params) as response:
            if response.status_code != 200:
                body = response.read().decode(errors="replace")
                print(f"Error: {response.status_code} {body}", file=sys.stderr)
                return 1
            match = _CD_FILENAME_RE.search(
                response.headers.get("content-disposition", "")
            )
            # basename only — a server-suggested name must not steer the path
            suggested = pathlib.PurePosixPath(match.group(1)).name if match else None
            out = pathlib.Path(args.output or suggested or "restore.bin")
            try:
                with open(out, "xb") as fh:
                    for chunk in response.iter_bytes():
                        fh.write(chunk)
            except FileExistsError:
                print(
                    f"Error: {out} already exists; use -o to pick another name.",
                    file=sys.stderr,
                )
                return 1
            except OSError as exc:
                print(f"Error: cannot write {out}: {exc}", file=sys.stderr)
                return 1
    print(f"wrote {out} ({out.stat().st_size} bytes)")
    return 0


def _cmd_mounts_stream(args: argparse.Namespace) -> int:
    return _stream_sse(args, _mount_path(args, "/stream"))


def _cmd_mounts_close(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "DELETE", _mount_path(args)))


def _restore_nic(text: str) -> dict[str, Any]:
    """`N[=bridge:NAME|network:NAME][,ip=ADDR][,keep-mac]` as a restore's NIC
    entry. N counts from 1, as the server's messages do."""
    head, *more = text.split(",")
    number, _, to = head.partition("=")
    if not number.isdigit() or int(number) < 1:
        raise argparse.ArgumentTypeError(f"'{text}': a NIC is numbered from 1")
    nic: dict[str, Any] = {"nic": int(number) - 1}
    kind, _, name = to.partition(":")
    if to and (kind not in ("bridge", "network") or not name):
        raise argparse.ArgumentTypeError(f"'{text}': bridge:NAME or network:NAME")
    if to:
        nic[kind] = name
    for item in more:
        if item == "keep-mac":
            nic["keep_mac"] = True
        elif item.startswith("ip=") and item[3:]:
            nic["ip"] = item[3:]
        else:
            raise argparse.ArgumentTypeError(f"'{text}': ip=ADDR or keep-mac")
    return nic


def _disk_pool(text: str) -> tuple[str, str]:
    dev, _, pool = text.partition("=")
    if not dev or not pool:
        raise argparse.ArgumentTypeError(f"'{text}': DEV=POOL")
    return dev, pool


def _restore_where(
    args: argparse.Namespace, on_host: bool
) -> tuple[str | None, str | None]:
    """The cluster and host a restore's lists are asked of: as given, else
    where the VM is."""
    cluster, host = args.target_cluster, args.target
    if not cluster or (on_host and not host):
        loc = _api_request(args, "GET", f"/api/v1/vms/{_seg(args.uuid[0])}/location")
        if loc.is_success:
            info = loc.json()
            cluster, host = (
                cluster or info.get("cluster"),
                host or info.get("hypervisor"),
            )
    return cluster, host


def _restore_list(args: argparse.Namespace, what: str) -> int:
    """Answer `--list WHAT`: the choices a restore to that target has."""
    owner = {
        key: value
        for key in ("domain", "account", "project")
        if (value := getattr(args, key, None))
    }
    if what == "source":
        if not (args.rotation and args.chain):
            print("Error: --list source takes --rotation and --chain.", file=sys.stderr)
            return 2
        path = (
            f"/api/v1/vms/{_seg(args.uuid[0])}/backups/{_seg(args.rotation)}"
            f"/{_seg(args.chain)}/source"
        )
        params = {
            "until": args.until,
            "repository": getattr(args, "repository", None),
            "target_cluster": args.target_cluster,
        }
        params = {k: v for k, v in params.items() if v}
        return _emit(args, _api_request(args, "GET", path, params=params or None))
    on_host = what in ("pools", "rbd-pools", "bridges")
    cluster, host = _restore_where(args, on_host)
    if not cluster or (on_host and not host):
        print(
            "Error: --target-cluster and --target are required to list this.",
            file=sys.stderr,
        )
        return 2
    base = f"/api/v1/clusters/{_seg(cluster)}"
    target = f"/hypervisors/{_seg(host)}" if on_host and host else ""
    path, params = {
        "pools": (f"{target}/pools", None),
        "rbd-pools": (f"{target}/pools", {"kind": "rbd"}),
        "bridges": (f"{target}/networks", None),
        "networks": ("/cloudstack/networks", owner),
        "domains": ("/cloudstack/domains", None),
        "owners": ("/cloudstack/owners", owner),
        "offerings": ("/cloudstack/offerings", None),
        "templates": ("/cloudstack/templates", owner),
    }[what]
    # `owners` answers accounts and projects: printed whole.
    args.unwrap = {"rbd-pools": "pools", "bridges": "networks", "owners": None}.get(
        what, what
    )
    return _emit(args, _api_request(args, "GET", base + path, params=params or None))


def _cmd_restore(args: argparse.Namespace) -> int:
    several = len(args.uuid) > 1
    what = args.list
    if several and (what or args.name or args.check):
        print("--list, --name and --check take one VM", file=sys.stderr)
        return 2
    if what:
        return _restore_list(args, what)
    body: dict[str, Any] = {"mode": args.mode, "redefine": args.redefine}
    if args.start:
        body["start"] = True
    owner = {
        key: value
        for key in ("domain", "account", "project")
        if (value := getattr(args, key, None))
    }
    for key, value in (
        ("pool", args.pool),
        ("pools", dict(args.disk_pools or ())),
        ("rotation", args.rotation),
        ("chain", args.chain),
        ("repository", getattr(args, "repository", None)),
        ("until", args.until),
        ("target_cluster", args.target_cluster),
        ("target_hypervisor", args.target),
        ("disks", args.disks),
        ("name", args.name),
        ("owner", owner),
        ("offering", args.offering),
        ("template", args.template),
        ("nics", args.nics),
    ):
        if value:
            body[key] = value
    if several:  # one restore job per VM
        restores = [{"uuid": uuid, **body} for uuid in args.uuid]
        return _emit(
            args,
            _api_request(
                args, "POST", "/api/v1/restores/batch", json={"restores": restores}
            ),
        )
    path = f"/api/v1/vms/{_seg(args.uuid[0])}/restore"
    if args.check:
        response = _api_request(args, "POST", f"{path}/check", json=body)
        refused = response.is_success and not response.json().get("ok")
        return _emit(args, response) or int(refused)
    return _emit(args, _api_request(args, "POST", path, json=body))


def _cmd_verify(args: argparse.Namespace) -> int:
    body = {
        k: v
        for k, v in (
            ("rotation", args.rotation),
            ("chain", args.chain),
            ("repository", getattr(args, "repository", None)),
        )
        if v is not None
    }
    response = _api_request(
        args, "POST", f"/api/v1/vms/{_seg(args.uuid)}/verify", json=body
    )
    if getattr(args, "follow", False) and response.is_success:
        job_id = response.json()["id"]
        print(f"== verify {job_id} started; following live output ==")
        return _stream_sse(
            args, f"/api/v1/jobs/{_seg(job_id)}/stream", reflect_status=True
        )
    return _emit(args, response)


def _cmd_storage(args: argparse.Namespace) -> int:
    path = (
        f"/api/v1/vms/{_seg(args.uuid)}/storage"
        if args.uuid is not None
        else "/api/v1/repositories"
    )
    if args.uuid is None:
        args.unwrap = "repositories"
    return _emit(args, _api_request(args, "GET", path))


def _cmd_jobs_list(args: argparse.Namespace) -> int:
    params = {
        k: v
        for k, v in (
            ("status", args.status),
            ("uuid", args.uuid),
            ("kind", args.kind),
            ("limit", args.limit),
        )
        if v is not None
    }
    return _emit(args, _api_request(args, "GET", "/api/v1/jobs", params=params))


def _cmd_jobs_get(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/jobs/{_seg(args.id)}"))


def _cmd_jobs_log(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/jobs/{_seg(args.id)}/log"))


def _cmd_events(args: argparse.Namespace) -> int:
    return _stream_sse(args, "/api/v1/jobs/stream")


def _cmd_audit(args: argparse.Namespace) -> int:
    params = {
        k: v
        for k, v in (
            ("actor", args.actor),
            ("action", args.action),
            ("category", args.category),
            ("since", args.since),
            ("limit", args.limit),
        )
        if v is not None
    }
    return _emit(args, _api_request(args, "GET", "/api/v1/audit", params=params))


def _cmd_jobs_cancel(args: argparse.Namespace) -> int:
    """Cancel each job, queued or running; non-zero if any could not be."""
    rc = 0
    paths = [f"/api/v1/jobs/{_seg(job_id)}/cancel" for job_id in args.ids]
    for path in paths:
        rc |= _emit(args, _api_request(args, "POST", path))
    return rc


# Terminal job states that mean the job did not succeed; a followed stream
# exits non-zero on these so cron/scripts can gate on the exit code.
_FAILURE_STATES = {"failed", "cancelled"}


def _stream_sse(
    args: argparse.Namespace, path: str, *, reflect_status: bool = False
) -> int:
    """Stream an SSE endpoint. With `reflect_status`, the terminal job status
    sets the exit code (non-zero if the job failed or was cancelled)."""
    base, client_kwargs = _transport(args)
    url = base + path
    final_status: str | None = None
    with httpx.Client(timeout=None, **client_kwargs) as client:
        with client.stream("GET", url) as response:
            if response.status_code != 200:
                body = response.read().decode(errors="replace")
                print(f"Error: {response.status_code} {body}", file=sys.stderr)
                return 1
            # On a tty the progress bar is pinned to the bottom line, the way
            # tqdm does it: a log line erases the bar, prints above it, then the
            # bar is redrawn below — so it refreshes in place instead of
            # marching down the screen. Only \r + spaces are used (no escape
            # codes). Off a tty (piped) the bar is dropped for a clean capture.
            tty = sys.stdout.isatty()
            bar = ""  # current bar frame ("" = none shown)
            bar_width = 0  # widest bar drawn, so we can blank the whole line

            def draw_bar() -> None:
                nonlocal bar_width
                bar_width = max(bar_width, len(bar))
                sys.stdout.write("\r" + bar.ljust(bar_width))
                sys.stdout.flush()

            def erase_bar() -> None:
                if tty and bar:
                    sys.stdout.write("\r" + " " * bar_width + "\r")

            def log(text: str) -> None:  # print above the pinned bar, redraw it
                erase_bar()
                print(text)
                if tty and bar:
                    draw_bar()  # redraw the bar below the new line

            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line.removeprefix("data:").strip())
                etype = event.get("type")
                if etype == "progress":  # tqdm frame: {type, data: str}
                    if tty:
                        bar = event["data"]
                        draw_bar()
                    # off a tty: dropped
                elif etype == "command":  # {type, data: {phase, argv}}
                    if getattr(args, "no_commands", False):
                        continue
                    cmd = event["data"]
                    log(f"$ [{cmd['phase']}] " + " ".join(cmd["argv"]))
                elif etype == "status":  # job reached a terminal state
                    erase_bar()
                    bar = ""  # retire the bar; the status line ends the output
                    final_status = event["data"]
                    print(f"== {final_status} ==")
                elif "data" in event:  # per-job line: {type, data: str}
                    log(event["data"])
                else:  # global events: {type, job}
                    log(json.dumps(event))
            if tty and bar:
                print()  # terminate a still-running bar (stream ended early)
    if reflect_status and final_status in _FAILURE_STATES:
        return 1
    return 0


def _cmd_jobs_stream(args: argparse.Namespace) -> int:
    return _stream_sse(
        args, f"/api/v1/jobs/{_seg(args.id)}/stream", reflect_status=True
    )


def build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog or "nbctl", description="Talk to the nc-backup API."
    )
    parser.add_argument("--url", help=f"HTTPS base URL (default: {DEFAULT_URL})")
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="print the API call + response status",
    )
    parser.add_argument(
        "--raw", action="store_true", help="print the raw response body verbatim"
    )
    parser.add_argument(
        "-t",
        "--table",
        action="store_true",
        help="render list results as an aligned table instead of JSON",
    )
    parser.add_argument(
        "--no-commands",
        action="store_true",
        help="hide the executed commands shown by default in job detail/stream",
    )
    # The API config file the `pki`/`tls` commands read (tls + backup_server).
    parser.add_argument(
        "--config",
        default=str(config.api_config_path()),
        help="API config file for pki/tls commands "
        f"(default: {config.api_config_path()})",
    )
    # Client-certificate identity (mTLS). Explicit flags override the admin bundle.
    parser.add_argument(
        "--cert", help="client certificate (PEM); default: the local admin cert"
    )
    parser.add_argument(
        "--key", help="client private key (PEM), if separate from --cert"
    )
    # Server-trust policy.
    parser.add_argument("--cacert", help="CA bundle that signed the server certificate")
    parser.add_argument("--server-cert", help="pin this exact server certificate (PEM)")
    parser.add_argument(
        "--insecure", action="store_true", help="skip server-certificate verification"
    )

    subparsers = parser.add_subparsers(dest="command", required=True)
    _add_service_commands(subparsers)
    _add_tls_commands(subparsers)
    _add_pki_commands(subparsers)
    _add_gateway_commands(subparsers)
    _add_inventory_commands(subparsers)
    _add_backup_commands(subparsers)
    _add_job_commands(subparsers)
    _add_catalog_commands(subparsers)
    _add_restore_commands(subparsers)
    return parser


def _add_service_commands(subparsers: Any) -> None:
    """Liveness, status and the `config` get/set group."""
    health = subparsers.add_parser("health", help="check service liveness")
    health.set_defaults(func=_crud, method="GET", path_template="/health")
    status = subparsers.add_parser("status", help="show service status")
    status.set_defaults(func=_crud, method="GET", path_template="/api/v1/status")

    config_p = subparsers.add_parser("config", help="get/replace configuration")
    config_sub = config_p.add_subparsers(dest="config_command", required=True)

    section_help = "config section (e.g. system, backup, runner, notifications, api, scheduler, clusters); omit for the whole config"
    config_get = config_sub.add_parser(
        "get", help="fetch config, or one section (secrets redacted)"
    )
    config_get.add_argument("section", nargs="?", help=section_help)
    config_get.set_defaults(func=_cmd_config_get)

    config_set = config_sub.add_parser(
        "set", help="replace config, or one section (full write)"
    )
    config_set.add_argument("section", nargs="?", help=section_help)
    _add_body_args(config_set)
    config_set.set_defaults(func=_cmd_config_set)


def _add_pki_commands(subparsers: Any) -> None:
    """`pki init` and `pki export-gateway`."""
    pki_p = subparsers.add_parser(
        "pki", help="client-cert PKI: generate the client CA + the fixed client certs"
    )
    pki_sub = pki_p.add_subparsers(dest="pki_command", required=True)
    pki_init = pki_sub.add_parser(
        "init",
        help="generate the client CA + admin/gateway/metrics client certs into the "
        "default locations (idempotent; never overwrites existing certs)",
    )
    pki_init.set_defaults(func=_cmd_pki_init)

    pki_export = pki_sub.add_parser(
        "export-gateway",
        help="package this server's URL + CA + gateway client bundle as one "
        "enrollment string for 'nbctl gateway servers add'",
    )
    # dest avoids the global --url (the API base URL); this one is advertised to
    # the gateway, and defaults to tls.server_names[0] or the server cert's CN.
    pki_export.add_argument(
        "--url",
        dest="url_advertise",
        help="URL the gateway should reach this server at (default: "
        "https://<tls.server_names[0]>:<api.port>)",
    )
    pki_export.add_argument("--id", help="server id on the gateway (default: the host)")
    pki_export.add_argument("--label", help="label shown in the UI (default: the host)")
    pki_export.add_argument(
        "--out", help="output file (default: ./<id>-enrollment.txt, written 0600)"
    )
    pki_export.add_argument(
        "--stdout",
        action="store_true",
        help="print the string instead of writing a file (it holds a private key)",
    )
    pki_export.set_defaults(func=_cmd_pki_export_gateway)


def _add_gateway_commands(subparsers: Any) -> None:
    """`gateway servers` (this gateway's own state)."""
    gateway_p = subparsers.add_parser(
        "gateway", help="manage this gateway's local state: its backup servers"
    )
    gateway_p.add_argument(
        "--gateway-config",
        default=str(config.gateway_config_path()),
        help=f"gateway config file (default: {config.gateway_config_path()})",
    )
    gateway_sub = gateway_p.add_subparsers(dest="gateway_command", required=True)

    servers_p = gateway_sub.add_parser(
        "servers", help="the backup servers this gateway proxies"
    )
    servers_sub = servers_p.add_subparsers(dest="servers_command", required=True)

    gw_add = servers_sub.add_parser(
        "add", help="add a backup server from an enrollment string"
    )
    gw_add.add_argument(
        "token", help="the enrollment string, @FILE to read one, or - for stdin"
    )
    gw_add.add_argument("--id", help="override the server id")
    gw_add.add_argument("--label", help="override the UI label")
    gw_add.add_argument("--url", dest="url_advertise", help="override the backend URL")
    gw_add.add_argument(
        "--force",
        action="store_true",
        help="allow a server whose CA is already trusted (two servers sharing a CA)",
    )
    gw_add.add_argument(
        "--verify", action="store_true", help="probe /health over the new bundle"
    )
    gw_add.set_defaults(func=_cmd_gateway_add)

    gw_list = servers_sub.add_parser("list", help="list configured backup servers")
    gw_list.set_defaults(func=_cmd_gateway_list)

    gw_rm = servers_sub.add_parser(
        "rm", help="remove a backup server and its enrollment bundle"
    )
    gw_rm.add_argument("id", help="server id to remove")
    gw_rm.set_defaults(func=_cmd_gateway_rm)

    config_p = gateway_sub.add_parser(
        "config",
        help="fleet-wide settings across the enrolled backup servers "
        "(runs on the gateway host, over the enrollment bundles)",
    )
    config_sub = config_p.add_subparsers(dest="config_command", required=True)

    gw_drift = config_sub.add_parser(
        "drift", help="compare the allowlisted settings across servers"
    )
    gw_drift.add_argument(
        "--servers",
        action="append",
        default=[],
        help="restrict to these server ids (comma-separated or repeated); default: all",
    )
    gw_drift.set_defaults(func=_cmd_gateway_config_drift)  # -t/--table applies

    gw_set = config_sub.add_parser(
        "set",
        help="apply one settings patch to every listed server "
        "(validate everywhere first; any failure aborts all)",
    )
    gw_set.add_argument(
        "body", help="JSON merge-patch body, @FILE to read one, or - for stdin"
    )
    gw_set.add_argument(
        "--servers",
        action="append",
        default=[],
        required=True,
        help="explicit server ids to write to (comma-separated or repeated)",
    )
    gw_set.set_defaults(func=_cmd_gateway_config_set)


def _add_tls_commands(subparsers: Any) -> None:
    """`tls init` — the server certificate both listeners present."""
    tls_p = subparsers.add_parser(
        "tls", help="server TLS: generate the certificate both listeners present"
    )
    tls_sub = tls_p.add_subparsers(dest="tls_command", required=True)
    tls_init = tls_sub.add_parser(
        "init",
        help="generate the server certificate from a throwaway CA, at the fixed "
        "tls paths (idempotent; never overwrites without --force)",
    )
    tls_init.add_argument(
        "--name",
        action="append",
        default=[],
        metavar="FQDN",
        help="a name clients reach this host by; repeatable. Added to "
        "tls.server_names from the config files; the first becomes the CN",
    )
    tls_init.add_argument(
        "--gateway-config",
        default=str(config.gateway_config_path()),
        help=f"gateway config file whose tls.server_names to include "
        f"(default: {config.gateway_config_path()})",
    )
    tls_init.add_argument(
        "--days",
        type=int,
        default=None,
        help=f"certificate lifetime in days (default: {SERVER_LEAF_DAYS}, matching "
        "the CA; pass 397 for a gateway browsers reach directly — Safari and "
        "Chrome reject server certs valid beyond 398 days)",
    )
    tls_init.add_argument(
        "--force",
        action="store_true",
        help="replace an existing certificate (mints a new CA to trust)",
    )
    tls_init.set_defaults(func=_cmd_tls_init)

    key_p = subparsers.add_parser(
        "ssh-key", help="the SSH key this server logs in to hypervisors with"
    )
    key_sub = key_p.add_subparsers(dest="ssh_key_command", required=True)
    key_sub.add_parser(
        "init",
        help=f"generate {config.qemu_ssh_dir()}/id_ed25519 when no key is there "
        "(idempotent; never overwrites) and print its public key",
    ).set_defaults(func=_cmd_ssh_key_init)
    key_sub.add_parser(
        "show", help="print the public key to add to the hypervisors' authorized_keys"
    ).set_defaults(func=_cmd_ssh_key_show)


def _add_inventory_commands(subparsers: Any) -> None:
    """Clusters / hypervisors / VMs CRUD, and repositories."""
    _add_crud_group(
        subparsers,
        name="clusters",
        help="manage clusters",
        base="/api/v1/clusters",
        key="name",
        parents=[],
        list_columns=["name", "hypervisors", "vms"],
    )
    _add_crud_group(
        subparsers,
        name="hypervisors",
        help="manage hypervisors in a cluster",
        base="/api/v1/clusters/{cluster}/hypervisors",
        key="name",
        parents=["cluster"],
        list_columns=["name", "fqdn", "uri", "nbd_ip", "nbd_tls"],
    )
    _add_crud_group(
        subparsers,
        name="vms",
        help="manage VMs in a cluster",
        base="/api/v1/clusters/{cluster}/vms",
        key="uuid",
        parents=["cluster"],
        list_columns=["uuid", "name", "type", "schedule", "rotation", "repository"],
    )

    repositories = subparsers.add_parser(
        "repositories", help="list configured backup repositories"
    )
    repositories.set_defaults(
        func=_crud,
        method="GET",
        path_template="/api/v1/repositories",
        table_columns=["name", "dir", "default", "max_concurrent"],
        unwrap="repositories",
    )


def _add_backup_commands(subparsers: Any) -> None:
    """Running backups, VM discovery and SSH host-key trust."""
    backup = subparsers.add_parser(
        "backup", help="back up VMs now, or schedule them with --at"
    )
    backup.add_argument("uuid", nargs="+", help="VM uuid (several: one batch)")
    backup.add_argument(
        "--level",
        choices=["auto", "full", "inc", "diff", "copy"],
        help="override the VM's default backup level",
    )
    backup.add_argument(
        "--at",
        metavar="ISO8601",
        help="schedule for a future time (e.g. 2026-08-01T02:00); default runs now",
    )
    backup.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="stream the job's live output (one VM, without --at)",
    )
    backup.set_defaults(func=_cmd_backup)

    locate = subparsers.add_parser(
        "locate", help="find which hypervisor currently defines a VM"
    )
    locate.add_argument("uuid", help="VM uuid")
    locate.set_defaults(
        func=_crud, method="GET", path_template="/api/v1/vms/{uuid}/location"
    )

    domains = subparsers.add_parser(
        "domains", help="discover all libvirt domains on a cluster's hypervisors"
    )
    domains.add_argument("cluster", help="cluster name")
    domains.set_defaults(
        func=_crud, method="GET", path_template="/api/v1/clusters/{cluster}/discover"
    )

    hostkeys = subparsers.add_parser(
        "hostkeys", help="SSH host-key trust for hypervisors (scan → confirm)"
    )
    hk_sub = hostkeys.add_subparsers(dest="op", required=True)
    hk_scan = hk_sub.add_parser(
        "scan", help="collect hypervisor host keys for review (trusts nothing)"
    )
    hk_scan.add_argument("--cluster", help="limit to one cluster")
    hk_scan.add_argument(
        "--hypervisor", help="limit to one hypervisor (requires --cluster)"
    )
    hk_scan.set_defaults(func=_cmd_hostkeys_scan)
    hk_list = hk_sub.add_parser("list", help="keys currently trusted (known_hosts)")
    hk_list.set_defaults(
        func=_crud,
        method="GET",
        path_template="/api/v1/hostkeys",
        table_columns=["host", "key_type", "fingerprint"],
        unwrap="hostkeys",
    )
    hk_pending = hk_sub.add_parser("pending", help="scanned keys awaiting confirmation")
    hk_pending.set_defaults(
        func=_cmd_hostkeys_pending,
        unwrap="pending",
        table_columns=[
            "host",
            "key_type",
            "fingerprint",
            "status",
            "hypervisor",
            "scanned_at",
        ],
    )
    for op, helptext in (
        ("confirm", "trust pending keys — writes known_hosts (admin cert required)"),
        ("reject", "drop pending keys without trusting them (admin cert required)"),
    ):
        p = hk_sub.add_parser(op, help=helptext)
        p.add_argument(
            "fingerprints",
            nargs="*",
            metavar="FINGERPRINT",
            help="SHA256:... fingerprints as shown by 'hostkeys pending'",
        )
        p.add_argument("--host", help="select every pending key of this host")
        p.add_argument("--all", action="store_true", help="select all pending keys")
        p.set_defaults(func=_cmd_hostkeys_resolve, action=op)


def _add_job_commands(subparsers: Any) -> None:
    """Job history, the global event stream and the audit log."""
    jobs = subparsers.add_parser("jobs", help="inspect backup/restore jobs + history")
    jobs_sub = jobs.add_subparsers(dest="op", required=True)
    jobs_list = jobs_sub.add_parser("list", help="job history (newest first)")
    jobs_list.add_argument("--status")
    jobs_list.add_argument("--uuid", help="filter by VM uuid")
    jobs_list.add_argument("--kind", help="backup | restore | verify | mount")
    jobs_list.add_argument("--limit", type=int)
    jobs_list.set_defaults(
        func=_cmd_jobs_list,
        unwrap="jobs",
        table_columns=[
            "id",
            "kind",
            "level",
            "engine",
            "status",
            "uuid",
            "started_at",
            "ended_at",
        ],
    )
    for op, fn, helptext in (
        ("get", _cmd_jobs_get, "show one job"),
        ("log", _cmd_jobs_log, "print a job's stored log"),
        ("stream", _cmd_jobs_stream, "follow a job's live output (SSE)"),
    ):
        p = jobs_sub.add_parser(op, help=helptext)
        p.add_argument("id", help="job id")
        p.set_defaults(func=fn)
    p = jobs_sub.add_parser("cancel", help="cancel queued or running jobs")
    p.add_argument("ids", nargs="+", metavar="id", help="job id")
    p.set_defaults(func=_cmd_jobs_cancel)

    events = subparsers.add_parser("events", help="follow global job events (SSE)")
    events.set_defaults(func=_cmd_events)

    audit = subparsers.add_parser(
        "audit", help="audit log: who did which mutating action (needs audit.read)"
    )
    audit.add_argument("--actor", help="filter by acting identity (exact)")
    audit.add_argument("--action", help="filter by action (exact, e.g. config.write)")
    audit.add_argument(
        "--category",
        help="filter by action category (prefix, e.g. config | catalog | hostkey | job)",
    )
    audit.add_argument("--since", help="ISO timestamp lower bound")
    audit.add_argument("--limit", type=int)
    audit.set_defaults(
        func=_cmd_audit,
        table_columns=["ts", "actor", "mechanism", "action", "target", "detail"],
        unwrap="audit",
    )


def _add_catalog_commands(subparsers: Any) -> None:
    """Browsing backups, file-restore mounts, cleanup and orphans."""
    backups = subparsers.add_parser("backups", help="browse/delete a VM's backups")
    b_sub = backups.add_subparsers(dest="op", required=True)
    p = b_sub.add_parser("list", help="list backup chains (all VMs, or one uuid)")
    p.add_argument("uuid", nargs="?", help="limit to one VM (default: every VM)")
    p.set_defaults(
        func=_cmd_backups_list,
        unwrap="backups",
        table_columns=[
            "uuid",
            "repository",
            "rotation",
            "chain",
            "engine",
            "points",
            "size_bytes",
            "modified",
        ],
    )
    p = b_sub.add_parser("get", help="detail of one chain")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--repository", help="disambiguate a chain present in several repos")
    p.set_defaults(func=_cmd_backups_get)
    p = b_sub.add_parser("rm", help="delete a whole chain (requires --force)")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--force", action="store_true")
    p.add_argument("--repository", help="disambiguate a chain present in several repos")
    p.set_defaults(func=_cmd_backups_rm)

    mounts = subparsers.add_parser(
        "mounts", help="file restore: browse a backup chain via a read-only mount"
    )
    m_sub = mounts.add_subparsers(dest="op", required=True)
    p = m_sub.add_parser("list", help="open + recent mounts (all VMs, or one uuid)")
    p.add_argument("uuid", nargs="?", help="limit to one VM")
    p.set_defaults(
        func=_cmd_mounts_list,
        unwrap="mounts",
        table_columns=[
            "id",
            "uuid",
            "rotation",
            "chain",
            "disk",
            "point",
            "status",
            "created_at",
        ],
    )
    p = m_sub.add_parser("open", help="mount a chain read-only for browsing")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--point", help="restore-point checkpoint (default: latest state)")
    p.add_argument("--disk", help="target dev to map (default: the chain's first disk)")
    p.add_argument("--repository", help="disambiguate a chain present in several repos")
    p.set_defaults(func=_cmd_mounts_open)
    p = m_sub.add_parser("get", help="one mount's full record (status + output)")
    p.add_argument("id", help="mount id")
    p.set_defaults(func=_cmd_mounts_get)
    p = m_sub.add_parser("ls", help="list a directory inside the mount")
    p.add_argument("id", help="mount id")
    p.add_argument(
        "path", nargs="?", default="", help="directory relative to the mount root"
    )
    p.set_defaults(
        func=_cmd_mounts_ls,
        unwrap="entries",
        table_columns=["name", "type", "size", "modified", "fstype"],
    )
    p = m_sub.add_parser(
        "download",
        help="download from the mount: one file as-is, anything else as one .tar.gz",
    )
    p.add_argument("id", help="mount id")
    p.add_argument(
        "paths",
        nargs="*",
        metavar="PATH",
        help="files/folders relative to the mount root (default: everything)",
    )
    p.add_argument(
        "-o", "--output", help="output file (default: the server-suggested name)"
    )
    p.set_defaults(func=_cmd_mounts_download)
    p = m_sub.add_parser("stream", help="follow a mount's live output (SSE)")
    p.add_argument("id", help="mount id")
    p.set_defaults(func=_cmd_mounts_stream)
    p = m_sub.add_parser("close", help="unmount and free the device")
    p.add_argument("id", help="mount id")
    p.set_defaults(func=_cmd_mounts_close)

    cleanup = subparsers.add_parser(
        "cleanup", help="apply retention to all VMs (dry run unless --force)"
    )
    cleanup.add_argument(
        "--force", action="store_true", help="actually delete (default: dry run)"
    )
    cleanup.set_defaults(func=_cmd_cleanup)

    orphans = subparsers.add_parser(
        "orphans", help="backups of VMs deleted from config (still restorable)"
    )
    o_sub = orphans.add_subparsers(dest="op", required=True)
    p = o_sub.add_parser("list", help="list orphaned VM backups")
    p.set_defaults(
        func=_crud, method="GET", path_template="/api/v1/orphans", unwrap="orphans"
    )
    p = o_sub.add_parser(
        "prune", help="delete ALL of an orphan's backups (requires --force)"
    )
    p.add_argument("uuid")
    p.add_argument("--force", action="store_true")
    p.add_argument(
        "--repository", help="prune only this repository's copy (default: all)"
    )
    p.set_defaults(func=_cmd_orphans_prune)


def _add_restore_commands(subparsers: Any) -> None:
    """Restore, verify and storage usage."""
    restore = subparsers.add_parser(
        "restore",
        help="restore a VM from a backup chain; several VMs queue one restore each",
    )
    restore.add_argument("uuid", nargs="+")
    restore.add_argument(
        "--pool",
        help="target libvirt storage pool (see --list pools); "
        "images land in <pool>/<uuid>. For a Ceph RBD backup: a libvirt rbd "
        "pool (see --list rbd-pools; default: each disk's original Ceph pool)",
    )
    restore.add_argument(
        "--disk-pool",
        action="append",
        dest="disk_pools",
        type=_disk_pool,
        metavar="DEV=POOL",
        help="the pool of one disk (repeatable); the others go to --pool",
    )
    restore.add_argument(
        "--list",
        choices=[
            "pools",
            "rbd-pools",
            "bridges",
            "networks",
            "domains",
            "owners",
            "offerings",
            "templates",
            "source",
        ],
        help="list what a restore to the target can choose and exit. On a KVM "
        "host: pools, rbd-pools, bridges (and libvirt networks). In a "
        "CloudStack zone: networks and templates (of --domain/--account or "
        "--project), domains, owners (of --domain), offerings. source: the disks, NICs "
        "and CloudStack description saved with --rotation/--chain",
    )
    restore.add_argument("--rotation")
    restore.add_argument("--chain")
    restore.add_argument(
        "--repository", help="source repository (disambiguates a chain in several)"
    )
    restore.add_argument("--until", help="restore up to this checkpoint")
    restore.add_argument(
        "--target-cluster", help="target cluster (default: the VM's own cluster)"
    )
    restore.add_argument("--target", help="target hypervisor (default: current owner)")
    restore.add_argument(
        "--mode",
        choices=["define", "files_only", "new_vm", "volumes", "replace"],
        default="define",
        help="KVM cluster: define | files_only. CloudStack zone: new_vm | "
        "volumes | replace | files_only",
    )
    restore.add_argument(
        "--name", help="the new VM's name (default: <name>-restored-…)"
    )
    restore.add_argument(
        "--nic",
        action="append",
        dest="nics",
        type=_restore_nic,
        metavar="N[=bridge:NAME|network:NAME][,ip=ADDR][,keep-mac]",
        help="a NIC of the new VM, numbered from 1 (repeatable); a NIC not "
        "named is left out. Without a target it stays on what it was on. "
        "network: a libvirt network, or a CloudStack network id; ip: "
        "CloudStack only; keep-mac: its saved MAC address",
    )
    restore.add_argument("--domain", help="CloudStack: the owner's domain id")
    restore.add_argument("--account", help="CloudStack: the owning account")
    restore.add_argument("--project", help="CloudStack: the owning project's id")
    restore.add_argument("--offering", help="CloudStack: compute offering id")
    restore.add_argument(
        "--template",
        help="CloudStack: the template a new VM gets its OS type from (its "
        "disk is not used). With --domain/--account or --project, --offering "
        "and a network for each --nic it makes a new VM of one CloudStack "
        "never had",
    )
    restore.add_argument(
        "--check",
        action="store_true",
        help="check the restore as the job would and start nothing",
    )
    restore.add_argument(
        "--redefine", action="store_true", help="overwrite the original domain"
    )
    restore.add_argument(
        "--start",
        action="store_true",
        help="start the new VM once it has its disks (define without "
        "--redefine, and new_vm)",
    )
    restore.add_argument(
        "--disk",
        action="append",
        dest="disks",
        metavar="DEV",
        help="files-only: restore just this target dev (repeatable; default all)",
    )
    restore.set_defaults(func=_cmd_restore)

    verify = subparsers.add_parser(
        "verify", help="verify a VM's backup chain against its checksums"
    )
    verify.add_argument("uuid")
    verify.add_argument("--rotation")
    verify.add_argument("--chain")
    verify.add_argument(
        "--repository", help="source repository (disambiguates a chain in several)"
    )
    verify.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="stream the verify job's live output after starting it",
    )
    verify.set_defaults(func=_cmd_verify)

    storage = subparsers.add_parser("storage", help="storage usage (volume, or one VM)")
    storage.add_argument("uuid", nargs="?", help="VM uuid; omit for the whole volume")
    storage.set_defaults(func=_cmd_storage)


def _add_body_args(parser: argparse.ArgumentParser) -> None:
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--json", help="inline JSON body")
    source.add_argument("--file", help="YAML/JSON file, or - for stdin (default)")


def _add_crud_group(
    subparsers: Any,
    name: str,
    help: str,
    base: str,
    key: str,
    parents: list[str],
    list_columns: list[str] | None = None,
) -> None:
    """Register a `list/get/add/update/rm` command group.

    `parents` are leading positional args (e.g. ["cluster"]); `key` is the
    resource's own identifier positional (name/uuid). Paths are templated.
    """
    group = subparsers.add_parser(name, help=help)
    ops = group.add_subparsers(dest="op", required=True)

    def _positionals(p: argparse.ArgumentParser, include_key: bool) -> None:
        for parent in parents:
            p.add_argument(parent)
        if include_key:
            p.add_argument(key)

    item_path = base + "/{" + key + "}"

    p = ops.add_parser("list", help=f"list {name}")
    _positionals(p, include_key=False)
    p.set_defaults(
        func=_crud,
        method="GET",
        path_template=base,
        table_columns=list_columns,
        unwrap=name,
    )

    p = ops.add_parser("get", help=f"get one from {name}")
    _positionals(p, include_key=True)
    p.set_defaults(func=_crud, method="GET", path_template=item_path)

    p = ops.add_parser("add", help=f"add to {name}")
    _positionals(p, include_key=False)
    _add_body_args(p)
    p.set_defaults(func=_crud, method="POST", path_template=base)

    p = ops.add_parser("update", help=f"replace one in {name}")
    _positionals(p, include_key=True)
    _add_body_args(p)
    p.set_defaults(func=_crud, method="PUT", path_template=item_path)

    p = ops.add_parser("rm", help=f"delete one from {name}")
    _positionals(p, include_key=True)
    p.set_defaults(func=_crud, method="DELETE", path_template=item_path)


def main(argv: list[str] | None = None) -> int:
    # Standalone tool — the `nbctl` console script or
    # `python -m nc_backup.cli`; always shown as `nbctl` in help/usage.
    parser = build_parser(prog="nbctl")
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except KeyboardInterrupt:
        # Ctrl+C, most commonly while following an SSE stream. Exit quietly with
        # the conventional 128+SIGINT code instead of dumping a traceback.
        print(file=sys.stderr)  # tidy newline after the shell's "^C"
        return 130
    except httpx.ConnectError:
        print(
            f"Error: could not connect to the nc-backup API at {_base_url(args)}.",
            file=sys.stderr,
        )
        print(
            "Is the server running? Start it with: nc-backup serve-api",
            file=sys.stderr,
        )
        return 2
    except httpx.TimeoutException:
        print(f"Error: request to {_base_url(args)} timed out.", file=sys.stderr)
        return 2
    except httpx.RequestError as exc:
        print(f"Error: failed to reach {_base_url(args)}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
