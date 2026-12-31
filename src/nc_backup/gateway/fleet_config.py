"""Fleet-wide config writes: the allowlist, drift projection and two-phase apply.

Pure module — no HTTP, no gateway state; it imports only `..config`. The HTTP
routes (`fleet.py`) and the CLI both drive `apply_patch` through an injected
`send` callable, so every rule here is enforced identically on both paths.

`FleetConfigPatch` is a closed request model, not a path filter: no key it does
not name can reach a backend, dotted/duplicate/unknown keys cannot survive
re-serialization, and bounds are re-checked at the gateway so an out-of-range
value never fans out. The allowlist is a blast-radius rail, not an authz
boundary — the same admin session can already PATCH anything on one server
through the single-server proxy. Excluded on purpose: all of `api` (incl.
`api.rbac.roles` — fleet privilege escalation), `runner.*_command` (fleet-wide
RCE), `system.mount_dir` / `system.nbd_port_*`, `tls`, `repositories`,
`clusters`.
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any, Awaitable, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..config import (
    CoreConfig,
    JiraServiceManagementConfig,
    JsmPriority,
    RetentionPolicy,
    masked_secret_fields,
    secret_field_paths,
)

# send(server_id, method, path, json) -> (status, payload). `status` is None
# when no response arrived; then `payload` is {"error": str, "sent": bool} and
# `sent` distinguishes a request that may have been applied (timeout after
# sending → "unknown") from one that never left ("unreachable").
Send = Callable[
    [str, str, str, dict[str, Any] | None],
    Awaitable[tuple[int | None, Any]],
]


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FleetNotificationsPatch(_Section):
    enabled: bool | None = None
    # The whole provider object (type + api_key) — partial provider edits are
    # not expressible fleet-wide; the real model validates it, secret included.
    provider: JiraServiceManagementConfig | None = None
    warning_threshold: int | None = Field(default=None, ge=1)
    critical_threshold: int | None = Field(default=None, ge=1)
    warning_priority: JsmPriority | None = None
    critical_priority: JsmPriority | None = None


class FleetBackupPatch(_Section):
    retention: RetentionPolicy | None = None
    min_free_percent: float | None = Field(default=None, ge=0, le=100)
    misfire_grace_time: int | None = Field(default=None, ge=0)


class FleetSystemPatch(_Section):
    metrics_sample_seconds: int | None = Field(default=None, ge=1)
    repository_refresh_seconds: int | None = Field(default=None, ge=10)
    metrics_fine_retention_days: int | None = Field(default=None, ge=0)
    metrics_retention_days: int | None = Field(default=None, ge=0)
    job_retention_days: int | None = Field(default=None, ge=0)
    metrics_max_bytes: int | None = Field(default=None, ge=0)


class FleetRunnerPatch(_Section):
    discovery_timeout: float | None = Field(default=None, gt=0)
    job_timeout: float | None = Field(default=None, gt=0)
    nbd_timeout: int | None = Field(default=None, ge=0, le=2_147_483)


class FleetConfigPatch(_Section):
    notifications: FleetNotificationsPatch | None = None
    backup: FleetBackupPatch | None = None
    system: FleetSystemPatch | None = None
    runner: FleetRunnerPatch | None = None


_SECTIONS: dict[str, type[_Section]] = {
    name: field.annotation.__args__[0]  # unwrap `X | None`
    for name, field in FleetConfigPatch.model_fields.items()
}

# The one machine-readable allowlist, derived from the model (served to the UI
# and CLI — never duplicated as a literal list anywhere else).
FLEET_CONFIG_PATHS: tuple[str, ...] = tuple(
    f"{section}.{leaf}"
    for section, model in _SECTIONS.items()
    for leaf in model.model_fields
)

# Secret leaves (dotted, relative to the config block): never compared in the
# drift view, and a `"***"` for one is rejected at the gateway.
SECRET_PATHS: frozenset[str] = frozenset(secret_field_paths(CoreConfig))


def null_paths(body: Any, prefix: str = "") -> list[str]:
    """Dotted paths of every explicit null in a raw patch body.

    A null in a JSON Merge Patch *deletes* the key, and re-validation then
    installs the field's default — for `backup.retention` that is a 2-month
    deletion policy, not "keep forever". Fleet writes therefore reject null
    outright rather than fanning out a silent, destructive surprise.
    """
    if body is None:
        return [prefix or "(root)"]
    if isinstance(body, dict):
        return [
            p
            for key, value in body.items()
            for p in null_paths(value, f"{prefix}.{key}" if prefix else str(key))
        ]
    return []


def masked_secret_paths(patch: FleetConfigPatch) -> list[str]:
    """Secret fields carrying the redaction placeholder — reject at the gateway
    so one echoed `"***"` doesn't 422 on N servers."""
    return masked_secret_fields(patch)


