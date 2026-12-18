"""Per-hypervisor concurrent-backup cap (system.max_concurrent_backups_per_hypervisor)."""

import asyncio

from nc_backup.config import AppConfig
from nc_backup.hypervisor import discovery
from nc_backup.hypervisor.discovery import DomainLocation
from nc_backup.jobs.manager import JobManager


def _slow_stub(tmp_path):
    """A backup that starts, then blocks *indefinitely* until torn down.

    Blocking forever (vs a fixed sleep) keeps the running/queued state stable for
    the whole test, so the assertions can't miss a transient window under load.
    A cancel's SIGTERM tears it down promptly.
    """
    stub = tmp_path / "vnb-slow"
    stub.write_text("#!/bin/bash\necho running\nwhile true; do sleep 1; done\n")
    stub.chmod(0o755)
    return stub


def _locate_by_map(mapping):
    """discovery.locate that pins each uuid to a named hypervisor."""

    def locate(hypervisors, uuid, *args, **kwargs):
        name = mapping[uuid]
        hv = next(h for h in hypervisors if h.name == name)
        return DomainLocation(hypervisor=hv, name=uuid, state="shut off")

    return locate


def _cfg(tmp_path, hvs, vms, *, per_hv=2):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={
            "backup": {"min_free_percent": 0},
            "runner": {"backup_command": str(_slow_stub(tmp_path))},
            # High global cap so the per-hypervisor cap is the only limiter.
            "system": {
                "max_workers": 10,
                "max_concurrent_backups_per_hypervisor": per_hv,
            },
        },
        clusters=[{"name": "c1", "hypervisors": hvs, "vms": vms}],
    )


async def _wait_until(predicate, timeout=15.0):
    for _ in range(int(timeout / 0.02)):
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def _cancel_all(jm, jobs):
    """Tear down: cancel every job first, *then* await them.

    Cancel-then-await-each would deadlock when a queued job is cancelled before
    the running job holding its (capped) slot — the queued one can't finish until
    that slot frees. Cancelling all first lets the running jobs release their
    slots so the queued ones can drain.
    """
    for j in jobs:
        await jm.cancel(j.id)
    for j in jobs:
        await asyncio.wait_for(j.done.wait(), timeout=15)


def test_third_backup_on_same_hypervisor_queues(tmp_path, monkeypatch):
    """With a cap of 2, a third backup on the same hypervisor stays `queued`
    until a slot frees, then runs."""
    monkeypatch.setattr(
        discovery,
        "locate",
        _locate_by_map(
            {
                "a1a1a1a1-1111-1111-1111-111111111111": "h",
                "a2a2a2a2-2222-2222-2222-222222222222": "h",
                "a3a3a3a3-3333-3333-3333-333333333333": "h",
            }
        ),
    )
    cfg = _cfg(
        tmp_path,
        hvs=[{"name": "h", "fqdn": "h.example.com"}],
        vms=[
            {"uuid": u, "type": "copy"}
            for u in (
                "a1a1a1a1-1111-1111-1111-111111111111",
                "a2a2a2a2-2222-2222-2222-222222222222",
                "a3a3a3a3-3333-3333-3333-333333333333",
            )
        ],
        per_hv=2,
    )

    async def scenario():
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, "copy") for vm in cluster.vms]
        assert await _wait_until(
            lambda: (
                sum(j.status == "running" for j in jobs) == 2
                and sum(j.status == "queued" for j in jobs) == 1
            )
        ), [j.status for j in jobs]
        third = next(j for j in jobs if j.status == "queued")
        # Free the two running slots → the queued backup starts.
        for j in [j for j in jobs if j.status == "running"]:
            await jm.cancel(j.id)
        assert await _wait_until(lambda: third.status == "running"), third.status
        await _cancel_all(jm, jobs)

    asyncio.run(scenario())


def test_a_raised_limit_lets_a_queued_backup_in_without_a_restart(
    tmp_path, monkeypatch
):
    uuids = [f"a{n}a{n}a{n}a{n}-1111-1111-1111-111111111111" for n in (1, 2)]
    monkeypatch.setattr(discovery, "locate", _locate_by_map({u: "hvA" for u in uuids}))
    cfg = [
        _cfg(
            tmp_path,
            [{"name": "hvA", "fqdn": "a.example.com"}],
            [{"uuid": u, "type": "copy"} for u in uuids],
            per_hv=1,
        )
    ]

    async def scenario():
        jm = JobManager(lambda: cfg[0])
        cluster = cfg[0].clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, "copy") for vm in cluster.vms]
        assert await _wait_until(
            lambda: sorted(j.status for j in jobs) == ["queued", "running"]
        ), [j.status for j in jobs]

        data = cfg[0].model_dump(mode="json")
        data["config"]["system"]["max_concurrent_backups_per_hypervisor"] = 2
        cfg[0] = AppConfig.model_validate(data)
        jm.limits_changed()
        assert await _wait_until(lambda: all(j.status == "running" for j in jobs))
        await _cancel_all(jm, jobs)

    asyncio.run(scenario())


