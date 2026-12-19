"""The metrics half of `JobManager`, as a mixin.

Recording a job's resource samples, coarse summary, chain sizes and the per-VM
`vm_state` read-model. Split out so `manager.py` keeps only the scheduling and
process-lifecycle core; `JobManager` mixes this in, so `self` is the same object
and nothing here is called from anywhere else.

Everything is best-effort: metrics must never change a job's outcome.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import itertools
import logging
import pathlib
import subprocess
import time
from typing import TYPE_CHECKING, Any

from ..hypervisor import discovery
from ..metrics import resource
from ..metrics.store import MetricsStore
from ..repository import catalog, storage
from ..util import utcnow_iso as _now
from .engine import build_local_chain_argv

if TYPE_CHECKING:
    from .job import Job

logger = logging.getLogger(__name__)

# Resource sampler: poll fast for the first window so sub-interval jobs still
# yield ≥1 sample, then fall back to the configured cadence.
_EARLY_INTERVAL = 1.0
_EARLY_WINDOW = 10.0


def _summed(done: resource.Sample, live: list[resource.Sample]) -> resource.Sample:
    """The ended processes' totals plus the live ones' readings; memory is the
    live processes' together."""
    summed = {
        f.name: getattr(done, f.name) + sum(getattr(s, f.name) for s in live)
        for f in dataclasses.fields(done)
    }
    return resource.Sample(**{**summed, "rss_bytes": sum(s.rss_bytes for s in live)})


def _at_least(s: resource.Sample, kind: str, streamed: int) -> resource.Sample:
    """`s` with the totals a job that streamed `streamed` bytes at least has: in
    from the hypervisor for a backup, out to it for a restore."""
    net = "sock_rx" if kind == "backup" else "sock_tx"
    floors = {f: max(getattr(s, f), streamed) for f in ("rchar", "wchar", net)}
    return dataclasses.replace(s, **floors)


class _ResourceSampler:
    """Samples a running job's process resource counters into the metrics store.

    While the job's data-moving subprocesses (`job.procs`) run, reads each one's
    `/proc/<pid>/io` and socket byte totals every `interval` seconds, appending
    their sum to `resource_samples` and keeping it in memory for the per-job
    summary. `/proc` counters are cumulative from process start, and a job runs
    several processes, in turn or side by side (an RBD backup: one per disk);
    the ended ones' totals are carried along, so the last reading holds the
    run's totals.
    A process is last read some time before it ends, so `stop` adds a reading
    that is no lower than what the job is known to have streamed.
    Best-effort: a failed read is skipped.
    """

    def __init__(
        self,
        job: "Job",
        metrics: MetricsStore,
        interval: float,
        kind: str,
        bus: Any | None = None,
    ) -> None:
        self._job = job
        self._metrics = metrics
        self._interval = max(1.0, interval)
        self._kind = kind
        self._bus = bus
        self._task: asyncio.Task[None] | None = None
        self._t0 = time.monotonic()
        self.duration = 0.0
        self.samples: list[tuple[float, resource.Sample]] = []
        self._last: dict[Any, resource.Sample] = {}  # live process → its last reading
        self._done = resource.Sample()  # totals of the ended processes

    def start(self) -> None:
        self._t0 = time.monotonic()
        self._task = asyncio.create_task(self._loop(), name=f"resource-{self._job.id}")

    async def _loop(self) -> None:
        while True:
            # Sample first, then sleep: the subprocess spawns milliseconds after
            # start(), so a fast early cadence catches jobs shorter than the
            # configured interval (which would otherwise record nothing).
            early = (time.monotonic() - self._t0) < _EARLY_WINDOW
            interval = min(_EARLY_INTERVAL, self._interval) if early else self._interval
            for proc in [p for p in self._last if p.returncode is not None]:
                self._done = _summed(self._done, [self._last.pop(proc)])
            read = False
            for proc in [p for p in self._job.procs if p.returncode is None]:
                s = await asyncio.to_thread(resource.sample, proc.pid)
                if s is not None:
                    self._last[proc] = s
                    read = True
            if read:
                await self._record(_summed(self._done, list(self._last.values())))
            await asyncio.sleep(interval)

    async def _record(self, s: resource.Sample) -> None:
        self.samples.append((time.monotonic(), s))
        row = {
            "ts": _now(),
            "job_id": self._job.id,
            "uuid": self._job.uuid,
            "kind": self._kind,
            "rchar": s.rchar,
            "wchar": s.wchar,
            "read_bytes": s.read_bytes,
            "write_bytes": s.write_bytes,
            "sock_rx": s.sock_rx,
            "sock_tx": s.sock_tx,
            "cpu_seconds": s.cpu_seconds,
            "rss_bytes": s.rss_bytes,
        }
        try:
            await asyncio.to_thread(self._metrics.append_resource, [row])
        except Exception:  # a write failure must never disturb the job
            logger.exception("job %s: resource sample write failed", self._job.id)
        if self._bus is not None:
            self._bus.publish("resource", row)

    async def stop(self) -> None:
        self.duration = time.monotonic() - self._t0
        if self._task is not None:
            self._task.cancel()
            try:
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
            except Exception:
                logger.exception("job %s: sampling failed", self._job.id)
            self._task = None
        # A backup's verify is sampled apart and streams nothing.
        streamed = self._job.streamed_bytes if self._kind != "verify" else 0
        if streamed:
            last = self.samples[-1][1] if self.samples else resource.Sample()
            await self._record(_at_least(last, self._kind, streamed))


