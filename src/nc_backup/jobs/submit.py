"""Taking jobs on for `JobManager`, as a mixin: a backup, restore or verify is
checked, planned and queued here; `manager.py` runs it."""

from __future__ import annotations

import asyncio
import datetime
import functools
import json
import logging
import pathlib
import platform
import uuid as uuidlib
import xml.etree.ElementTree as ET
from collections.abc import Callable, Coroutine
from dataclasses import replace
from typing import Any, TextIO
from urllib.parse import urlsplit

from ..config import (
    AppConfig,
    BackupRepository,
    BackupType,
    Cluster,
    Hypervisor,
    Vm,
    qemu_ssh_dir,
    qemu_tls_dir,
)
from ..hypervisor import console, discovery, hostkeys, nics
from ..repository import catalog
from ..util import utcnow_iso as _now
from . import cloudstack as cs_jobs
from .changes import Changes
from .changes import check as check_changes
from .engine import (
    BackupSpec,
    RestoreSpec,
    build_backup_argv,
    build_local_chain_argv,
    build_restore_argv,
    chain_dir_name,
    rotation_dir_name,
)
from .errors import JobError, RestoreRefused, VmReservation
from .job import Job, _Plan, _Skipped
from .rbd import RbdRestore, RbdRun, _Cancelled, rbd_disks

logger = logging.getLogger(__name__)


