"""Which of a cluster's VMs are backed up, and with what settings.

Pure: a cluster's config plus the VMs seen on it give each VM's status, the
rule that decided it and its effective settings. See `config.Protection`.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable
from dataclasses import dataclass, field

from .config import (
    SETTING_FIELDS,
    BackupSettings,
    BackupType,
    Cluster,
    ProtectionMode,
    ProtectionRule,
    Vm,
)

PROTECTED = "protected"
EXCLUDED = "excluded"
UNPROTECTED = "unprotected"

# Where a setting comes from, most specific last.
SOURCE_DEFAULT = "default"  # the cluster's `protection.settings`
SOURCE_RULE = "rule"
SOURCE_VM = "vm"

# Rules by how specific their match is.
_RANK = {"vms": 0, "project": 1, "account": 2, "name": 3}


@dataclass(frozen=True)
class Candidate:
    """A VM seen on a cluster: a libvirt domain, or a CloudStack VM."""

    uuid: str
    name: str | None = None
    state: str | None = None
    hypervisor: str | None = None
    account: str | None = None
    project: str | None = None


@dataclass(frozen=True)
class Resolved:
    candidate: Candidate
    status: str  # PROTECTED | EXCLUDED | UNPROTECTED
    rule: str | None = None  # the rule that decided the status or the settings
    listed: bool = False  # picked by hand: in `Cluster.vms`
    vm: Vm | None = None  # effective settings, when protected
    sources: dict[str, str] = field(default_factory=dict)  # setting -> SOURCE_*


def _matches(rule: ProtectionRule, vm: Candidate) -> bool:
    match = rule.match
    if match.vms is not None:
        return vm.uuid in match.vms
    if match.project is not None:
        return vm.project == match.project
    if match.account is not None:
        # A project's VMs belong to the project, not to an account.
        return vm.project is None and vm.account == match.account
    return vm.name is not None and fnmatch.fnmatchcase(vm.name, match.name or "")


def _effective(
    candidate: Candidate, levels: list[tuple[str, BackupSettings]], entry: Vm | None
) -> tuple[Vm, dict[str, str]]:
    merged: dict[str, object] = {}
    sources: dict[str, str] = {}
    for source, level in levels:
        for name in level.model_fields_set & SETTING_FIELDS:
            merged[name] = getattr(level, name)
            sources[name] = source
    # Settings from different levels can't contradict each other.
    if merged.get("type") == BackupType.COPY:
        merged.pop("rotation", None)
    if not merged.get("compress"):
        merged.pop("compress_level", None)
    vm = Vm.model_validate(
        {
            "uuid": candidate.uuid,
            "name": (entry.name if entry else None) or candidate.name,
            "disks": entry.disks if entry else [],
            **merged,
        }
    )
    # Every setting counts as set, so the result reads and dumps in full.
    vm = vm.model_copy(update={name: getattr(vm, name) for name in SETTING_FIELDS})
    return vm, {k: v for k, v in sources.items() if k in merged}


def resolve(cluster: Cluster, seen: Iterable[Candidate]) -> list[Resolved]:
    """Every VM picked by hand or seen on the cluster, with its status."""
    protection = cluster.protection
    entries = {vm.uuid: vm for vm in cluster.vms}
    picked = {u for r in protection.rules for u in r.match.vms or []}
    candidates = {c.uuid: c for c in seen}
    for vm in cluster.vms:
        candidates.setdefault(vm.uuid, Candidate(uuid=vm.uuid, name=vm.name))
    for uuid in picked | set(protection.exclude):
        candidates.setdefault(uuid, Candidate(uuid=uuid))
    rules = sorted(protection.rules, key=lambda r: _RANK[r.match.kind])

    out = []
    for candidate in candidates.values():
        entry = entries.get(candidate.uuid)
        matching = [r for r in rules if _matches(r, candidate)]
        first = matching[0] if matching else None
        settings = next((r for r in matching if not r.exclude), None)
        if candidate.uuid in protection.exclude:
            status, rule = EXCLUDED, None
        elif entry is not None:
            status, rule = PROTECTED, settings
        elif first is not None:
            status, rule = (EXCLUDED if first.exclude else PROTECTED), first
        elif protection.mode == ProtectionMode.ALL:
            status, rule = PROTECTED, None
        else:
            status, rule = UNPROTECTED, None
        vm, sources = None, {}
        if status == PROTECTED:
            levels: list[tuple[str, BackupSettings]] = [
                (SOURCE_DEFAULT, protection.settings)
            ]
            if rule is not None:
                levels.append((SOURCE_RULE, rule.settings))
            if entry is not None:
                levels.append((SOURCE_VM, entry))
            vm, sources = _effective(candidate, levels, entry)
        out.append(
            Resolved(
                candidate=candidate,
                status=status,
                rule=rule.name if rule else None,
                listed=entry is not None,
                vm=vm,
                sources=sources,
            )
        )
    return out


def needs_discovery(cluster: Cluster) -> bool:
    """Whether the cluster's VM list decides what is backed up."""
    protection = cluster.protection
    return protection.mode == ProtectionMode.ALL or any(
        r.match.vms is None for r in protection.rules
    )