class JobMetricsMixin:
    """`JobManager`'s metrics recording. Not usable on its own."""

    def _start_sampler(self, job: Job, kind: str) -> _ResourceSampler | None:
        """Start a resource sampler for this job's process, or None if disabled."""
        if not self._config().config.system.metrics_enabled:
            return None
        metrics = self._metrics()
        if metrics is None:
            return None
        interval = self._config().config.system.metrics_sample_seconds
        sampler = _ResourceSampler(job, metrics, interval, kind, bus=self._bus)
        sampler.start()
        return sampler

    async def _finalize_job_metrics(
        self, job: Job, sampler: _ResourceSampler | None
    ) -> None:
        """Best-effort: vm_state last-backup/-verify, chain sizes, job summary."""
        metrics = self._metrics()
        if metrics is None:
            return
        try:
            if job.kind == "backup":
                await asyncio.to_thread(self._record_last_backup, metrics, job)
            if job.kind == "restore":
                await asyncio.to_thread(self._record_last_restore, metrics, job)
            await asyncio.to_thread(self._record_last_verify, metrics, job)
            chain_sizes: dict[str, Any] | None = None
            if job.kind == "backup" and job.status == "succeeded":
                # Authoritative sizes (dump + stat) — computed once per chain
                # write; every later read is a chain_stats lookup.
                chain_sizes = await asyncio.to_thread(
                    self._record_chain_sizes, metrics, job
                )
            if sampler is not None and job.status == "succeeded":
                row = await asyncio.to_thread(
                    self._record_summary,
                    metrics,
                    job,
                    sampler.samples,
                    sampler.duration,
                    chain_sizes,
                )
                if self._bus is not None:
                    self._bus.publish("summary", row)
        except Exception:  # metrics must never affect the job outcome
            logger.exception("job %s: metrics finalize failed", job.id)

    def _last_host(self, uuid: str) -> str | None:
        """The hypervisor the VM was last seen on: the one to ask first."""
        metrics = self._metrics()
        try:
            row = metrics.get_vm(uuid) if metrics is not None else None
        except Exception:  # pragma: no cover - defensive
            logger.exception("could not read where %s was last seen", uuid)
            return None
        return row["hypervisor"] if row else None

    def _record_discovery(
        self, cluster_name: str, uuid: str, location: "discovery.DomainLocation"
    ) -> None:
        """Best-effort: freshen vm_state discovery cols for a just-located VM."""
        metrics = self._metrics()
        if metrics is None:
            return
        try:
            metrics.upsert_discovery(
                [
                    {
                        "uuid": uuid,
                        "cluster": cluster_name,
                        "name": location.name,
                        "hypervisor": location.hypervisor.name,
                        "state": location.state,
                        "discovered_at": _now(),
                    }
                ]
            )
        except Exception:  # pragma: no cover - defensive
            logger.exception("could not record discovery for %s", uuid)

    @staticmethod
    def _record_last(
        metrics: MetricsStore,
        job: Job,
        kind: str,
        *,
        status: str | None = None,
        level: bool = True,
    ) -> None:
        """Write one `last_{kind}_*` group on the VM's vm_state row."""
        row: dict[str, Any] = {
            "uuid": job.uuid,
            "cluster": job.cluster,
            "name": job.name,
            f"last_{kind}_at": job.ended_at,
            f"last_{kind}_status": status or job.status,
            f"last_{kind}_job_id": job.id,
        }
        if level:
            row[f"last_{kind}_level"] = job.level
        getattr(metrics, f"upsert_last_{kind}")(row)

    @staticmethod
    def _record_last_backup(metrics: MetricsStore, job: Job) -> None:
        JobMetricsMixin._record_last(metrics, job, "backup")
        # `last_backup_at` moves on every terminal backup, so it can't tell
        # "protected" from "failing nightly". Anchor staleness on the last good
        # one instead; `skipped` is good — below-threshold means the existing
        # chain is still current.
        if job.status in ("succeeded", "skipped"):
            metrics.upsert_last_backup_ok(
                {
                    "uuid": job.uuid,
                    "cluster": job.cluster,
                    "name": job.name,
                    "last_backup_ok_at": job.ended_at,
                }
            )

    @staticmethod
    def _record_last_restore(metrics: MetricsStore, job: Job) -> None:
        JobMetricsMixin._record_last(metrics, job, "restore")

    @staticmethod
    def _record_last_verify(metrics: MetricsStore, job: Job) -> None:
        """vm_state last-verify from a standalone verify job or a backup's
        inline verify phase (`succeeded` is only set after that phase passes;
        `verify_failed` marks a clean backup whose verify failed). A backup
        whose VM disabled verify records nothing — no verify ran."""
        if job.kind == "verify":
            status = job.status
        elif job.kind == "backup" and job.status == "succeeded" and job.verify:
            status = "succeeded"
        elif job.kind == "backup" and job.verify_failed:
            status = "failed"
        else:
            return
        JobMetricsMixin._record_last(metrics, job, "verify", status=status, level=False)

    def _record_chain_sizes(
        self, metrics: MetricsStore, job: Job
    ) -> dict[str, Any] | None:
        """Authoritative sizes for the chain this backup wrote (dump + stat).

        Upserts the finalize-owned chain_stats columns (chain totals) and
        returns this job's own delta — an increment's logical/stored bytes are
        the chain totals minus the previous ones, so the per-backup summary
        reflects that run's compression, not the whole chain's.
        """
        out_dir = job.output_dir
        if out_dir is None or job.repository is None:
            return None
        rotation, chain = out_dir.parent.name, out_dir.name
        cfg = self._config()
        argv = build_local_chain_argv(
            cfg.config.runner.restore_command,
            out_dir,
            "dump",
            backup_dir=job.repository_dir or pathlib.Path("/"),
            uuid=job.uuid,
        )
        dump: list[dict[str, Any]] | None = None
        try:
            if job.rbd is not None:
                dump = catalog.rbd_dump(out_dir)
            else:
                result = subprocess.run(
                    argv, capture_output=True, text=True, timeout=600
                )
                if result.returncode == 0:
                    dump = catalog.parse_dump(result.stdout)
                else:
                    logger.warning(
                        "job %s: chain dump exited %d: %s",
                        job.id,
                        result.returncode,
                        (result.stderr or "").strip()[-500:],
                    )
        except OSError, subprocess.SubprocessError:
            logger.warning("job %s: chain dump failed", job.id, exc_info=True)
        stats = catalog.parse_dump_stats(dump)
        logical = stats["logical_bytes"] if stats else None
        stored = catalog.chain_stored_bytes(out_dir)
        # Sizes are recorded as a pair: one without the other skews every ratio
        # and delta computed from the chain's totals.
        if logical is None or stored is None:
            logger.warning(
                "job %s: chain size unknown (logical %s, stored %s); not recorded",
                job.id,
                logical,
                stored,
            )
            return None
        prev = metrics.get_chain(job.repository, job.uuid, rotation, chain)
        metrics.upsert_chain_sizes(
            {
                "repository": job.repository,
                "uuid": job.uuid,
                "rotation": rotation,
                "chain": chain,
                "logical_bytes": logical,
                "stored_bytes": stored,
                "compression_ratio": (logical / stored if logical and stored else None),
                "computed_at": _now(),
            }
        )

        # This run's share: the growth since the previous pair, or the whole
        # chain when there is no usable previous pair.
        before_l = prev.get("logical_bytes") if prev else None
        before_s = prev.get("stored_bytes") if prev else None
        if (
            isinstance(before_l, int)
            and isinstance(before_s, int)
            and 0 < before_l <= logical
            and 0 < before_s <= stored
        ):
            job_logical, job_stored = logical - before_l, stored - before_s
        else:
            job_logical, job_stored = logical, stored
        return {
            "logical_bytes": job_logical,
            "stored_bytes": job_stored,
            "compression_ratio": (
                job_logical / job_stored if job_logical and job_stored else None
            ),
        }

    @staticmethod
    def _record_summary(
        metrics: MetricsStore,
        job: Job,
        samples: "list[tuple[float, resource.Sample]]",
        duration: float,
        chain_sizes: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Compute + store one coarse per-job aggregate from the fine samples.

        Disk bytes are physical block counters on a local repo, or the
        syscall-minus-socket approximation on a network share. Byte totals come
        from the last (cumulative) sample; peak from the max inter-sample rate.
        `chain_sizes` (backups only) carries this run's authoritative
        logical/stored bytes + compression from the chain dump. Returns the
        recorded row (for SSE fan-out).
        """
        fs = storage.filesystem_info(job.repository_dir or "/")
        net_in = net_out = disk_read = disk_write = 0
        peak_disk_write = peak_net = 0.0
        if samples:
            _, last = samples[-1]
            net_in, net_out = last.sock_rx, last.sock_tx
            if fs.block_io:
                disk_read, disk_write = last.read_bytes, last.write_bytes
            else:
                disk_read = max(0, last.rchar - last.sock_rx)
                disk_write = max(0, last.wchar - last.sock_tx)
            for prev, cur in itertools.pairwise(samples):
                dt = cur[0] - prev[0]
                if dt > 0:
                    if fs.block_io:
                        dw = cur[1].write_bytes - prev[1].write_bytes
                    else:
                        dw = (cur[1].wchar - cur[1].sock_tx) - (
                            prev[1].wchar - prev[1].sock_tx
                        )
                    dn = (cur[1].sock_rx + cur[1].sock_tx) - (
                        prev[1].sock_rx + prev[1].sock_tx
                    )
                    peak_disk_write = max(peak_disk_write, max(0.0, dw) / dt)
                    peak_net = max(peak_net, max(0.0, dn) / dt)
        sizes = chain_sizes or {}
        # A short job (<2 samples) records no rate and maybe no totals; fall back
        # to the chain dump's authoritative bytes so the summary tiles aren't 0.
        if not disk_write and sizes.get("stored_bytes"):
            disk_write = sizes["stored_bytes"]
        if not net_in and sizes.get("logical_bytes"):
            net_in = sizes["logical_bytes"]
        avg_disk_write = disk_write / duration if duration > 0 else 0.0
        avg_net = (net_in + net_out) / duration if duration > 0 else 0.0
        # Verify time for this run: the stamped `verify` phase(s) — a backup's
        # inline verify or a standalone verify job. None when no verify ran.
        verify_seconds = sum(
            c["duration_seconds"]
            for c in job.commands
            if c.get("phase") == "verify" and c.get("duration_seconds") is not None
        )
        ran_verify = any(c.get("phase") == "verify" for c in job.commands)
        row = {
            "job_id": job.id,
            "uuid": job.uuid,
            "repository": job.repository,
            "level": job.level,
            "kind": job.kind,
            "ts": job.ended_at,
            "duration_seconds": duration,
            "fstype": fs.fstype,
            "block_io": 1 if fs.block_io else 0,
            "net_in_bytes": net_in,
            "net_out_bytes": net_out,
            "disk_read_bytes": disk_read,
            "disk_write_bytes": disk_write,
            "avg_disk_write_bps": avg_disk_write,
            "peak_disk_write_bps": peak_disk_write,
            "avg_net_bps": avg_net,
            "peak_net_bps": peak_net,
            "logical_bytes": sizes.get("logical_bytes"),
            "stored_bytes": sizes.get("stored_bytes"),
            "compression_ratio": sizes.get("compression_ratio"),
            "verify_seconds": verify_seconds if ran_verify else None,
        }
        metrics.record_summary(row)
        return row

    def backfill_last_backup(self) -> int:
        """Seed vm_state last-backup from job history for VMs missing it.

        Makes the VMs list correct on a fresh metrics DB without waiting for the
        next backup. Only fills VMs that have no last-backup recorded yet.
        """
        metrics = self._metrics()
        store = self._job_store()
        if metrics is None or store is None:
            return 0
        count = 0
        for cluster in self._config().clusters:
            for vm in cluster.vms:
                existing = metrics.get_vm(vm.uuid)
                if existing and existing.get("last_backup_at"):
                    continue
                rows = store.query(uuid=vm.uuid, kind="backup", limit=1)
                if not rows:
                    continue
                r = rows[0]
                metrics.upsert_last_backup(
                    {
                        "uuid": vm.uuid,
                        "cluster": cluster.name,
                        "name": vm.name,
                        "last_backup_at": r.get("ended_at") or r.get("created_at"),
                        "last_backup_status": r.get("status"),
                        "last_backup_level": r.get("level"),
                        "last_backup_job_id": r.get("id"),
                    }
                )
                count += 1
        return count
