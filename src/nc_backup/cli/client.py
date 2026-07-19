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
  * Client identity: `--cert`/`--key`. If omitted, the admin bundle under the
    default TLS dir is auto-loaded (local admin convenience).
  * Server trust: `--cacert` (default: the admin bundle's ca.crt);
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

from ..config import (  # from config (not pki) → no cryptography import
    DEFAULT_CONFIG_PATH,
    DEFAULT_MGMT_MTLS_DIR,
    DEFAULT_PKI_DIR,
    DEFAULT_TLS_DIR,
)

DEFAULT_URL = "https://localhost:8443"
# The admin bundle: cert/key live in the private PKI dir; the CA cert is the
# public one in the server-facing tls dir.
_ADMIN_CERT = DEFAULT_PKI_DIR / "admin.pem"
_ADMIN_KEY = DEFAULT_PKI_DIR / "admin.key"
_ADMIN_CA = DEFAULT_TLS_DIR / "cacert.pem"


def _target(args: argparse.Namespace) -> Any:
    """The backend to talk to, resolved from the unified config (cached on args).

    `--server <id>` selects that management.servers entry (error if unknown);
    otherwise the entry marked `default: true`, else the first. Returns None when
    there's no config/servers — callers then fall back to the admin bundle +
    localhost. Config-load failures are ignored (fall back), except an explicit
    `--server` that can't be resolved.
    """
    if hasattr(args, "_target_cache"):
        return args._target_cache
    target = None
    want = getattr(args, "server", None)
    path = pathlib.Path(getattr(args, "config", None) or DEFAULT_CONFIG_PATH)
    mgmt = None
    try:
        from ..config import load_service_config

        mgmt = load_service_config(path).management if path.exists() else None
    except Exception:
        mgmt = None
    if want:
        servers = mgmt.servers if mgmt is not None else []
        target = next((s for s in servers if s.id == want), None)
        if target is None:
            sys.stderr.write(f"error: no server '{want}' in {path}\n")
            raise SystemExit(2)
    elif mgmt is not None:
        target = mgmt.default_server()  # marked default, else first
    args._target_cache = target
    return target


def _client_identity(args: argparse.Namespace) -> tuple[str, str] | None:
    """(cert, key): explicit flags, else the config's server, else the admin bundle."""
    if args.cert:
        return args.cert, (args.key or args.cert)
    target = _target(args)
    if target is not None:
        return str(target.cert), str(target.key)
    if _ADMIN_CERT.is_file() and _ADMIN_KEY.is_file():
        return str(_ADMIN_CERT), str(_ADMIN_KEY)
    return None


def _ssl_context(args: argparse.Namespace) -> ssl.SSLContext:
    """Build the client SSL context (client cert + server-trust policy)."""
    target = _target(args)
    if args.insecure:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif args.server_cert:
        # Pin: trust exactly this server cert, skip hostname matching.
        ctx = ssl.create_default_context(cafile=args.server_cert)
        ctx.check_hostname = False
    else:
        cafile = (
            args.cacert
            or (str(target.cacert) if target is not None else None)
            or (str(_ADMIN_CA) if _ADMIN_CA.is_file() else None)
        )
        ctx = ssl.create_default_context(cafile=cafile)
    identity = _client_identity(args)
    if identity:
        ctx.load_cert_chain(certfile=identity[0], keyfile=identity[1])
    return ctx


def _base_url(args: argparse.Namespace) -> str:
    target = _target(args)
    return (
        args.url or (target.url if target is not None else None) or DEFAULT_URL
    ).rstrip("/")


def _transport(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Resolve (base_url, httpx.Client kwargs) for the HTTPS/mTLS connection."""
    return _base_url(args), {"verify": _ssl_context(args)}


def _where(args: argparse.Namespace) -> str:
    return _base_url(args)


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
        print(f"→ {method} {path}  [{_where(args)}]", file=sys.stderr)
        if request.content:
            print(
                f"  body: {request.content.decode(errors='replace')}", file=sys.stderr
            )
        print(
            f"← {response.status_code} {response.reason_phrase} ({elapsed_ms:.0f} ms)",
            file=sys.stderr,
        )
    return response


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
        columns = list({k: None for row in rows for k in row})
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
    if getattr(args, "table", False):
        table = _as_table(args, payload)
        if table is not None:
            print(table)
            return rc
    print(json.dumps(payload, indent=2, sort_keys=True))
    return rc


def _cmd_health(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/health")
    return _emit(args, response)


def _cmd_status(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/api/v1/status")
    return _emit(args, response)


def _load_service_for_pki(args: argparse.Namespace):
    """Load the service config for a local pki command; defaults if it's absent."""
    from ..config import ServiceConfig, load_service_config

    cfg_path = pathlib.Path(args.config)
    if cfg_path.exists():
        return cfg_path, load_service_config(cfg_path)
    return cfg_path, ServiceConfig()


def _cmd_pki_init(args: argparse.Namespace) -> int:
    """Generate the CA + server/admin/ui-user certs locally (idempotent)."""
    import socket

    from . import pki  # lazy: pulls in cryptography only for pki commands

    _, service = _load_service_for_pki(args)
    api = service.backup_server.config.api
    system = service.backup_server.config.system
    # Server certs land beside the configured server cert (default DEFAULT_TLS_DIR);
    # the CA + client bundles live in system.pki. Both honor config overrides.
    resolved = pki.bootstrap(
        service.tls.cert.parent,
        admin_cn=api.admin_cn,
        server_names=service.tls.server_names,
        hostname=socket.gethostname(),
        pki_dir=system.pki,
    )
    staged = pki.stage_management_bundle(
        system.pki, resolved.ca_cert, DEFAULT_MGMT_MTLS_DIR
    )
    print(f"CA + admin + ui-user certs under {resolved.pki_dir}")
    print(f"server cert + CA copy under {resolved.tls_dir}")
    print(
        f"admin bundle: {resolved.admin_cert} , {resolved.admin_key} , "
        f"{resolved.pki_ca_cert}"
    )
    if staged:
        print(f"staged UI client bundle in {DEFAULT_MGMT_MTLS_DIR}")
    print("(existing certificates were left untouched)")
    return 0


def _cmd_pki_issue(args: argparse.Namespace) -> int:
    """Mint a client cert from the local CA."""
    from . import pki  # lazy: pulls in cryptography only for pki commands
    from ..config import save_service_section

    cfg_path, service = _load_service_for_pki(args)
    api = service.backup_server.config.api
    system = service.backup_server.config.system
    cn, sans = args.cn, (args.san or [])

    # Never let `pki issue` mint the privileged admin identity or the
    # management UI's identity — those bundles are owned by `pki init`.
    if cn in (api.admin_cn, pki.UI_USER_CN):
        print(f"Error: refusing to mint the reserved CN '{cn}'.", file=sys.stderr)
        return 2
    reserved = {api.admin_cn, pki.UI_USER_CN, *api.allowed_clients}
    clash = sorted(s for s in sans if s in reserved)
    if clash:
        print(
            f"Error: SAN(s) {clash} collide with the admin/allowed identities.",
            file=sys.stderr,
        )
        return 2

    try:
        cert, key, cacrt = pki.issue_client(system.pki, cn, sans, args.days)
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:  # CertIssueError etc.
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    authorized = False
    if args.authorize:
        if not cfg_path.exists():
            print(
                f"Error: --authorize needs an existing config at {cfg_path}.",
                file=sys.stderr,
            )
            return 2
        if cn not in api.allowed_clients:
            api.allowed_clients.append(cn)
            save_service_section(
                cfg_path, "backup_server", service.backup_server.model_dump(mode="json")
            )
        authorized = True

    if args.out_dir:
        out = pathlib.Path(args.out_dir)
        out.mkdir(parents=True, exist_ok=True)
        crt_p, key_p, ca_p = out / f"{cn}.pem", out / f"{cn}.key", out / "cacert.pem"
        crt_p.write_text(cert)
        # Create the key 0600 from the start — never world-readable, even
        # briefly, between a default-umask write and a chmod.
        pki._write(key_p, key, 0o600)
        ca_p.write_text(cacrt)
        note = " (added to allowed_clients)" if authorized else ""
        print(f"wrote {crt_p}, {key_p}, {ca_p}{note}")
        return 0
    # No out-dir: print the bundle (key included — mind your shell history).
    print(
        json.dumps(
            {"cn": cn, "cert": cert, "key": key, "ca": cacrt, "authorized": authorized},
            indent=2,
            sort_keys=True,
        )
    )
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
    return "/api/v1/config" + (f"/{section}" if section else "")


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
    path = args.path_template.format(**vars(args))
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
    body = {"level": args.level} if args.level else {}
    response = _api_request(args, "POST", f"/api/v1/vms/{args.uuid}/backup", json=body)
    if getattr(args, "follow", False) and response.is_success:
        job_id = response.json()["id"]
        print(f"== backup {job_id} started; following live output ==")
        return _stream_sse(args, f"/api/v1/jobs/{job_id}/stream", reflect_status=True)
    return _emit(args, response)


def _cmd_locate(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/vms/{args.uuid}/location"))


def _cmd_domains(args: argparse.Namespace) -> int:
    return _emit(
        args, _api_request(args, "GET", f"/api/v1/clusters/{args.cluster}/domains")
    )


def _warn_changed_keys(response: httpx.Response) -> None:
    """Loud stderr warning for keys that differ from the trusted one (MITM?)."""
    if not response.is_success:
        return
    try:
        payload = response.json()
    except ValueError:
        return
    if isinstance(payload, dict):  # scan response: results[].pending[]
        entries = [p for r in payload.get("results", []) for p in r.get("pending", [])]
    else:  # pending list response
        entries = payload if isinstance(payload, list) else []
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


def _cmd_hostkeys_list(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", "/api/v1/hostkeys"))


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
    return _emit(args, _api_request(args, "GET", f"/api/v1/vms/{args.uuid}/backups"))


def _cmd_backups_show(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/backups/{args.rotation}/{args.chain}"
    params = (
        {"repository": args.repository} if getattr(args, "repository", None) else {}
    )
    return _emit(args, _api_request(args, "GET", path, params=params))


def _cmd_backups_rm(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/backups/{args.rotation}/{args.chain}"
    params = {"force": "true"} if args.force else {}
    if getattr(args, "repository", None):
        params["repository"] = args.repository
    return _emit(args, _api_request(args, "DELETE", path, params=params))


def _cmd_cleanup(args: argparse.Namespace) -> int:
    params = {"delete": "true"} if args.delete else {}
    return _emit(args, _api_request(args, "POST", "/api/v1/cleanup", params=params))


def _cmd_orphans_list(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", "/api/v1/orphans"))


def _cmd_orphans_prune(args: argparse.Namespace) -> int:
    params = {"force": "true"} if args.force else {}
    if getattr(args, "repository", None):
        params["repository"] = args.repository
    return _emit(
        args,
        _api_request(args, "DELETE", f"/api/v1/vms/{args.uuid}/backups", params=params),
    )


def _cmd_restore(args: argparse.Namespace) -> int:
    # `--list-pools`: show the eligible storage pools on the target hypervisor
    # (the valid `--pool` values) and exit.
    if getattr(args, "list_pools", False):
        path = f"/api/v1/vms/{args.uuid}/restore-pools"
        params = []
        if args.target_cluster:
            params.append(f"target_cluster={quote(args.target_cluster, safe='')}")
        if args.target:
            params.append(f"target_hypervisor={quote(args.target, safe='')}")
        if params:
            path += "?" + "&".join(params)
        return _emit(args, _api_request(args, "GET", path))
    if not args.pool:
        print("Error: --pool is required (or use --list-pools).", file=sys.stderr)
        return 2
    body: dict[str, Any] = {
        "pool": args.pool,
        "mode": args.mode,
        "redefine": args.redefine,
    }
    for key, value in (
        ("rotation", args.rotation),
        ("chain", args.chain),
        ("repository", getattr(args, "repository", None)),
        ("until", args.until),
        ("target_cluster", args.target_cluster),
        ("target_hypervisor", args.target),
    ):
        if value is not None:
            body[key] = value
    if args.disks:
        body["disks"] = args.disks
    return _emit(
        args, _api_request(args, "POST", f"/api/v1/vms/{args.uuid}/restore", json=body)
    )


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
    response = _api_request(args, "POST", f"/api/v1/vms/{args.uuid}/verify", json=body)
    if getattr(args, "follow", False) and response.is_success:
        job_id = response.json()["id"]
        print(f"== verify {job_id} started; following live output ==")
        return _stream_sse(args, f"/api/v1/jobs/{job_id}/stream", reflect_status=True)
    return _emit(args, response)


def _cmd_storage(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/storage" if args.uuid else "/api/v1/repositories"
    return _emit(args, _api_request(args, "GET", path))


def _cmd_repositories(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", "/api/v1/repositories"))


def _cmd_jobs_list(args: argparse.Namespace) -> int:
    params = {
        k: v
        for k, v in (
            ("status", args.status),
            ("uuid", args.uuid),
            ("type", args.type),
            ("limit", args.limit),
        )
        if v is not None
    }
    return _emit(args, _api_request(args, "GET", "/api/v1/jobs", params=params))


def _cmd_jobs_get(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/jobs/{args.id}"))


def _cmd_jobs_log(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/jobs/{args.id}/log"))


def _cmd_events(args: argparse.Namespace) -> int:
    return _stream_sse(args, "/api/v1/events")


def _cmd_jobs_cancel(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "POST", f"/api/v1/jobs/{args.id}/cancel"))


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
                event = json.loads(line[len("data:") :].strip())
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
    return _stream_sse(args, f"/api/v1/jobs/{args.id}/stream", reflect_status=True)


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
    # Target backend resolved from the unified config's management.servers.
    parser.add_argument(
        "--config", help=f"unified config file (default: {DEFAULT_CONFIG_PATH})"
    )
    parser.add_argument(
        "--server",
        help="server id from the config to target (default: the marked/first)",
    )
    # Client-certificate identity (mTLS). Explicit flags override the config.
    parser.add_argument(
        "--cert", help="client certificate (PEM); default: config/admin cert"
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
    health = subparsers.add_parser("health", help="check service liveness")
    health.set_defaults(func=_cmd_health)
    status = subparsers.add_parser("status", help="show service status")
    status.set_defaults(func=_cmd_status)

    config = subparsers.add_parser("config", help="get/replace configuration")
    config_sub = config.add_subparsers(dest="config_command", required=True)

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
    source = config_set.add_mutually_exclusive_group()
    source.add_argument("--json", help="inline JSON value to write")
    source.add_argument(
        "--file", help="YAML/JSON file to write, or - for stdin (the default)"
    )
    config_set.set_defaults(func=_cmd_config_set)

    pki_p = subparsers.add_parser(
        "pki", help="local CA/PKI: generate the CA + certs, mint client certs"
    )
    pki_sub = pki_p.add_subparsers(dest="pki_command", required=True)
    pki_init = pki_sub.add_parser(
        "init",
        help="generate the CA + server/admin/ui-user certs into the default "
        "locations (idempotent; never overwrites existing certs)",
    )
    pki_init.set_defaults(func=_cmd_pki_init)
    pki_issue = pki_sub.add_parser(
        "issue", help="mint a client cert signed by the local CA (in system.pki)"
    )
    pki_issue.add_argument("--cn", required=True, help="common name / client identity")
    pki_issue.add_argument(
        "--san", action="append", help="extra DNS/IP SAN (repeatable)"
    )
    pki_issue.add_argument("--days", type=int, default=365, help="validity in days")
    pki_issue.add_argument(
        "--authorize",
        action="store_true",
        help="also add the CN to api.allowed_clients (persisted to the config)",
    )
    pki_issue.add_argument(
        "--out-dir", help="write <cn>.pem, <cn>.key, cacert.pem here (key chmod 0600)"
    )
    pki_issue.set_defaults(func=_cmd_pki_issue)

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
        func=_cmd_repositories,
        table_columns=["name", "dir", "default", "max_concurrent"],
    )

    backup = subparsers.add_parser("backup", help="trigger a manual backup of a VM")
    backup.add_argument("uuid", help="VM uuid")
    backup.add_argument(
        "--level",
        choices=["auto", "full", "inc", "diff", "copy"],
        help="override the VM's default backup level",
    )
    backup.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="stream the job's live output after starting it",
    )
    backup.set_defaults(func=_cmd_backup)

    locate = subparsers.add_parser(
        "locate", help="find which hypervisor currently defines a VM"
    )
    locate.add_argument("uuid", help="VM uuid")
    locate.set_defaults(func=_cmd_locate)

    domains = subparsers.add_parser(
        "domains", help="discover all libvirt domains on a cluster's hypervisors"
    )
    domains.add_argument("cluster", help="cluster name")
    domains.set_defaults(func=_cmd_domains)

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
        func=_cmd_hostkeys_list, table_columns=["host", "key_type", "fingerprint"]
    )
    hk_pending = hk_sub.add_parser("pending", help="scanned keys awaiting confirmation")
    hk_pending.set_defaults(
        func=_cmd_hostkeys_pending,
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

    jobs = subparsers.add_parser("jobs", help="inspect backup/restore jobs + history")
    jobs_sub = jobs.add_subparsers(dest="op", required=True)
    jobs_list = jobs_sub.add_parser("list", help="job history (newest first)")
    jobs_list.add_argument("--status")
    jobs_list.add_argument("--uuid", help="filter by VM uuid")
    jobs_list.add_argument("--type", help="backup | restore")
    jobs_list.add_argument("--limit", type=int)
    jobs_list.set_defaults(
        func=_cmd_jobs_list,
        table_columns=[
            "id",
            "kind",
            "level",
            "status",
            "uuid",
            "started_at",
            "ended_at",
        ],
    )
    for op, fn, helptext in (
        ("get", _cmd_jobs_get, "show one job"),
        ("log", _cmd_jobs_log, "print a job's stored log"),
        ("cancel", _cmd_jobs_cancel, "cancel a running job"),
        ("stream", _cmd_jobs_stream, "follow a job's live output (SSE)"),
    ):
        p = jobs_sub.add_parser(op, help=helptext)
        p.add_argument("id", help="job id")
        p.set_defaults(func=fn)

    events = subparsers.add_parser("events", help="follow global job events (SSE)")
    events.set_defaults(func=_cmd_events)

    backups = subparsers.add_parser("backups", help="browse/delete a VM's backups")
    b_sub = backups.add_subparsers(dest="op", required=True)
    p = b_sub.add_parser("list", help="list a VM's backup chains")
    p.add_argument("uuid")
    p.set_defaults(
        func=_cmd_backups_list,
        table_columns=[
            "repository",
            "rotation",
            "chain",
            "points",
            "size_bytes",
            "modified",
        ],
    )
    # `get`, matching the other groups' list/get/add/update/rm verbs;
    # `show` kept as an alias for existing muscle memory.
    p = b_sub.add_parser("get", aliases=["show"], help="detail of one chain")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--repository", help="disambiguate a chain present in several repos")
    p.set_defaults(func=_cmd_backups_show)
    p = b_sub.add_parser("rm", help="delete a whole chain (requires --force)")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--force", action="store_true")
    p.add_argument("--repository", help="disambiguate a chain present in several repos")
    p.set_defaults(func=_cmd_backups_rm)

    cleanup = subparsers.add_parser(
        "cleanup", help="apply retention to all VMs (dry run unless --delete)"
    )
    cleanup.add_argument(
        "--delete", action="store_true", help="actually delete (default: dry run)"
    )
    cleanup.set_defaults(func=_cmd_cleanup)

    orphans = subparsers.add_parser(
        "orphans", help="backups of VMs deleted from config (still restorable)"
    )
    o_sub = orphans.add_subparsers(dest="op", required=True)
    p = o_sub.add_parser("list", help="list orphaned VM backups")
    p.set_defaults(func=_cmd_orphans_list)
    p = o_sub.add_parser(
        "prune", help="delete ALL of an orphan's backups (requires --force)"
    )
    p.add_argument("uuid")
    p.add_argument("--force", action="store_true")
    p.add_argument(
        "--repository", help="prune only this repository's copy (default: all)"
    )
    p.set_defaults(func=_cmd_orphans_prune)

    restore = subparsers.add_parser("restore", help="restore a VM from a backup chain")
    restore.add_argument("uuid")
    restore.add_argument(
        "--pool",
        help="target libvirt storage pool (see --list-pools); "
        "images land in <pool>/<uuid>",
    )
    restore.add_argument(
        "--list-pools",
        action="store_true",
        help="list the eligible storage pools on the target hypervisor and exit",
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
    restore.add_argument("--mode", choices=["files_only", "define"], default="define")
    restore.add_argument(
        "--redefine", action="store_true", help="overwrite the original domain"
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
        "verify", help="verify a VM's backup chain (virtnbdrestore -o verify)"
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

    return parser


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
        func=_crud, method="GET", path_template=base, table_columns=list_columns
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
            f"Error: could not connect to the nc-backup API at {_where(args)}.",
            file=sys.stderr,
        )
        print(
            "Is the server running? Start it with: nc-backup serve-api",
            file=sys.stderr,
        )
        return 2
    except httpx.TimeoutException:
        print(f"Error: request to {_where(args)} timed out.", file=sys.stderr)
        return 2
    except httpx.RequestError as exc:
        print(f"Error: failed to reach {_where(args)}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