def _leaf_paths(data: dict[str, Any]) -> list[str]:
    """The allowlisted paths a patch dump actually touches (section.leaf)."""
    return [
        f"{section}.{leaf}"
        for section, leaves in data.items()
        for leaf in (leaves or {})
    ]


def _lookup(config: dict[str, Any], path: str) -> tuple[bool, Any]:
    """(present, value) for a dotted path in a config-block dict."""
    node: Any = config
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return False, None
        node = node[part]
    return True, node


def _strip_secrets(path: str, value: Any) -> tuple[Any, list[str]]:
    """Drop any secret leaf under `path` from `value` (returning the stripped
    copy and the dropped dotted paths). Redacted values are not comparable:
    two different keys both read back as `"***"`, so comparing them would
    report "no drift" on the one field where drift matters most."""
    dropped = [p for p in SECRET_PATHS if p == path or p.startswith(f"{path}.")]
    if not dropped:
        return value, []
    if path in SECRET_PATHS:
        return None, dropped
    if isinstance(value, dict):
        value = copy.deepcopy(value)
        for p in dropped:
            node, parts = value, p[len(path) + 1 :].split(".")
            for part in parts[:-1]:
                node = node.get(part) if isinstance(node, dict) else None
                if node is None:
                    break
            if isinstance(node, dict):
                node.pop(parts[-1], None)
    return value, dropped


