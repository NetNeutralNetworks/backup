"""Conservative hypervisor cleanup for a VM UUID, via `virsh`.

Killing (or losing) a `virtnbdbackup` run leaves state on the hypervisor that
blocks the next backup: the domain's state-change lock and a leftover
`virtnbdbackup.*` checkpoint. It can also leave a partial output dir and a stale
`/var/tmp/virtnbdbackup.*` socket/scratch file on the backup server. `recover`
clears these:

1. Resolve which hypervisor currently defines the domain (discovery).
2. `virsh domjobabort <domain>` — release the state-change lock.
3. `virsh checkpoint-delete <domain> --checkpointname <cp>` for any leftover
   `virtnbdbackup.*` checkpoint — a *real* delete (not `--metadata`), so libvirt
   also removes the checkpoint's qcow2 dirty bitmap. Leaving the bitmap behind
   (metadata-only) strands it, and the next full then recreates the same
   checkpoint name and QEMU rejects it ("Bitmap already exists").
4. Remove any *dangling* `virtnbdbackup.*` dirty bitmap still in the disks — one
   with no matching libvirt checkpoint (e.g. one virtnbdbackup itself orphaned
   via a metadata-only delete). Live via QMP `block-dirty-bitmap-remove` on a
   running domain, else offline via `qemu-img bitmap --remove`. Safe because
   recovery always abandons the chain (the next backup is a fresh full).
5. Empty virtnbdbackup's own checkpoint store (`checkpoint_dir`, on the backup
   server). Its saved checkpoint definitions no longer match libvirt or the
   qcow2 bitmaps just removed; left in place, the next full fails trying to
   *redefine* them ("missing or broken bitmap"). Only passed for a chained
   backup being abandoned.
6. Remove a partial output dir (only when the caller knows it is safe — a fresh
   chain, never an existing one whose earlier backups are still good).
7. Remove stale `{scratch_dir}/virtnbdbackup.*` socket/scratch files. These are
   NOT namespaced per domain, so the caller must only pass `scratch_dir` when no
   other backup/restore could be using it (the JobManager passes None while
   another job is active).

Steps 3–5 run only when `checkpoints=True` (all discard chain state, so they
are skipped for an in-place retry that must keep its chain).

Idempotent and best-effort: missing lock/checkpoint/domain are all fine, so it
is safe to call pre-flight. Every executed command is handed to the optional
`record` callback so the JobManager can attribute it to the job (phase
"recovery").
"""

from __future__ import annotations

import json
import logging
import shlex
import shutil
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from . import discovery, hostkeys
from .config import Hypervisor
from .discovery import (
    DomainAmbiguous,
    DomainNotFound,
    HostKeyUnverified,
    Recorder,
    Runner,
)

logger = logging.getLogger(__name__)

_CHECKPOINT_PREFIX = "virtnbdbackup"
# QMP query for a running domain's block devices + their dirty bitmaps.
_QUERY_BLOCK = json.dumps({"execute": "query-block"})


@dataclass
class RecoveryResult:
    """What `recover` did, for the job record + operator visibility."""

    ok: bool = True  # False only if a step raised unexpectedly
    domain: str | None = None  # resolved domain name, or None if not located
    hypervisor: str | None = None
    steps: list[str] = field(default_factory=list)  # human-readable notes
    # Set by `revert_leaf_checkpoint`: True → the interrupted leaf was reverted
    # and the chain is still continuable (the next backup may run an inc).
    chain_intact: bool = False


def _virsh(
    virsh_command: str,
    uri: str,
    args: list[str],
    runner: Runner,
    record: Recorder | None,
) -> subprocess.CompletedProcess[str]:
    argv = shlex.split(virsh_command) + ["-c", uri, *args]
    if record is not None:
        record(argv)
    return runner(argv)


