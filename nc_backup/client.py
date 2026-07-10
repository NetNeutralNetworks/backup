"""Small API client CLI (`main.py client <cmd>`).

Built in lockstep with the API: every endpoint gets a matching command here in
the same slice. Defaults to a concise, pretty-printed summary; two global flags
expose the wire:

  -v / --verbose  print the underlying API call (method, URL, redacted request
                  headers, body) and the response status + timing, to stderr.
  --raw           print the raw response body verbatim to stdout (composable
                  with -v).

Talks to the local API over plain HTTP for now. `--url`/`--cert`/`--key`/
`--cacert` are reserved for remote mTLS but not implemented yet.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

# httpx v2, published on PyPI as the `httpx2` package (same API); Starlette's
# TestClient uses it too, which clears its httpx-1 deprecation warning.
import httpx2 as httpx
import yaml

DEFAULT_URL = "http://127.0.0.1:8080"


def _api_request(
    args: argparse.Namespace, method: str, path: str, **kwargs: Any
) -> httpx.Response:
    url = args.url.rstrip("/") + path
    with httpx.Client(timeout=30.0) as client:
        request = client.build_request(method, url, **kwargs)
        started = time.monotonic()
        response = client.send(request)
        elapsed_ms = (time.monotonic() - started) * 1000

    if args.verbose:
        print(f"→ {method} {url}", file=sys.stderr)
        if request.content:
            print(f"  body: {request.content.decode(errors='replace')}", file=sys.stderr)
        print(
            f"← {response.status_code} {response.reason_phrase} ({elapsed_ms:.0f} ms)",
            file=sys.stderr,
        )
    return response


def _emit(args: argparse.Namespace, response: httpx.Response) -> int:
    """Print the response body and return a process exit code."""
    if args.raw:
        sys.stdout.write(response.text)
        if not response.text.endswith("\n"):
            sys.stdout.write("\n")
    else:
        try:
            payload = response.json()
            if getattr(args, "no_commands", False) and isinstance(payload, dict):
                payload.pop("commands", None)
            print(json.dumps(payload, indent=2, sort_keys=True))
        except ValueError:
            print(response.text)
    return 0 if response.is_success else 1


def _cmd_health(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/health")
    return _emit(args, response)


def _cmd_status(args: argparse.Namespace) -> int:
    response = _api_request(args, "GET", "/api/v1/status")
    return _emit(args, response)


def _load_body(args: argparse.Namespace) -> Any:
    """Read a request body from --json, else --file, else stdin (YAML/JSON)."""
    if getattr(args, "json", None) is not None:
        return json.loads(args.json)
    source = getattr(args, "file", None) or "-"
    if source == "-":
        raw = sys.stdin.read()
    else:
        with open(source, "r", encoding="utf-8") as f:
            raw = f.read()
    return yaml.safe_load(raw) or {}


def _config_path(section: str | None) -> str:
    return "/api/v1/config" + (f"/{section}" if section else "")


def _cmd_config_get(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", _config_path(args.section)))


def _cmd_config_set(args: argparse.Namespace) -> int:
    data = _load_body(args)
    return _emit(args, _api_request(args, "PUT", _config_path(args.section), json=data))


def _crud(args: argparse.Namespace) -> int:
    """Generic dispatcher for clusters/hypervisors/vms commands.

    `path_template` is formatted with the parsed args (e.g. {cluster}, {uuid});
    POST/PUT read a body from --json/--file/stdin.
    """
    path = args.path_template.format(**vars(args))
    kwargs = {"json": _load_body(args)} if args.method in ("POST", "PUT") else {}
    return _emit(args, _api_request(args, args.method, path, **kwargs))


def _cmd_backup(args: argparse.Namespace) -> int:
    body = {"level": args.level} if args.level else {}
    return _emit(
        args, _api_request(args, "POST", f"/api/v1/vms/{args.uuid}/backup", json=body)
    )


def _cmd_locate(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/vms/{args.uuid}/location"))


def _cmd_backups_list(args: argparse.Namespace) -> int:
    return _emit(args, _api_request(args, "GET", f"/api/v1/vms/{args.uuid}/backups"))


def _cmd_backups_show(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/backups/{args.rotation}/{args.chain}"
    return _emit(args, _api_request(args, "GET", path))


def _cmd_backups_rm(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/backups/{args.rotation}/{args.chain}"
    params = {"force": "true"} if args.force else {}
    return _emit(args, _api_request(args, "DELETE", path, params=params))


def _cmd_restore(args: argparse.Namespace) -> int:
    body: dict[str, Any] = {
        "output_path": args.output,
        "mode": args.mode,
        "redefine": args.redefine,
    }
    for key, value in (
        ("rotation", args.rotation),
        ("chain", args.chain),
        ("until", args.until),
        ("target_hypervisor", args.target),
    ):
        if value is not None:
            body[key] = value
    return _emit(args, _api_request(args, "POST", f"/api/v1/vms/{args.uuid}/restore", json=body))


def _cmd_storage(args: argparse.Namespace) -> int:
    path = f"/api/v1/vms/{args.uuid}/storage" if args.uuid else "/api/v1/storage"
    return _emit(args, _api_request(args, "GET", path))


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


def _stream_sse(args: argparse.Namespace, path: str) -> int:
    url = args.url.rstrip("/") + path
    with httpx.Client(timeout=None) as client:
        with client.stream("GET", url) as response:
            if response.status_code != 200:
                body = response.read().decode(errors="replace")
                print(f"Error: {response.status_code} {body}", file=sys.stderr)
                return 1
            for line in response.iter_lines():
                if not line.startswith("data:"):
                    continue
                event = json.loads(line[len("data:"):].strip())
                etype = event.get("type")
                if etype == "command":  # {type, data: {phase, argv}}
                    if getattr(args, "no_commands", False):
                        continue
                    cmd = event["data"]
                    print(f"$ [{cmd['phase']}] " + " ".join(cmd["argv"]))
                elif "data" in event:  # per-job line/status: {type, data: str}
                    prefix, suffix = ("== ", " ==") if etype == "status" else ("", "")
                    print(f"{prefix}{event['data']}{suffix}")
                else:  # global events: {type, job}
                    print(json.dumps(event))
    return 0


def _cmd_jobs_stream(args: argparse.Namespace) -> int:
    return _stream_sse(args, f"/api/v1/jobs/{args.id}/stream")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nc-backup client", description="Talk to the nc-backup API."
    )
    parser.add_argument(
        "--url", default=DEFAULT_URL, help=f"API base URL (default: {DEFAULT_URL})"
    )
    parser.add_argument(
        "-v", "--verbose", action="store_true", help="print the API call + response status"
    )
    parser.add_argument(
        "--raw", action="store_true", help="print the raw response body verbatim"
    )
    parser.add_argument(
        "--no-commands",
        action="store_true",
        help="hide the executed commands shown by default in job detail/stream",
    )
    # Reserved for remote mTLS; not implemented yet.
    parser.add_argument("--cert", help="client certificate (not implemented yet)")
    parser.add_argument("--key", help="client key (not implemented yet)")
    parser.add_argument("--cacert", help="CA bundle (not implemented yet)")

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

    _add_crud_group(
        subparsers,
        name="clusters",
        help="manage clusters",
        base="/api/v1/clusters",
        key="name",
        parents=[],
    )
    _add_crud_group(
        subparsers,
        name="hypervisors",
        help="manage hypervisors in a cluster",
        base="/api/v1/clusters/{cluster}/hypervisors",
        key="name",
        parents=["cluster"],
    )
    _add_crud_group(
        subparsers,
        name="vms",
        help="manage VMs in a cluster",
        base="/api/v1/clusters/{cluster}/vms",
        key="uuid",
        parents=["cluster"],
    )

    backup = subparsers.add_parser("backup", help="trigger a manual backup of a VM")
    backup.add_argument("uuid", help="VM uuid")
    backup.add_argument(
        "--level",
        choices=["auto", "full", "inc", "diff", "copy"],
        help="override the VM's default backup level",
    )
    backup.set_defaults(func=_cmd_backup)

    locate = subparsers.add_parser(
        "locate", help="find which hypervisor currently defines a VM"
    )
    locate.add_argument("uuid", help="VM uuid")
    locate.set_defaults(func=_cmd_locate)

    jobs = subparsers.add_parser("jobs", help="inspect backup/restore jobs + history")
    jobs_sub = jobs.add_subparsers(dest="op", required=True)
    jobs_list = jobs_sub.add_parser("list", help="job history (newest first)")
    jobs_list.add_argument("--status")
    jobs_list.add_argument("--uuid", help="filter by VM uuid")
    jobs_list.add_argument("--type", help="backup | restore")
    jobs_list.add_argument("--limit", type=int)
    jobs_list.set_defaults(func=_cmd_jobs_list)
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
    p.set_defaults(func=_cmd_backups_list)
    p = b_sub.add_parser("show", help="detail of one chain")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.set_defaults(func=_cmd_backups_show)
    p = b_sub.add_parser("rm", help="delete a whole chain (requires --force)")
    p.add_argument("uuid")
    p.add_argument("rotation")
    p.add_argument("chain")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=_cmd_backups_rm)

    restore = subparsers.add_parser("restore", help="restore a VM from a backup chain")
    restore.add_argument("uuid")
    restore.add_argument("--output", required=True, help="restore output directory")
    restore.add_argument("--rotation")
    restore.add_argument("--chain")
    restore.add_argument("--until", help="restore up to this checkpoint")
    restore.add_argument("--target", help="target hypervisor (default: current owner)")
    restore.add_argument("--mode", choices=["files_only", "define"], default="define")
    restore.add_argument("--redefine", action="store_true", help="overwrite the original domain")
    restore.set_defaults(func=_cmd_restore)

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
    p.set_defaults(func=_crud, method="GET", path_template=base)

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
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cert or args.key or args.cacert:
        print(
            "note: --cert/--key/--cacert are reserved but not implemented yet; ignoring.",
            file=sys.stderr,
        )
    try:
        return args.func(args)
    except httpx.ConnectError:
        print(
            f"Error: could not connect to the nc-backup API at {args.url}.",
            file=sys.stderr,
        )
        print(
            "Is the server running? Start it with: python -m nc_backup serve",
            file=sys.stderr,
        )
        return 2
    except httpx.TimeoutException:
        print(f"Error: request to {args.url} timed out.", file=sys.stderr)
        return 2
    except httpx.RequestError as exc:
        print(f"Error: failed to reach {args.url}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