def drift(configs: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """Project per-server config blocks into one row per allowlisted path.

    `configs` maps server id → the (redacted) `GET /config` body. Secret leaves
    are never compared: they are stripped, named in `secret_fields`, and
    reported per server as set / not set.
    """
    rows: list[dict[str, Any]] = []
    for path in FLEET_CONFIG_PATHS:
        values: dict[str, Any] = {}
        missing: list[str] = []
        secret_fields: list[dict[str, Any]] = []
        secret_set: dict[str, dict[str, bool]] = {}
        for sid, config in configs.items():
            present, value = _lookup(config, path)
            if not present:
                missing.append(sid)
                continue
            stripped, dropped = _strip_secrets(path, value)
            for p in dropped:
                _, raw = _lookup(config, p)
                secret_set.setdefault(p, {})[sid] = raw is not None
            values[sid] = stripped
        for p, per_server in sorted(secret_set.items()):
            secret_fields.append({"path": p, "set": per_server})
        distinct = {repr(v) for v in values.values()}
        agree = not missing and len(distinct) == 1
        rows.append(
            {
                "path": path,
                "agree": agree,
                "common": next(iter(values.values())) if agree else None,
                "values": values,
                "secret_fields": secret_fields,
                "missing": sorted(missing),
            }
        )
    return rows


def _matches_intent(config: dict[str, Any], intent: dict[str, Any]) -> bool:
    """Whether a (redacted) config read reflects every patched leaf. Secret
    leaves are stripped on both sides: the read is redacted, so a secret's
    value can never be verified — only the fields around it."""
    for path, value in intent.items():
        if path in SECRET_PATHS:
            continue
        present, read = _lookup(config, path)
        if not present:
            return False
        if _strip_secrets(path, read)[0] != _strip_secrets(path, value)[0]:
            return False
    return True


Outcome = Literal["applied", "rejected", "unreachable", "unknown"]


def _no_response_outcome(payload: Any) -> Outcome:
    """No response at all: `unknown` if the request may have been received
    (timeout after send), else `unreachable`. Reporting a timed-out write as
    "failed" would be a lie — the backend may well have applied it."""
    sent = bool(payload.get("sent")) if isinstance(payload, dict) else False
    return "unknown" if sent else "unreachable"


def _error_of(payload: Any) -> str:
    if isinstance(payload, dict) and payload.get("error"):
        return str(payload["error"])
    return "no response"


async def apply_patch(
    patch: FleetConfigPatch,
    ids: list[str],
    send: Send,
    *,
    concurrency: int = 12,
) -> dict[str, Any]:
    """Two-phase fleet apply. Returns
    `{"outcome": "aborted"|"applied"|"partial", "servers": {id: {...}}}`.

    1. Preflight `POST /config/validate` everywhere; any failure aborts the
       whole request before anything is written ("aborted").
    2. One `PATCH /config` per server (one write per server — per-section
       patches could leave a server half-applied).
    3. Verification read: `GET /config`, project the patched paths, compare
       against intent → per-server `verified`. This is what resolves both an
       ambiguous timeout and the preflight's TOCTOU window (preflight validates
       against a config that may change before the PATCH lands).
    """
    body = patch.model_dump(mode="json", exclude_unset=True)
    sem = asyncio.Semaphore(concurrency)

    async def call(sid: str, method: str, path: str, json: dict | None):
        async with sem:
            return await send(sid, method, path, json)

    async def fan(method: str, path: str, json: dict | None) -> dict[str, tuple]:
        results = await asyncio.gather(*(call(sid, method, path, json) for sid in ids))
        return dict(zip(ids, results))

    # Phase 1 — preflight. A gate, not a guarantee (TOCTOU); phase 3 verifies.
    preflight = await fan("POST", "/config/validate", body)
    failures: dict[str, str] = {}
    for sid, (status, payload) in preflight.items():
        if status is None:
            failures[sid] = _error_of(payload)
        elif status != 200 or not (isinstance(payload, dict) and payload.get("ok")):
            # Fixed message plus the offending field paths only — never the
            # upstream error body, which can carry input values.
            msg = f"preflight failed (HTTP {status})"
            errors = payload.get("errors") if isinstance(payload, dict) else None
            if isinstance(errors, list):
                locs = ", ".join(
                    ".".join(str(part) for part in e.get("loc", [])) or "(config)"
                    for e in errors[:5]
                    if isinstance(e, dict)
                )
                if locs:
                    msg += f" at {locs}"
            failures[sid] = msg
    if failures:
        # Nothing was written anywhere: every server reports why (its own
        # failure, or the abort a peer's failure forced).
        servers = {}
        for sid in ids:
            if sid in failures:
                status = preflight[sid][0]
                outcome = (
                    "rejected"
                    if status is not None
                    else _no_response_outcome(preflight[sid][1])
                )
                servers[sid] = {"outcome": outcome, "error": failures[sid]}
            else:
                servers[sid] = {
                    "outcome": "rejected",
                    "error": "aborted: preflight failed on another server",
                }
        return {"outcome": "aborted", "servers": servers}

    # Phase 2 — one PATCH per server.
    patched = await fan("PATCH", "/config", body)

    # Phase 3 — verification read.
    reads = await fan("GET", "/config", None)

    intent = {
        path: value
        for path in _leaf_paths(body)
        for present, value in [_lookup(body, path)]
        if present
    }
    servers: dict[str, dict[str, Any]] = {}
    all_verified = True
    for sid in ids:
        status, payload = patched[sid]
        if status is None:
            outcome: Outcome = _no_response_outcome(payload)
            entry: dict[str, Any] = {"outcome": outcome, "error": _error_of(payload)}
        elif 200 <= status < 300:
            entry = {"outcome": "applied"}
        else:
            entry = {"outcome": "rejected", "error": f"HTTP {status}"}
        # Verify whenever the server may hold the new config (applied/unknown).
        if entry["outcome"] in ("applied", "unknown"):
            rstatus, rbody = reads.get(sid, (None, None))
            verified = (
                rstatus == 200
                and isinstance(rbody, dict)
                and _matches_intent(rbody, intent)
            )
            entry["verified"] = verified
            if entry["outcome"] == "unknown" and verified:
                # the response was lost but the read proves the write landed
                entry["outcome"] = "applied"
                entry.pop("error", None)
        servers[sid] = entry
        if entry["outcome"] != "applied" or not entry.get("verified", False):
            all_verified = False
    return {
        "outcome": "applied" if all_verified else "partial",
        "servers": servers,
    }