def recover(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    *,
    virsh_command: str = "virsh",
    scratch_dir: Path | None = None,
    output_dir: Path | None = None,
    checkpoint_dir: Path | None = None,
    checkpoints: bool = True,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: Path | None = None,
    tls_dir: Path | None = None,
) -> RecoveryResult:
    """Clear leftover backup state for `uuid`. Never raises for expected misses.

    `checkpoints=False` releases only the state-change lock (`domjobabort`) and
    leaves the domain's `virtnbdbackup.*` checkpoints *and* dirty bitmaps intact
    — used to clear a stale block job before retrying a backup *in place*, where
    discarding the chain state would break the chain the retry continues.

    `checkpoint_dir` (a chained backup's per-VM virtnbdbackup checkpoint store)
    is emptied when `checkpoints=True`, keeping it in sync with the checkpoints
    and bitmaps this call removes; pass None for a copy/restore, which do not own
    that store.
    """
    runner = discovery._resolve_runner(runner, timeout)
    result = RecoveryResult()

    # 1. Locate the domain. If it isn't defined anywhere (or is ambiguous, or
    #    a host's SSH key isn't trusted), we can't run the on-host virsh steps
    #    — but filesystem cleanup still runs.
    location = None
    try:
        location = discovery.locate(
            hypervisors,
            uuid,
            virsh_command,
            runner=runner,
            record=record,
            ssh_dir=ssh_dir,
            tls_dir=tls_dir,
        )
    except (DomainNotFound, DomainAmbiguous, HostKeyUnverified) as exc:
        result.steps.append(f"skipped host cleanup: {exc}")
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - defensive
        result.ok = False
        result.steps.append(f"discovery failed: {exc}")

    if location is not None:
        result.domain = location.name
        result.hypervisor = location.hypervisor.name
        uri = discovery.resolve_uri(location.hypervisor, ssh_dir, tls_dir)
        domain = location.name
        try:
            _abort_job(virsh_command, uri, domain, runner, record, result)
            if checkpoints:
                _delete_checkpoints(virsh_command, uri, domain, runner, record, result)
                _clear_backup_bitmaps(
                    virsh_command,
                    location.hypervisor,
                    uri,
                    domain,
                    location.state,
                    runner,
                    record,
                    result,
                    ssh_dir=ssh_dir,
                )
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
            result.ok = False
            result.steps.append(f"virsh cleanup error: {exc}")

    # 5. virtnbdbackup's own checkpoint store (kept in sync with the checkpoints
    #    + bitmaps removed above, so the next full doesn't fail redefining them).
    if checkpoints and checkpoint_dir is not None:
        _clear_checkpointdir(checkpoint_dir, result)

    # 6. Partial output dir (caller vouches it is safe to remove).
    if output_dir is not None and output_dir.exists():
        try:
            shutil.rmtree(output_dir)
            result.steps.append(f"removed partial output {output_dir}")
        except OSError as exc:
            result.ok = False
            result.steps.append(f"could not remove {output_dir}: {exc}")

    # 7. Stale scratch/socket files on the backup server.
    if scratch_dir is not None:
        _clear_scratch(scratch_dir, result)

    return result


def _checkpoint_index(name: str) -> int:
    """Trailing integer of a `virtnbdbackup.N` checkpoint name (-1 if none)."""
    _, _, tail = name.rpartition(".")
    try:
        return int(tail)
    except ValueError:
        return -1