def test_backups_on_different_hypervisors_run_concurrently(tmp_path, monkeypatch):
    """A cap of 1 per hypervisor still lets two hypervisors run a backup each at
    the same time (the cap is per-hypervisor, not global)."""
    monkeypatch.setattr(
        discovery,
        "locate",
        _locate_by_map(
            {
                "a1a1a1a1-1111-1111-1111-111111111111": "h1",
                "a2a2a2a2-2222-2222-2222-222222222222": "h2",
            }
        ),
    )
    cfg = _cfg(
        tmp_path,
        hvs=[
            {"name": "h1", "fqdn": "h1.example.com"},
            {"name": "h2", "fqdn": "h2.example.com"},
        ],
        vms=[
            {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"},
            {"uuid": "a2a2a2a2-2222-2222-2222-222222222222", "type": "copy"},
        ],
        per_hv=1,
    )

    async def scenario():
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, "copy") for vm in cluster.vms]
        assert await _wait_until(
            lambda: sum(j.status == "running" for j in jobs) == 2
        ), [j.status for j in jobs]
        await _cancel_all(jm, jobs)

    asyncio.run(scenario())


def test_per_hypervisor_override_is_honored(tmp_path, monkeypatch):
    """A hypervisor's own max_concurrent_backups overrides the system default."""
    monkeypatch.setattr(
        discovery,
        "locate",
        _locate_by_map(
            {
                "a1a1a1a1-1111-1111-1111-111111111111": "h",
                "a2a2a2a2-2222-2222-2222-222222222222": "h",
            }
        ),
    )
    cfg = _cfg(
        tmp_path,
        hvs=[{"name": "h", "fqdn": "h.example.com", "max_concurrent_backups": 1}],
        vms=[
            {"uuid": "a1a1a1a1-1111-1111-1111-111111111111", "type": "copy"},
            {"uuid": "a2a2a2a2-2222-2222-2222-222222222222", "type": "copy"},
        ],
        per_hv=2,  # system default 2, but the hv caps itself at 1
    )

    async def scenario():
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, "copy") for vm in cluster.vms]
        assert await _wait_until(
            lambda: (
                sum(j.status == "running" for j in jobs) == 1
                and sum(j.status == "queued" for j in jobs) == 1
            )
        ), [j.status for j in jobs]
        await _cancel_all(jm, jobs)

    asyncio.run(scenario())


# ---- per-repository concurrent-backup cap -----------------------------------


def _cfg_repos(tmp_path):
    return AppConfig(
        config={
            "runner": {"backup_command": str(_slow_stub(tmp_path))},
            "system": {"max_workers": 10, "max_concurrent_backups_per_hypervisor": 10},
            "backup": {"min_free_percent": 0},
        },
        repositories={
            "default_repository": "A",
            "repositories": [
                {"name": "A", "dir": str(tmp_path / "A"), "max_concurrent": 1},
                {"name": "B", "dir": str(tmp_path / "B"), "max_concurrent": 1},
            ],
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "h", "fqdn": "h.example.com"}],
                "vms": [
                    {
                        "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                        "type": "copy",
                        "repository": "A",
                    },
                    {
                        "uuid": "a2a2a2a2-2222-2222-2222-222222222222",
                        "type": "copy",
                        "repository": "A",
                    },
                    {
                        "uuid": "a3a3a3a3-3333-3333-3333-333333333333",
                        "type": "copy",
                        "repository": "B",
                    },
                ],
            }
        ],
    )


def test_repository_cap_queues_within_repo_not_across(tmp_path, monkeypatch):
    """A repository's max_concurrent caps backups writing to it; a backup queued
    on a full repository does NOT block a backup to a different repository."""
    monkeypatch.setattr(
        discovery,
        "locate",
        _locate_by_map(
            {
                "a1a1a1a1-1111-1111-1111-111111111111": "h",
                "a2a2a2a2-2222-2222-2222-222222222222": "h",
                "a3a3a3a3-3333-3333-3333-333333333333": "h",
            }
        ),
    )
    cfg = _cfg_repos(tmp_path)

    async def scenario():
        jm = JobManager(lambda: cfg)
        cluster = cfg.clusters[0]
        jobs = [await jm.submit_backup(cluster, vm, "copy") for vm in cluster.vms]
        by = {j.uuid: j for j in jobs}
        # repo A (cap 1): exactly one of a1a1a1a1-1111-1111-1111-111111111111/a2a2a2a2-2222-2222-2222-222222222222 runs, the other queues.
        # repo B (cap 1): a3a3a3a3-3333-3333-3333-333333333333 runs concurrently — a different repo isn't blocked.
        assert await _wait_until(
            lambda: (
                sum(
                    by[u].status == "running"
                    for u in (
                        "a1a1a1a1-1111-1111-1111-111111111111",
                        "a2a2a2a2-2222-2222-2222-222222222222",
                    )
                )
                == 1
                and sum(
                    by[u].status == "queued"
                    for u in (
                        "a1a1a1a1-1111-1111-1111-111111111111",
                        "a2a2a2a2-2222-2222-2222-222222222222",
                    )
                )
                == 1
                and by["a3a3a3a3-3333-3333-3333-333333333333"].status == "running"
            )
        ), [(j.uuid, j.status) for j in jobs]
        await _cancel_all(jm, jobs)

    asyncio.run(scenario())
