"""Metrics / trends read API.

Serves the derived time-series recorded by `metrics.MetricsStore`: per-job
resource series (Disk + Network) for the job page, per-repository and per-VM
usage over time, per-VM backup-speed summaries, and a windowed throughput feed
for the dashboard. All read-only; the data is disposable (never source of truth).
"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/api/v1")


def _store(request: Request) -> Any:
    store = request.app.state.metrics()
    if store is None:
        raise HTTPException(503, "metrics are disabled")
    return store


@router.get("/metrics/jobs/{job_id}")
async def job_metrics(request: Request, job_id: str) -> dict[str, Any]:
    """A job's fine resource series (within 6 mo) plus its coarse summary.

    `block_io`/`fstype` tell the client which disk streams are meaningful:
    physical `read_bytes`/`write_bytes` on a local repo, else the syscall
    approximation. Network is `sock_rx`/`sock_tx`.
    """
    store = _store(request)
    samples, summary = await asyncio.gather(
        asyncio.to_thread(store.resource_series, job_id),
        asyncio.to_thread(store.get_summary, job_id),
    )
    if not samples and summary is None:
        raise HTTPException(404, f"no metrics for job '{job_id}'")
    return {
        "job_id": job_id,
        "samples": samples,
        "summary": summary,
        "block_io": bool(summary["block_io"]) if summary else None,
        "fstype": summary["fstype"] if summary else None,
    }


@router.get("/metrics/repository")
async def repository_latest(request: Request) -> list[dict[str, Any]]:
    """Newest usage point per repository (overview tiles)."""
    store = _store(request)
    return await asyncio.to_thread(store.latest_repository)


@router.get("/metrics/repository/vms/{uuid}")
async def vm_repository_metrics(
    request: Request,
    uuid: str,
    repository: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """A VM's repository-usage over time (VM page)."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.vm_repository_series(
            uuid, repository=repository, since=since, until=until
        )
    )
    return {"uuid": uuid, "samples": samples}


@router.get("/metrics/repository/{name}")
async def repository_metrics(
    request: Request,
    name: str,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """A repository's used/total/free over time (repository page)."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.repository_series(name, since=since, until=until)
    )
    return {"repository": name, "samples": samples}


@router.get("/metrics/backups")
async def recent_backups(request: Request, limit: int = 20) -> dict[str, Any]:
    """The most recent backups across all VMs (backup-performance table)."""
    store = _store(request)
    samples = await asyncio.to_thread(lambda: store.recent_summaries(limit))
    return {"samples": samples}


@router.get("/metrics/backups/{uuid}")
async def backup_metrics(
    request: Request,
    uuid: str,
    since: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """A VM's per-backup speed summaries over time (backup-speed trend)."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.summary_series(uuid, since=since, until=until)
    )
    return {"uuid": uuid, "samples": samples}


@router.get("/metrics/throughput")
async def throughput_window(
    request: Request, since: str | None = None, until: str | None = None
) -> dict[str, Any]:
    """Resource samples across all jobs in a time window (dashboard + per-job
    CPU/memory aggregation)."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.resource_window(since=since, until=until)
    )
    return {"samples": samples}


@router.get("/metrics/host")
async def host_metrics(
    request: Request, since: str | None = None, until: str | None = None
) -> dict[str, Any]:
    """Backup-server CPU% and memory over time."""
    store = _store(request)
    samples = await asyncio.to_thread(
        lambda: store.host_series(since=since, until=until)
    )
    return {"samples": samples}