def revert_leaf_checkpoint(
    hypervisors: Sequence[Hypervisor],
    uuid: str,
    *,
    virsh_command: str = "virsh",
    baseline_checkpoints: Sequence[str],
    checkpoint_dir: Path | None,
    output_dir: Path | None,
    runner: Runner | None = None,
    record: Recorder | None = None,
    timeout: float | None = None,
    ssh_dir: Path | None = None,
    tls_dir: Path | None = None,
) -> RecoveryResult:
    """Revert the leaf checkpoint(s) an interrupted inc/diff created, keeping the
    rest of the chain continuable — the *safe* alternative to abandoning it.

    `baseline_checkpoints` is the chain's `virtnbdbackup.*` checkpoints from
    *before* the interrupted run. Any checkpoint now present that isn't in the
    baseline was created by that run; each is deleted with a plain (non-metadata)
    `checkpoint-delete`, so libvirt merges its dirty-block record into the parent
    — the next incremental relative to the parent then recaptures the delta the
    interrupted run failed to save (no silent hole). The run's `.xml` is dropped
    from the checkpoint store, the `.cpt` list is restored to the baseline, and
    the interrupted `.partial`/leaf `.data` are removed from the chain folder.

    Sets `result.chain_intact = True` only when every step succeeds. On any
    failure (can't locate, a delete fails, no baseline) it returns
    `chain_intact = False`, so the caller falls back to abandoning the chain
    (a fresh full) — fail closed.
    """
    runner = discovery._resolve_runner(runner, timeout)
    result = RecoveryResult()
    baseline = set(baseline_checkpoints)
    if not baseline:
        # Nothing known-good to fall back to → can't safely continue the chain.
        result.ok = False
        result.steps.append("no baseline checkpoints; cannot revert chain")
        return result

    try:
        location = discovery.locate(
            hypervisors,
            uuid,
            virsh_command,
            runner=runner,
            record=record,
            ssh_dir=ssh_dir,
            tls_dir=tls_dir,
        )
    except (DomainNotFound, DomainAmbiguous, HostKeyUnverified) as exc:
        result.ok = False
        result.steps.append(f"cannot revert (host unreachable): {exc}")
        return result

    result.domain = location.name
    result.hypervisor = location.hypervisor.name
    uri = discovery.resolve_uri(location.hypervisor, ssh_dir, tls_dir)
    domain = location.name
    leaves: list[str] = []
    try:
        _abort_job(virsh_command, uri, domain, runner, record, result)
        listing = _virsh(
            virsh_command, uri, ["checkpoint-list", domain, "--name"], runner, record
        )
        if listing.returncode != 0:
            result.ok = False
            result.steps.append("checkpoint-list failed; abandoning chain")
            return result
        current = [
            line.strip()
            for line in listing.stdout.splitlines()
            if line.strip().startswith(_CHECKPOINT_PREFIX)
        ]
        # Delete newest-first so each leaf merges into its (still-present) parent,
        # cascading the dirty record down to the newest baseline checkpoint.
        leaves = sorted(
            (c for c in current if c not in baseline),
            key=_checkpoint_index,
            reverse=True,
        )
        for name in leaves:
            proc = _virsh(
                virsh_command,
                uri,
                ["checkpoint-delete", domain, "--checkpointname", name],
                runner,
                record,
            )
            if proc.returncode != 0:
                result.ok = False
                result.steps.append(
                    f"could not delete leaf checkpoint {name}; abandoning chain"
                )
                return result
            result.steps.append(f"reverted leaf checkpoint {name} (merged into parent)")
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover
        result.ok = False
        result.steps.append(f"revert virsh error: {exc}")
        return result

    # Drop the reverted checkpoints from virtnbdbackup's own store, else the
    # next run tries to redefine a checkpoint that no longer exists in libvirt.
    if checkpoint_dir is not None:
        for name in leaves:
            xml = checkpoint_dir / f"{name}.xml"
            try:
                xml.unlink()
                result.steps.append(f"pruned checkpoint store entry {xml.name}")
            except FileNotFoundError:
                pass
            except OSError as exc:  # pragma: no cover - defensive
                result.steps.append(f"could not prune {xml}: {exc}")

    # Restore the .cpt list to the pre-run baseline (drops the leaf names). The
    # store file is named for the domain virtnbdbackup ran against (located
    # above), so it matches whatever name the run used.
    if output_dir is not None:
        cpt_file = output_dir / f"{domain}.cpt"
        try:
            cpt_file.write_text(json.dumps(list(baseline_checkpoints)))
            result.steps.append("restored checkpoint list to pre-run state")
        except OSError as exc:  # pragma: no cover - defensive
            result.steps.append(f"could not rewrite {cpt_file}: {exc}")

    # Remove the interrupted run's partial + leaf data from the chain folder, so
    # virtnbdbackup's partial-file guard doesn't block the next inc and no
    # incomplete data lingers. Leaf names are dot-delimited, so a `.N.` match
    # never catches a longer index (`.1.` vs `.10.`).
    if output_dir is not None:
        removed = 0
        patterns = ["*.partial"]
        for name in leaves:
            patterns.append(f"*.{name}.data")
            patterns.append(f"*.{name}.data.*")
        for pattern in patterns:
            for stale in output_dir.glob(pattern):
                try:
                    stale.unlink()
                    removed += 1
                except OSError as exc:  # pragma: no cover - defensive
                    result.steps.append(f"could not remove {stale}: {exc}")
        if removed:
            result.steps.append(f"removed {removed} partial/leaf data file(s)")

    result.chain_intact = True
    return result


