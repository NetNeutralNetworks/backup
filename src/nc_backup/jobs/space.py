"""The free-space guard for `JobManager`, as a mixin.

Estimating what a backup will write and refusing it when the repository volume
would drop below `backup.min_free_percent`. Split out of `manager.py`; `JobManager`
mixes it in, so `self` is the same object.
"""

from __future__ import annotations

import asyncio
import logging
import re
import subprocess
from typing import TYPE_CHECKING

from ..config import Hypervisor, Vm, qemu_ssh_dir, qemu_tls_dir
from ..hypervisor import discovery
from ..repository import storage
from .engine import BackupSpec, build_backup_argv, parse_log_records
from .errors import JobError

if TYPE_CHECKING:
    from .manager import Job

logger = logging.getLogger(__name__)


# virtnbdbackup --printonly logs "Estimated checkpoint backup size: [N] Bytes".
_ESTIMATE_RE = re.compile(r"Estimated checkpoint backup size:\s*\[(\d+)\]")


class JobSpaceMixin:
    """`JobManager`'s free-space estimation and guard. Not usable on its own."""

    async def _estimate_backup_size(
        self,
        spec: BackupSpec,
        level: str,
        hv: Hypervisor,
        vm: Vm,
        exclude_disks: list[str],
        probes: list[list[str]],
    ) -> int:
        """Estimate the bytes this backup will write (0 if the guard is off).

        Increments/differentials: ask virtnbdbackup for the dirty-data size
        (`--printonly`). Fulls/copies (or if that fails): sum the included
        disks' on-disk sizes. Best-effort — a failure returns 0 (this job then
        reserves nothing, but the floor still holds against known reservations).
        """
        if self._config().config.backup.min_free_percent <= 0:
            return 0  # guard disabled → skip the (subprocess) estimate entirely
        if level in ("inc", "diff"):
            size = await asyncio.to_thread(self._printonly_estimate, spec)
            if size is not None:
                return size
        return await asyncio.to_thread(
            self._disk_size_estimate, hv, vm.uuid, exclude_disks, probes
        )

    def _printonly_estimate(self, spec: BackupSpec) -> int | None:
        argv = build_backup_argv(spec) + ["--printonly"]
        timeout = self._config().config.runner.discovery_timeout
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("size estimate (--printonly) failed to run: %s", exc)
            return None
        if result.returncode != 0:
            logger.warning(
                "size estimate (--printonly) exited %s: %s",
                result.returncode,
                result.stderr.strip()[:200],
            )
            return None
        for record in parse_log_records(result.stderr):
            if match := _ESTIMATE_RE.search(record.message):
                return int(match.group(1))
        return None

    def _disk_size_estimate(
        self,
        hv: Hypervisor,
        uuid: str,
        exclude_disks: list[str],
        probes: list[list[str]],
    ) -> int:
        cfg = self._config()
        try:
            sizes = discovery.disk_sizes(
                hv,
                uuid,
                cfg.config.runner.virsh_command,
                record=probes.append,
                timeout=cfg.config.runner.discovery_timeout,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
        except Exception as exc:  # best-effort: never block a backup on estimation
            logger.warning("disk size estimate for %s failed: %s", uuid, exc)
            return 0
        excluded = set(exclude_disks)
        return sum(size for dev, size in sizes.items() if dev not in excluded)

    def _check_free_space(self, job: Job) -> None:
        """Refuse a backup that would breach its repository volume's free-space floor.

        Reserves space for this job *and* every other running/queued backup
        WRITING TO THE SAME REPOSITORY, so as they all complete that volume still
        keeps `min_free_percent` free. Raises JobError (→ the job fails with the
        reason) when it wouldn't.
        """
        cfg = self._config()
        backup_dir = job.repository_dir
        min_pct = cfg.config.backup.min_free_percent
        if backup_dir is None or min_pct <= 0:
            return
        try:
            usage = storage.volume_usage(backup_dir)
        except OSError as exc:  # can't stat → don't block; log it
            logger.warning("job %s: could not stat backup volume: %s", job.id, exc)
            return
        total, free = usage["total_bytes"], usage["free_bytes"]
        # Only reservations for the same repository compete for this volume.
        reserved = sum(
            b for repo, b in self._reservations.values() if repo == job.repository
        )
        floor = total * min_pct / 100.0
        if free - reserved < floor:
            raise JobError(
                f"insufficient free space in repository '{job.repository}' "
                f"({backup_dir}): {free:,} B free, {reserved:,} B reserved for "
                f"running/queued backups, must keep {min_pct:g}% ({floor:,.0f} B) free"
            )