def _restore_parts(
    *,
    pool: str | None = None,
    rotation: str | None = None,
    chain: str | None = None,
    repository: str | None = None,
    until: str | None = None,
    target_hypervisor: str | None = None,
    mode: str = "define",
    redefine: bool = False,
    disks: list[str] | None = None,
    changes: Changes | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """A restore request as (where its chain is, what the plan takes)."""
    where = {"rotation": rotation, "chain": chain, "repository": repository}
    plan = {
        "pool": pool,
        "until": until,
        "target_hypervisor": target_hypervisor,
        "mode": mode,
        "redefine": redefine,
        "disks": disks or [],
        "changes": changes or Changes(),
    }
    return where, plan


def _restore_job(
    cluster: Cluster,
    vm: Vm,
    mode: str,
    src_repo: BackupRepository,
    is_rbd: bool,
    requested_by: str | None,
) -> Job:
    return Job(
        id=uuidlib.uuid4().hex[:12],
        uuid=vm.uuid,
        name=vm.name,
        cluster=cluster.name,
        kind="restore",
        level=mode,
        engine="rbd" if is_rbd else "virtnbd",
        requested_by=requested_by,
        repository=src_repo.name,
        repository_dir=src_repo.dir,
    )


class JobSubmitMixin:
    """`JobManager`'s submits and their planning. Not usable on its own."""

    # ---- submission --------------------------------------------------------

    async def _accept(
        self,
        work: Coroutine[Any, Any, Any],
        accepted: Callable[[Any], None] | None,
    ) -> Any:
        """Await `work`, a store write and the start of the jobs it stored,
        shielded. The write cannot be recalled once its thread has it, so
        `work` runs to its end though the caller is cancelled, and `shutdown`
        waits for it. `accepted` is told of what started: the caller, who may
        be gone by then, records it there."""

        async def to_the_end() -> Any:
            started = await work
            if accepted is not None:
                accepted(started)
            return started

        task = asyncio.ensure_future(to_the_end())
        self._submissions.add(task)
        task.add_done_callback(self._submissions.discard)
        task.add_done_callback(lambda t: t.cancelled() or t.exception())  # never unread
        return await asyncio.shield(task)

    async def submit_backup(
        self,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        *,
        requested_by: str | None = None,
        skip_reason: Callable[[Exception], str | None] | None = None,
        resumed: dict[str, Any] | None = None,
        job_id: str | None = None,
        recurring: tuple[str, str] | None = None,
        accepted: Callable[[Job], None] | None = None,
    ) -> Job:
        """Queue a backup and return at once. The job itself finds its VM,
        lists its disks and picks its chain (`_plan_backup`): what keeps it
        from starting makes it a failed job, or a skipped one when
        `skip_reason` has a reason for that error. `resumed` is the row of a
        backup a previous process left queued, taken up under its id."""
        # The VM's backups go to its repository (else the default).
        repo = self._config().repository_for(vm)
        job = Job(
            id=resumed["id"] if resumed else job_id or uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=level or str(vm.type),
            requested_level=level,
            requested_by=requested_by,
            repository=repo.name if repo else None,
            repository_dir=repo.dir if repo else None,
            compress=vm.compress,
            compress_level=vm.compress_level,
            compress_chunk_size=vm.compress_chunk_size,
            raw=vm.raw,
            verify=vm.verify,
        )
        if resumed:
            job.created_at = resumed["created_at"]
        # Taken before the first await, so a second submit for the VM is refused.
        self._claim_vm(vm.uuid, job.id)
        self._jobs[job.id] = job

        async def store_and_start() -> Job:
            try:
                # Read before this job is recorded as more than queued, so it
                # tells of the previous one. Off the loop: it's a SQLite read.
                job.last_broken = await asyncio.to_thread(
                    self._last_job_broken, vm.uuid, job.id
                )
                await self._persist_job(job, recurring=recurring)
            except BaseException:
                # Whatever stops it must release the VM, or it wedges as "busy".
                self._release_vm(vm.uuid)
                self._jobs.pop(job.id, None)
                raise
            self._emit_event("job.queued", job)
            plan = functools.partial(
                self._plan_backup, job, cluster, vm, level, skip_reason
            )
            job.run_task = asyncio.create_task(
                self._run(job, [], [], "backup", plan=plan)
            )
            return job

        return await self._accept(store_and_start(), accepted)

    async def _plan_backup(
        self,
        job: Job,
        cluster: Cluster,
        vm: Vm,
        level: str | None,
        skip_reason: Callable[[Exception], str | None] | None,
    ) -> _Plan:
        """Find the VM, list its disks, pick the chain and the level and
        estimate the size; fills in the job. What stops it raises JobError, or
        _Skipped when `skip_reason` has a reason."""
        cfg = self._config()
        repo_dir = job.repository_dir
        probes: list[list[str]] = []
        try:
            if repo_dir is None:
                raise ValueError("no backup repository is configured")
            location = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
                first=await asyncio.to_thread(self._last_host, vm.uuid),
            )
            self._record_discovery(cluster.name, vm.uuid, location)
            all_disks = await asyncio.to_thread(
                discovery.list_disks,
                location.hypervisor,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
            # "Back up only these disks" → exclude the complement (virtnbdbackup
            # --include is single-disk; --exclude takes a list).
            wanted = set(vm.disks)
            exclude_disks = [d.dev for d in all_disks if wanted and d.dev not in wanted]
            # The disks pick the engine: all Ceph RBD → rbd, none → virtnbd.
            # A VM with both is refused, whatever `disks` selects.
            images = {
                dev: image
                for dev, image in rbd_disks(all_disks).items()
                if dev not in exclude_disks
            }
            now = datetime.datetime.now(datetime.UTC)
            # Was the VM's last run broken? Drives both pre-flight recovery
            # and the new-chain decision.
            preflight = job.last_broken
            spec: BackupSpec | None = None
            run: RbdRun | None = None
            baseline_checkpoints: list[str] = []
            if images:
                output_dir, eff_level, run, reserved = await asyncio.to_thread(
                    self._rbd_plan,
                    vm,
                    level,
                    location.hypervisor,
                    images,
                    now,
                    preflight,
                    repo_dir,
                    probes.append,
                )
            else:
                # An incremental would leave the raw disks it includes behind.
                raw = vm.raw and any(
                    dev not in exclude_disks for dev in discovery.raw_disks(all_disks)
                )
                if raw and level in ("inc", "diff"):
                    raise ValueError(
                        f"a backup of '{vm.uuid}' includes raw disks: full or copy only"
                    )
                # Pick the chain folder + effective level (new full vs continue).
                output_dir, eff_level = await asyncio.to_thread(
                    self._resolve_chain, vm, level, now, preflight, repo_dir, raw=raw
                )
                # For a continuing inc/diff, snapshot the chain's existing
                # checkpoints so a cancel can tell which checkpoint *this* run
                # created and revert only that one (keeping the chain
                # continuable). Full/copy start a fresh chain, so there's nothing
                # to preserve.
                if eff_level in ("inc", "diff"):
                    baseline_checkpoints = self._chain_checkpoints(
                        output_dir, location.name
                    )
                job.nbd_port = self._alloc_port()
                spec = self._build_spec(
                    location.hypervisor,
                    vm,
                    location.name,
                    output_dir,
                    eff_level,
                    job.nbd_port,
                    repo_dir,
                    exclude_disks,
                )
                # Estimate now (not at start) so this job's reservation is counted
                # for backups queued behind it too — see the free-space guard.
                reserved = await self._estimate_backup_size(
                    spec, eff_level, location.hypervisor, vm, exclude_disks, probes
                )
        except Exception as exc:
            reason = skip_reason(exc) if skip_reason is not None else None
            if reason is not None:
                raise _Skipped(reason) from exc
            raise JobError(f"failed to start: {exc}") from exc
        finally:
            for argv in probes:
                self._add_command(job, "discovery", argv)
        job.level = eff_level
        job.engine = "rbd" if run is not None else "virtnbd"
        job.hypervisor = location.hypervisor.name
        job.reserved_bytes = reserved
        job.output_dir = output_dir
        job.rbd = run
        job.baseline_checkpoints = baseline_checkpoints
        self._reservations[job.id] = (job.repository, reserved)
        job.planned = True
        await self._persist_job(job)
        self._emit_event("job.planned", job)
        if spec is None:
            # The RBD phase thaws and cleans up after an interrupted run itself.
            return _Plan(
                [], [output_dir], primary=functools.partial(self._rbd_backup, job)
            )
        return _Plan(
            build_backup_argv(spec),
            [spec.output_dir, spec.checkpoint_dir],
            recover_preflight=preflight,
            nbd_host=spec.nbd_ip,
        )

    async def resume_queued(self, config: Callable[[], AppConfig]) -> None:
        """Take up the backups a previous process left queued. One whose VM
        `config` no longer holds ends as interrupted."""
        store = await asyncio.to_thread(self._job_store)
        if store is None:
            return
        for row in await asyncio.to_thread(store.queued_backups):
            clusters = config().clusters
            cluster = next((c for c in clusters if c.name == row["cluster"]), None)
            vms = cluster.vms if cluster else []
            vm = next((v for v in vms if v.uuid == row["uuid"]), None)
            try:
                if cluster is None or vm is None:
                    raise ValueError("the VM is no longer configured")
                await self.submit_backup(
                    cluster,
                    vm,
                    row["requested_level"],
                    requested_by=row["requested_by"],
                    resumed=row,
                )
            except Exception as exc:
                logger.warning("queued backup %s not resumed: %s", row["id"], exc)
                ended = {"status": "interrupted", "ended_at": _now()}
                await asyncio.to_thread(
                    store.upsert, row | ended | {"error": f"not resumed: {exc}"}
                )

    async def record_skipped_backup(
        self,
        cluster: Cluster,
        vm: Vm,
        reason: str,
        *,
        requested_by: str | None = None,
        recurring: tuple[str, str] | None = None,
        job_id: str | None = None,
    ) -> Job:
        """Record a backup that was intentionally not run as a `skipped` job.

        Used for *scheduled* runs the scheduler declines to start (e.g. a backup
        is already running for the VM): without a record the skip would be
        invisible in history. Unlike a failure it sends no alert — nothing went
        wrong. Manual API submissions get a 409 instead and don't come here.
        """
        job = Job(
            id=job_id or uuidlib.uuid4().hex[:12],
            uuid=vm.uuid,
            name=vm.name,
            cluster=cluster.name,
            kind="backup",
            level=str(vm.type),
            status="skipped",
            requested_by=requested_by,
            ended_at=_now(),  # never started; created_at/ended_at bound it
            error=reason,
        )
        self._jobs[job.id] = job
        try:
            await self._persist_job(job, recurring=recurring)
        except Exception:  # pragma: no cover - defensive
            logger.exception("job %s: could not persist skipped backup", job.id)
        self._emit_event("job.finished", job)
        job.done.set()
        self._evict_finished()
        return job

    def _restore_request(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        pool: str | None,
        rotation: str | None,
        chain: str | None,
        repository: str | None,
        until: str | None,
        target_hypervisor: str | None,
        mode: str,
        redefine: bool,
        disks: list[str],
        changes: Changes,
    ) -> tuple[BackupRepository, str, str, bool, dict[str, str]]:
        """What the request and the repository show of a restore: its
        repository, rotation and chain, whether it is an RBD chain and, for a
        hand-over of files, target dev → file name. Raises ValueError. Stats
        directories: off the loop."""
        cloud = mode in cs_jobs.MODES
        zone = cluster.cloudstack is not None
        if cloud and not zone:
            raise ValueError(
                f"mode '{mode}' takes a CloudStack zone, which cluster "
                f"'{cluster.name}' is not"
            )
        if mode == "define" and zone:
            # A domain defined behind CloudStack's back is no VM of its own.
            raise ValueError(
                f"cluster '{cluster.name}' is a CloudStack zone: restore with "
                f"mode {', '.join(cs_jobs.MODES)} or files_only"
            )
        if mode == "new_vm" and disks:
            raise ValueError("mode 'new_vm' restores every disk")
        check_changes(changes, mode, zone=zone, redefine=redefine)
        hvs = cluster.hypervisors
        if not hvs:
            raise ValueError(f"cluster '{cluster.name}' has no hypervisors")
        if target_hypervisor and all(h.name != target_hypervisor for h in hvs):
            raise ValueError(
                f"unknown hypervisor '{target_hypervisor}' in cluster '{cluster.name}'"
            )
        src_repo, rot, ch = self._resolve_restore_target(
            vm.uuid, rotation, chain, repository
        )
        chain_dir = catalog.chain_path(src_repo.dir, vm.uuid, rot, ch)
        is_rbd = catalog.chain_engine(chain_dir) == "rbd"
        # virtnbdrestore applies the whole chain for a point it does not find.
        if until is not None and not catalog.is_restore_point(
            src_repo.dir, vm.uuid, rot, ch, until
        ):
            raise ValueError(f"unknown restore point {until!r} for this chain")
        restored = disks or catalog.chain_disks(p.name for p in chain_dir.iterdir())
        for dev in changes.pools:
            if dev not in restored:
                raise ValueError(f"'pools' names disk '{dev}', which is not restored")
        if changes.nics is not None and mode == "define":
            xml = catalog.saved_definition(chain_dir, until)
            try:
                nics.rewrite(xml, nics.parse(xml), changes.libvirt_nics() or [])
            except ET.ParseError as exc:
                raise ValueError(f"no usable VM definition saved: {exc}") from None
        files: dict[str, str] = {}
        if not is_rbd:
            into = {changes.pools.get(dev, pool) for dev in restored}
            if None in into:
                raise ValueError("'pool' is required to restore this chain")
            if mode == "define" and len(into) > 1:
                raise ValueError("the file disks of a defined VM go to one pool")
            if not catalog._components_safe(vm.uuid):
                raise ValueError(f"unsafe VM uuid '{vm.uuid}'")
            if mode == "define" and vm.raw and self._chain_has_raw_disks(chain_dir):
                # virtnbdrestore copies them but leaves the copy's
                # definition on the source VM's own disk files.
                raise ValueError(
                    "this backup has raw disks: restore it with mode files_only"
                )
            if cloud:
                files = cs_jobs.restored_files(chain_dir, until, disks)
        return src_repo, rot, ch, is_rbd, files

    async def submit_restore(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        requested_by: str | None = None,
        dry_run: bool = False,
        accepted: Callable[[Job], None] | None = None,
        **request: Any,
    ) -> Job:
        """Queue a restore and return at once; `request` is what
        `_restore_parts` reads. What the request and the repository show is
        checked here (ValueError); the hypervisor and CloudStack are asked in
        the job, by `_plan_restore`. With `dry_run` nothing is queued: the plan
        is made at once, its refusal raised (ValueError, JobError), and the job
        returned is not kept."""
        if not dry_run:
            (job,) = await self.submit_restores(
                [(cluster, vm, request)],
                requested_by,
                accepted and (lambda jobs: accepted(jobs[0])),
            )
            return job
        where, plan = _restore_parts(**request)
        src_repo, rot, ch, is_rbd, files = await asyncio.to_thread(
            functools.partial(self._restore_request, cluster, vm, **where, **plan)
        )
        job = _restore_job(cluster, vm, plan["mode"], src_repo, is_rbd, requested_by)
        await self._plan_restore(
            job, cluster, vm, (rot, ch), files=files, dry_run=True, **plan
        )
        return job

    async def submit_restores(
        self,
        requests: list[tuple[Cluster, Vm, dict[str, Any]]],
        requested_by: str | None = None,
        accepted: Callable[[list[Job]], None] | None = None,
    ) -> list[Job]:
        """Queue one restore per (cluster, VM, request), all or none. Every VM
        is reserved (JobConflict) and every request checked (RestoreRefused)
        before the jobs are stored in one write; only then do they start. A
        failure before that frees every VM and leaves no job."""
        claimed: list[str] = []
        ready: list[tuple[Job, functools.partial]] = []
        try:
            for _, vm, _ in requests:
                self._claim_vm(vm.uuid, VmReservation.PENDING)
                claimed.append(vm.uuid)
            for cluster, vm, request in requests:
                where, plan = _restore_parts(**request)
                try:
                    src_repo, rot, ch, is_rbd, files = await asyncio.to_thread(
                        functools.partial(
                            self._restore_request, cluster, vm, **where, **plan
                        )
                    )
                except ValueError as exc:
                    raise RestoreRefused(vm.uuid, str(exc)) from exc
                job = _restore_job(
                    cluster, vm, plan["mode"], src_repo, is_rbd, requested_by
                )
                # As for a backup: tells of the job before this one.
                job.last_broken = await asyncio.to_thread(
                    self._last_job_broken, vm.uuid, job.id
                )
                planned = functools.partial(
                    self._plan_restore, job, cluster, vm, (rot, ch), files=files, **plan
                )
                ready.append((job, planned))
        except BaseException:
            # See submit_backup: release the VMs even on cancellation.
            for uuid in claimed:
                self._release_vm(uuid)
            raise
        return await self._accept(self._store_and_start_restores(ready), accepted)

    async def _store_and_start_restores(
        self, ready: list[tuple[Job, functools.partial]]
    ) -> list[Job]:
        jobs = [job for job, _ in ready]
        try:
            await self._persist_jobs(jobs)
        except BaseException:
            for job in jobs:
                self._release_vm(job.uuid)
            raise
        for job, planned in ready:
            self._jobs[job.id] = job
            self._active[job.uuid] = job.id
            self._emit_event("job.queued", job)
            job.run_task = asyncio.create_task(
                self._run(job, [], [], "restore", plan=planned)
            )
        return jobs

    async def _plan_restore(
        self,
        job: Job,
        cluster: Cluster,
        vm: Vm,
        point: tuple[str, str],
        *,
        pool: str | None,
        until: str | None,
        target_hypervisor: str | None,
        mode: str,
        redefine: bool,
        disks: list[str],
        changes: Changes,
        files: dict[str, str],
        dry_run: bool = False,
    ) -> _Plan:
        """Pick the hypervisor, check its storage pools and networks and, for a
        hand-over, CloudStack; fills in the job. What stops it raises JobError.
        `dry_run` takes no port and leaves the job as it is."""
        cfg = self._config()
        cloud = mode in cs_jobs.MODES
        define = mode == "define"
        rot, ch = point
        repo_dir = job.repository_dir
        assert repo_dir is not None
        chain_dir = catalog.chain_path(repo_dir, vm.uuid, rot, ch)
        probes: list[list[str]] = []
        handover: cs_jobs.CloudStackRestore | None = None
        volumes: dict[str, tuple[str, str]] = {}
        staged: dict[pathlib.Path, pathlib.Path] = {}
        rbd_plan: RbdRestore | None = None
        finish: Any = None
        defined: str | None = None  # the domain a `define` makes
        chosen = changes.libvirt_nics() if define else None
        try:
            hv = await self._restore_target(cluster, vm, target_hypervisor, cfg, probes)
            # A restore only writes into an active libvirt storage pool of the
            # target hypervisor (asked over ssh, so off the loop).
            asked: Any = functools.partial(
                asyncio.to_thread,
                hv=hv,
                virsh_command=cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
            )
            if define and changes.name:
                await asyncio.to_thread(
                    self._name_free, hv, changes.name, probes.append
                )
            if chosen:
                found = await asked(nics.host_networks)
                chosen = nics.on_host(chosen, found, hv.name)
            if job.engine == "rbd":
                # A libvirt rbd pool's Ceph pool takes the images. A disk
                # without one goes to its own Ceph pool.
                rbd_pools = await asked(discovery.list_pools, kind="rbd")
                rbd_plan = await asyncio.to_thread(
                    self._rbd_restore_plan,
                    hv,
                    repo_dir,
                    vm.uuid,
                    rot,
                    ch,
                    pool=pool,
                    disk_pools=changes.pools,
                    pools={p.name: p.path for p in rbd_pools if p.active},
                    until=until,
                    name=(changes.name or vm.name or vm.uuid) if define else None,
                    redefine=redefine or bool(changes.name),
                    disks=disks,
                    nics=chosen,
                )
                defined = rbd_plan.name
                if rbd_plan.domain_xml and not redefine:
                    rbd_plan.domain_xml = (
                        console.on_host_default(rbd_plan.domain_xml)
                        or rbd_plan.domain_xml
                    )
                if cloud:
                    # CloudStack's pool id is the libvirt pool's name.
                    storage = {p.path: p.name for p in rbd_pools if p.active}
                    volumes = {
                        dev: (storage[image.pool], image.name)
                        for dev, (image, _) in rbd_plan.disks.items()
                    }
            else:
                restored = disks or catalog.chain_disks(
                    p.name for p in chain_dir.iterdir()
                )
                into = {
                    dev: p for dev in restored if (p := changes.pools.get(dev, pool))
                }
                if not into:
                    raise ValueError("this backup has no disk to restore")
                # Never an arbitrary caller-supplied path: a pool's target
                # dir, with this VM's images in a per-VM subdir under it.
                paths = {
                    name: await asked(discovery.resolve_pool_path, pool=name)
                    for name in sorted(set(into.values()))
                }
                outputs = {dev: paths[p] / vm.uuid for dev, p in into.items()}
                # CloudStack lists a pool's own directory only, and its
                # volumes by a UUID there.
                for dev, name in files.items():
                    listed = str(uuidlib.uuid4())
                    volumes[dev] = (into[dev], listed)
                    staged[outputs[dev] / name] = paths[into[dev]] / listed
                name = None
                if define:
                    base = vm.name or vm.uuid
                    if redefine:
                        name = base  # overwrite the original domain
                    else:
                        # Isolated (default): unique per restore so repeats don't clash.
                        stamp = datetime.datetime.now(datetime.UTC).strftime(
                            "%Y%m%d_%H%M%S"
                        )
                        name = changes.name or f"{base}-restored-{stamp}"
                    finish = self._after_define(
                        job, hv, name, chain_dir, until, chosen, redefine
                    )
                    defined = name
                uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
                restore_ssh_user, restore_ssh_key = self._ssh_credentials(uri)
                job.nbd_port = None if dry_run else self._alloc_port()
                rspec = RestoreSpec(
                    command_template=cfg.config.runner.restore_command,
                    uri=uri,
                    input_dir=chain_dir,
                    output_dir=next(iter(outputs.values())),
                    nbd_ip=hv.nbd_ip or hv.fqdn,
                    nbd_port=job.nbd_port or 0,
                    nbd_tls=hv.nbd_tls,
                    nbd_timeout=cfg.config.runner.nbd_timeout,
                    until=until,
                    define=define,
                    name=name,
                    raw=vm.raw,
                    backup_dir=repo_dir,
                    ssh_dir=qemu_ssh_dir(),
                    hostname=platform.node(),
                    uuid=vm.uuid,
                    ssh_user=restore_ssh_user,
                    ssh_private_key=restore_ssh_key,
                )
                # virtnbdrestore's -d takes one dev and it writes one output
                # dir: chosen disks, or disks for more than one pool, become
                # a run per disk. A define always runs once with every disk.
                if not define and (disks or len(paths) > 1):
                    argvs = [
                        build_restore_argv(
                            replace(rspec, disk=d, output_dir=outputs[d])
                        )
                        for d in into
                    ]
                else:
                    argvs = [build_restore_argv(rspec)]
            if changes.start and defined:
                finish = functools.partial(
                    self._start_defined, job, hv, defined, finish
                )
            if cloud:
                handover = await self._cloudstack_restore_plan(
                    cluster, vm, hv, mode, chain_dir, cfg, volumes, changes, until
                )
                handover.staged = staged
                finish = functools.partial(self._cloudstack_handover, job, handover)
        except Exception as exc:
            raise JobError(f"failed to start: {exc}") from exc
        finally:
            for argv in probes:
                self._add_command(job, "discovery", argv)
        job.hypervisor = hv.name
        if dry_run:
            return _Plan([], [])
        job.planned = True
        await self._persist_job(job)
        self._emit_event("job.planned", job)
        if rbd_plan is not None:
            return _Plan(
                [],
                [],
                primary=functools.partial(self._rbd_restore, job, rbd_plan),
                finish=finish,
            )
        return _Plan(
            argvs[0],
            sorted(set(outputs.values())),
            nbd_host=rspec.nbd_ip,
            extra_phases=argvs[1:],
            finish=finish,
        )

    def _name_free(self, hv: Hypervisor, name: str, record: Any) -> None:
        """Raises ValueError when `hv` has a domain named `name`."""
        if self._rbd_virsh(hv, record, "domuuid", name).returncode == 0:
            raise ValueError(f"hypervisor '{hv.name}' already has a VM named '{name}'")

    def _after_define(
        self,
        job: Job,
        hv: Hypervisor,
        name: str,
        chain_dir: pathlib.Path,
        until: str | None,
        chosen: list[nics.Choice] | None,
        redefine: bool,
    ) -> Any:
        """What is left once virtnbdrestore defined `name`: its NICs connected
        as `chosen`, and a copy's console taken off an address of one host.
        None when nothing is."""
        try:
            xml = catalog.saved_definition(chain_dir, until)
            saved = nics.parse(xml)
            rebind = not redefine and console.on_host_default(xml) is not None
        except ValueError, ET.ParseError:
            if chosen is not None:
                raise
            return None
        if chosen is None and not rebind:
            return None
        return functools.partial(
            self._adjust_defined, job, hv, name, saved, chosen, rebind
        )

    async def _adjust_defined(
        self,
        job: Job,
        hv: Hypervisor,
        name: str,
        saved: list[nics.Nic],
        chosen: list[nics.Choice] | None,
        rebind: bool,
        log_file: TextIO | None,
    ) -> None:
        """After virtnbdrestore defined `name`: see `_after_define`."""

        def adjust(record: Any) -> None:
            args = ("dumpxml", "--inactive", "--security-info", name)
            dumped = self._rbd_virsh(hv, record, *args)
            if dumped.returncode != 0:
                raise JobError(f"virsh dumpxml: {dumped.stderr.strip()}")
            try:
                xml = dumped.stdout
                if chosen is not None:
                    xml = nics.rewrite(xml, saved, chosen)
                if rebind:
                    xml = console.on_host_default(xml) or xml
            except (ValueError, ET.ParseError) as exc:
                raise JobError(f"the VM is defined, its NICs are as saved: {exc}")
            self._rbd_define(hv, xml, record)

        try:
            await self._rbd_thread(job, adjust, phase="restore")
        except _Cancelled:
            return
        if chosen is not None:
            self._say(job, log_file, "[nc-backup] NICs connected as chosen")
        if rebind:
            self._say(
                job, log_file, "[nc-backup] console on the host's default address"
            )

    async def _start_defined(
        self,
        job: Job,
        hv: Hypervisor,
        name: str,
        first: Any,
        log_file: TextIO | None,
    ) -> None:
        """Start the new VM `name`, after `first`: what was left to do once
        it was defined. Not one whose restore logged an error: virtnbdrestore
        before 2.59 exits 0 on a disk it did not write whole."""
        if first is not None:
            await first(log_file)
        if job.logged_error is not None:
            raise JobError(
                f"{name} is defined, not started: the restore reported an "
                f"error: {job.logged_error}"
            )

        def start(record: Any) -> None:
            result = self._rbd_virsh(hv, record, "start", name)
            if result.returncode != 0:
                raise JobError(
                    f"{name} is defined, but did not start: {result.stderr.strip()}"
                )

        try:
            await self._rbd_thread(job, start, phase="restore")
        except _Cancelled:
            return
        self._say(job, log_file, f"[nc-backup] started {name}")

    async def submit_verify(
        self,
        cluster: Cluster,
        vm: Vm,
        *,
        rotation: str | None = None,
        chain: str | None = None,
        repository: str | None = None,
        requested_by: str | None = None,
        accepted: Callable[[Job], None] | None = None,
    ) -> Job:
        """Verify a backup chain on demand (`virtnbdrestore -o verify`; an RBD
        chain's files are checked in-process).

        Runs read-only against the local backup files — no hypervisor, NBD port,
        or output dir. Takes the per-VM lock so it never verifies a chain that a
        backup is still writing; defaults to the newest chain across repositories.
        """
        cfg = self._config()
        self._claim_vm(vm.uuid, VmReservation.PENDING)
        try:
            src_repo, rot, ch = await asyncio.to_thread(
                self._resolve_restore_target, vm.uuid, rotation, chain, repository
            )
            chain_dir = catalog.chain_path(src_repo.dir, vm.uuid, rot, ch)
            argv = build_local_chain_argv(
                cfg.config.runner.restore_command,
                chain_dir,
                "verify",
                backup_dir=src_repo.dir,
                ssh_dir=qemu_ssh_dir(),
                uuid=vm.uuid,
            )
            is_rbd = catalog.chain_engine(chain_dir) == "rbd"
            job = Job(
                id=uuidlib.uuid4().hex[:12],
                uuid=vm.uuid,
                name=vm.name,
                cluster=cluster.name,
                kind="verify",
                engine="rbd" if is_rbd else "virtnbd",
                requested_by=requested_by,
                repository=src_repo.name,
                repository_dir=src_repo.dir,
                level=f"{rot}/{ch}",  # which chain, for display
            )
        except BaseException:
            self._release_vm(vm.uuid)
            raise
        self._jobs[job.id] = job
        self._active[vm.uuid] = job.id

        async def store_and_start() -> Job:
            try:
                await self._persist_job(job)
            except BaseException:
                self._release_vm(vm.uuid)
                self._jobs.pop(job.id, None)
                raise
            self._emit_event("job.queued", job)
            primary = None
            if is_rbd:
                primary = functools.partial(
                    self._rbd_verify_chain, job, src_repo.dir, rot, ch
                )
            job.run_task = asyncio.create_task(
                self._run(job, argv, [], "verify", primary=primary)
            )
            return job

        return await self._accept(store_and_start(), accepted)

    async def list_pools(
        self, hv: Hypervisor, kind: str = "file"
    ) -> "list[discovery.StoragePool]":
        """Storage pools of `kind` on a hypervisor — the valid `pool` choices
        for a restore of a chain of that kind that targets this host."""
        cfg = self._config()
        return await asyncio.to_thread(
            discovery.list_pools,
            hv,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
            kind=kind,
        )

    async def host_networks(self, hv: Hypervisor) -> "list[nics.HostNetwork]":
        """What a restored VM's NICs can connect to on a hypervisor."""
        cfg = self._config()
        return await asyncio.to_thread(
            nics.host_networks,
            hv,
            cfg.config.runner.virsh_command,
            timeout=cfg.config.runner.discovery_timeout,
            ssh_dir=qemu_ssh_dir(),
            tls_dir=qemu_tls_dir(),
        )

    async def _restore_target(
        self,
        cluster: Cluster,
        vm: Vm,
        target: str | None,
        cfg: AppConfig,
        probes: list[list[str]],
    ) -> Hypervisor:
        if target:
            hv = next((h for h in cluster.hypervisors if h.name == target), None)
            if hv is None:
                raise ValueError(
                    f"unknown hypervisor '{target}' in cluster '{cluster.name}'"
                )
            return hv
        if not cluster.hypervisors:
            raise ValueError(f"cluster '{cluster.name}' has no hypervisors")
        # Default to the current owner; a to-be-restored VM often isn't defined
        # anywhere, so fall back to the first hypervisor.
        try:
            location = await asyncio.to_thread(
                discovery.locate,
                cluster.hypervisors,
                vm.uuid,
                cfg.config.runner.virsh_command,
                timeout=cfg.config.runner.discovery_timeout,
                record=probes.append,
                ssh_dir=qemu_ssh_dir(),
                tls_dir=qemu_tls_dir(),
                first=await asyncio.to_thread(self._last_host, vm.uuid),
            )
            return location.hypervisor
        except discovery.DomainNotFound, discovery.DomainAmbiguous:
            return cluster.hypervisors[0]

    def _resolve_restore_target(
        self,
        uuid: str,
        rotation: str | None,
        chain: str | None,
        repository: str | None,
    ) -> tuple["BackupRepository", str, str]:
        """Locate a restore/verify chain across repositories: (repo, rot, ch).

        rotation/chain given → the repository holding that chain (honoring an
        explicit `repository`; error if ambiguous across repos or absent).
        Omitted → the newest chain across ALL repositories.
        """
        cfg = self._config()
        repos = cfg.repositories.repositories
        if not repos:
            raise ValueError("no backup repository is configured")
        if rotation and chain:
            if repository is not None:
                repo = cfg.repositories.repository_by_name(repository)
                if repo is None:
                    raise ValueError(f"unknown repository '{repository}'")
                if not catalog.chain_path(repo.dir, uuid, rotation, chain).is_dir():
                    raise ValueError(
                        f"no such backup chain {rotation}/{chain} in repository "
                        f"'{repository}'"
                    )
                return repo, rotation, chain
            matches = [
                r
                for r in repos
                if catalog.chain_path(r.dir, uuid, rotation, chain).is_dir()
            ]
            if not matches:
                raise ValueError(
                    f"no such backup chain {rotation}/{chain} for VM '{uuid}'"
                )
            if len(matches) > 1:
                names = ", ".join(r.name for r in matches)
                raise ValueError(
                    f"chain {rotation}/{chain} exists in multiple repositories "
                    f"({names}); specify a repository"
                )
            return matches[0], rotation, chain
        if rotation or chain:
            raise ValueError("specify both 'rotation' and 'chain', or neither (latest)")
        chains = catalog.list_chains_all([(r.name, r.dir) for r in repos], uuid)
        if not chains:
            raise ValueError(f"no backups found for VM '{uuid}'")
        top = chains[0]  # newest across all repos
        repo = cfg.repositories.repository_by_name(top["repository"])
        return repo, top["rotation"], top["chain"]

    def _last_job_broken(self, uuid: str, but: str | None = None) -> bool:
        """True if the VM's most recent job, job `but` aside, didn't complete
        cleanly (chain suspect).

        A run that took its own work back (`chain_intact`: a cancel that
        reverted its leaf checkpoint, an RBD run that removed its snapshots)
        is *not* broken: its chain is continuable, so the next backup runs an
        incremental instead of a fresh full.
        """
        store = self._job_store()
        if store is None:
            return False
        last = store.last_backup(uuid, but)
        if last is None:
            return False
        if last["status"] in ("failed", "cancelled") and last.get("chain_intact"):
            return False
        return last["status"] in ("failed", "cancelled", "interrupted")

    def _resolve_chain(
        self,
        vm: Vm,
        level_req: str | None,
        now: datetime.datetime,
        last_broken: bool,
        backup_dir: pathlib.Path,
        engine: str = "virtnbd",
        *,
        raw: bool = False,
    ) -> tuple[pathlib.Path, str]:
        """Choose the chain folder (under `backup_dir`, the VM's repository) +
        effective level.

        A new full (its own chain folder) is started when full/copy is requested,
        for `copy` VMs, when the rotation period has no chain yet, or when the
        VM's last job was broken (`last_broken`, from `_last_job_broken`), or
        when the latest chain was written by the other engine, or when the
        backup includes raw disks (`raw`). Otherwise the
        latest chain is continued (inc).
        """
        period = backup_dir / vm.uuid / rotation_dir_name(vm, now)
        requested = level_req or vm.type.value
        # A copy stands alone: the chain before it is the one to continue.
        chains = sorted(
            p for p in period.glob("*") if p.is_dir() and not any(p.glob("*.copy.data"))
        )
        latest = chains[-1] if chains else None

        new_full = (
            requested in ("full", "copy")
            or vm.type == BackupType.COPY
            or latest is None
            or last_broken
            or raw
        )
        # Compression may change within a chain: every data file says by itself
        # how it is stored. The engine may not.
        if latest is not None and catalog.chain_engine(latest) != engine:
            new_full = True
        if latest is None or new_full:
            output = period / chain_dir_name(now)
            level = (
                requested
                if requested in ("full", "copy")
                else ("copy" if vm.type == BackupType.COPY else "full")
            )
        else:
            output = latest
            level = requested if requested in ("inc", "diff") else "inc"
        return output, level

    @staticmethod
    def _chain_has_raw_disks(chain_dir: pathlib.Path) -> bool:
        """Whether the chain holds data of a raw disk, by the VM definition it
        saved. Without a readable one: assumed so."""
        configs = sorted(chain_dir.glob("vmconfig.*.xml"))
        try:
            disks = discovery.parse_disks(configs[0].read_text())
        except IndexError, OSError, ET.ParseError:
            return True
        return any(
            any(chain_dir.glob(f"{dev}.*.data")) for dev in discovery.raw_disks(disks)
        )

    @staticmethod
    def _chain_checkpoints(output_dir: pathlib.Path, domain: str) -> list[str]:
        """The virtnbdbackup checkpoint names recorded in a chain's `.cpt` file.

        Empty for a missing/unreadable/unexpected file (a fresh or unmarked
        chain) — the caller then treats the whole chain as new-this-run.
        """
        cpt = output_dir / f"{domain}.cpt"
        try:
            data = json.loads(cpt.read_text())
        except OSError, ValueError:
            return []
        if not isinstance(data, list):
            return []
        return [c for c in data if isinstance(c, str)]

    def _build_spec(
        self,
        hv: Hypervisor,
        vm: Vm,
        domain: str,
        output_dir: pathlib.Path,
        level: str,
        nbd_port: int,
        backup_dir: pathlib.Path,
        exclude_disks: list[str] | None = None,
    ) -> BackupSpec:
        # nbd_port is allocated by the caller (inside its try) so a failure
        # anywhere in this build releases it — see submit_backup. backup_dir is
        # the VM's repository dir (checkpoints/backup_dir template derive from it).
        cfg = self._config()
        uri = discovery.resolve_uri(hv, qemu_ssh_dir(), qemu_tls_dir())
        ssh_user, ssh_key = self._ssh_credentials(uri)
        return BackupSpec(
            command_template=cfg.config.runner.backup_command,
            uri=uri,
            domain=domain,
            level=level,
            nbd_ip=hv.nbd_ip or hv.fqdn,
            nbd_port=nbd_port,
            nbd_tls=hv.nbd_tls,
            nbd_timeout=cfg.config.runner.nbd_timeout,
            output_dir=output_dir,
            # A copy is a standalone full with NO checkpoints/bitmaps (all a
            # qcow2-v2 image supports). It must NOT share the per-VM checkpoint
            # store: virtnbdbackup redefines whatever lives there at startup, and a
            # stale or absent bitmap fails that redefine. Give copy its own empty
            # per-backup dir so there is nothing to redefine.
            checkpoint_dir=(
                output_dir / "checkpoints"
                if level == "copy"
                else backup_dir / vm.uuid / "checkpoints"
            ),
            compress=vm.compress,
            compress_level=vm.compress_level,
            compress_chunk_size=vm.compress_chunk_size,
            start_domain=cfg.config.runner.start_domain,
            scratch_dir=cfg.config.runner.scratch_dir,
            backup_dir=backup_dir,
            ssh_dir=qemu_ssh_dir(),
            hostname=platform.node(),
            uuid=vm.uuid,
            raw=vm.raw,
            exclude_disks=exclude_disks or None,
            threshold=vm.threshold,
            ssh_user=ssh_user,
            ssh_private_key=ssh_key,
        )

    def _ssh_credentials(self, uri: str) -> tuple[str | None, str | None]:
        """(ssh_user, ssh_private_key) for this URI, or (None, None) if local.

        virtnbdbackup opens its own paramiko session to move NBD data, independent
        of the libvirt control transport, and that session reads neither the URI's
        userinfo (a `+tls` username is an x509 identity, not an ssh login) nor its
        `keyfile=` — so both must be passed as flags. Remote transports only.
        """
        parts = urlsplit(uri)
        if not parts.scheme.endswith(("+ssh", "+tls")):
            return None, None
        key = hostkeys.private_key(qemu_ssh_dir())
        return parts.username, (str(key) if key is not None else None)

    # ---- recovery & notifications -----------------------------------------

    def _cluster_hypervisors(self, cluster_name: str) -> list[Hypervisor]:
        cluster = next(
            (c for c in self._config().clusters if c.name == cluster_name), None
        )
        return list(cluster.hypervisors) if cluster is not None else []