def _clear_checkpointdir(checkpoint_dir: Path, result: RecoveryResult) -> None:
    """Empty virtnbdbackup's checkpoint store (keep the dir; drop its contents).

    Best-effort: a missing/unreadable dir is fine (nothing saved yet)."""
    try:
        entries = list(checkpoint_dir.iterdir())
    except OSError:
        return
    removed = 0
    for entry in entries:
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            removed += 1
        except OSError as exc:  # pragma: no cover - defensive
            result.steps.append(f"could not remove {entry}: {exc}")
    if removed:
        result.steps.append(
            f"cleared {removed} stale checkpoint file(s) in {checkpoint_dir}"
        )


def _abort_job(
    virsh_command: str,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
) -> None:
    proc = _virsh(virsh_command, uri, ["domjobabort", domain], runner, record)
    if proc.returncode == 0:
        result.steps.append(f"aborted active job on {domain}")
    # A non-zero rc (no active job) is the common, expected case — not an error.


def _delete_checkpoints(
    virsh_command: str,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
) -> None:
    listing = _virsh(
        virsh_command, uri, ["checkpoint-list", domain, "--name"], runner, record
    )
    if listing.returncode != 0:
        return
    names = [
        line.strip()
        for line in listing.stdout.splitlines()
        if line.strip().startswith(_CHECKPOINT_PREFIX)
    ]
    for name in names:
        # Real delete (no --metadata): libvirt removes the checkpoint AND its
        # qcow2 dirty bitmap. Metadata-only would strand the bitmap, and the
        # next full — recreating the same checkpoint name — would then fail with
        # "Bitmap already exists". We abandon the chain on recovery, so removing
        # the bitmap is safe.
        proc = _virsh(
            virsh_command,
            uri,
            ["checkpoint-delete", domain, "--checkpointname", name],
            runner,
            record,
        )
        if proc.returncode == 0:
            result.steps.append(f"deleted checkpoint {name}")
            continue
        # An inconsistent checkpoint can't be fully deleted; at least drop
        # libvirt's record so it stops tracking a stale entry. Any bitmap left
        # behind is swept up by _clear_backup_bitmaps.
        meta = _virsh(
            virsh_command,
            uri,
            ["checkpoint-delete", domain, "--checkpointname", name, "--metadata"],
            runner,
            record,
        )
        if meta.returncode == 0:
            result.steps.append(f"deleted checkpoint metadata {name}")


def _run_recorded(
    runner: Runner, record: Recorder | None, argv: list[str]
) -> subprocess.CompletedProcess[str]:
    """Run a non-virsh command (qemu-img, ssh) through the runner + record hook."""
    if record is not None:
        record(argv)
    return runner(argv)


def _clear_backup_bitmaps(
    virsh_command: str,
    hv: Hypervisor,
    uri: str,
    domain: str,
    state: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
    *,
    ssh_dir: Path | None,
) -> None:
    """Remove any dangling `virtnbdbackup.*` dirty bitmap from the domain's disks.

    A dangling bitmap (present in the qcow2 but with no libvirt checkpoint) makes
    the next full collide ("Bitmap already exists"). Live on a running domain via
    QMP (no downtime); offline via qemu-img when it is shut off. Best-effort — a
    bitmap that can't be reached is left for manual cleanup (the failure hint).
    """
    if state == "running":
        _clear_bitmaps_live(virsh_command, uri, domain, runner, record, result)
    else:
        _clear_bitmaps_offline(
            virsh_command, hv, uri, domain, runner, record, result, ssh_dir
        )


def _backup_bitmaps(query_block: dict) -> list[tuple[str, str]]:
    """(node-name, bitmap) pairs for `virtnbdbackup.*` bitmaps in a query-block reply."""
    pairs: list[tuple[str, str]] = []
    for dev in query_block.get("return", []) or []:
        inserted = dev.get("inserted") or {}
        node = inserted.get("node-name")
        for bitmap in inserted.get("dirty-bitmaps", []) or []:
            name = bitmap.get("name", "")
            if node and name.startswith(_CHECKPOINT_PREFIX):
                pairs.append((node, name))
    return pairs


def _clear_bitmaps_live(
    virsh_command: str,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
) -> None:
    proc = _virsh(
        virsh_command,
        uri,
        ["qemu-monitor-command", domain, _QUERY_BLOCK],
        runner,
        record,
    )
    if proc.returncode != 0:
        return
    try:
        data = json.loads(proc.stdout)
    except (ValueError, TypeError):
        return
    for node, name in _backup_bitmaps(data):
        cmd = json.dumps(
            {
                "execute": "block-dirty-bitmap-remove",
                "arguments": {"node": node, "name": name},
            }
        )
        rm = _virsh(
            virsh_command, uri, ["qemu-monitor-command", domain, cmd], runner, record
        )
        if rm.returncode == 0:
            result.steps.append(f"removed dangling bitmap {name} ({node})")


def _disk_images(domblklist: str) -> list[str]:
    """Source paths of `disk` devices from `virsh domblklist --details` output."""
    images: list[str] = []
    for line in domblklist.splitlines():
        cols = line.split()
        # Columns: Type Device Target Source. Keep file/block *disks* with a path.
        if len(cols) >= 4 and cols[1] == "disk" and cols[3] not in ("-", ""):
            images.append(cols[3])
    return images


def _image_bitmaps(qemu_img_info: dict) -> list[str]:
    """`virtnbdbackup.*` bitmap names from `qemu-img info --output=json`."""
    data = (qemu_img_info.get("format-specific") or {}).get("data") or {}
    return [
        b.get("name", "")
        for b in data.get("bitmaps", []) or []
        if b.get("name", "").startswith(_CHECKPOINT_PREFIX)
    ]


def _qemu_img_prefix(hv: Hypervisor, ssh_dir: Path | None) -> list[str] | None:
    """Command prefix to run qemu-img on the hypervisor: [] local, ssh wrapper for
    a `+ssh` URI, or None when a remote run can't be set up (→ manual cleanup)."""
    target = hostkeys.ssh_target(hv)
    if target is None:
        return []  # local hypervisor — run qemu-img directly
    if ssh_dir is None:
        return None
    key = hostkeys.private_key(ssh_dir)
    if key is None:
        return None
    host, port = target
    user = urlsplit(hv.uri.format(fqdn=hv.fqdn or "")).username
    dest = f"{user}@{host}" if user else host
    return [
        "ssh",
        "-p",
        str(port),
        "-i",
        str(key),
        "-o",
        f"UserKnownHostsFile={ssh_dir / hostkeys.KNOWN_HOSTS_NAME}",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "BatchMode=yes",
        "--",
        dest,  # stop option parsing: dest is never read as a flag
    ]


def _qemu_img_argv(prefix: list[str], args: list[str]) -> list[str]:
    """qemu-img argv for `prefix`. Locally this is a plain execve; over ssh the
    trailing words are joined by a remote *shell*, so quote them — disk paths
    come from the domain XML, not from us."""
    if not prefix:
        return ["qemu-img", *args]
    return [*prefix, shlex.join(["qemu-img", *args])]


def _clear_bitmaps_offline(
    virsh_command: str,
    hv: Hypervisor,
    uri: str,
    domain: str,
    runner: Runner,
    record: Recorder | None,
    result: RecoveryResult,
    ssh_dir: Path | None,
) -> None:
    listing = _virsh(
        virsh_command, uri, ["domblklist", domain, "--details"], runner, record
    )
    if listing.returncode != 0:
        return
    images = _disk_images(listing.stdout)
    if not images:
        return
    prefix = _qemu_img_prefix(hv, ssh_dir)
    if prefix is None:
        result.steps.append(
            "skipped offline bitmap cleanup (no ssh key/target); if a backup "
            "fails with 'Bitmap already exists', remove the virtnbdbackup.* "
            "bitmap manually with 'qemu-img bitmap --remove'"
        )
        return
    for path in images:
        info = _run_recorded(
            runner, record, _qemu_img_argv(prefix, ["info", "--output=json", path])
        )
        if info.returncode != 0:
            continue
        try:
            meta = json.loads(info.stdout)
        except (ValueError, TypeError):
            continue
        for name in _image_bitmaps(meta):
            rm = _run_recorded(
                runner,
                record,
                _qemu_img_argv(prefix, ["bitmap", "--remove", path, name]),
            )
            if rm.returncode == 0:
                result.steps.append(f"removed dangling bitmap {name} from {path}")


def _clear_scratch(scratch_dir: Path, result: RecoveryResult) -> None:
    try:
        stale = list(scratch_dir.glob(f"{_CHECKPOINT_PREFIX}.*"))
    except OSError:  # pragma: no cover - defensive
        return
    for entry in stale:
        try:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
            result.steps.append(f"removed stale scratch {entry}")
        except OSError as exc:  # pragma: no cover - defensive
            result.steps.append(f"could not remove {entry}: {exc}")
