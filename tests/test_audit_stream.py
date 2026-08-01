"""The backend audit event stream: recording a row fans it out to subscribers.

Audit rows are appended from sync request handlers (threadpool), so the fan-out
hops to the event loop via call_soon_threadsafe — this exercises that path.
"""

from __future__ import annotations

import asyncio

from nc_backup.config import AppConfig
from nc_backup.jobs import JobManager


def _cfg(tmp_path):
    return AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        config={"system": {"state_dir": str(tmp_path)}},
        clusters=[],
    )


def test_record_audit_broadcasts_to_subscriber(tmp_path):
    async def scenario():
        jm = JobManager(lambda: _cfg(tmp_path))
        received: list[dict] = []

        async def subscribe():
            async for ev in jm.audit_events():
                received.append(ev)
                break  # one event is enough

        task = asyncio.create_task(subscribe())
        await asyncio.sleep(0)  # let the subscriber register its queue + loop

        jm.record_audit(
            "alice", "gateway-assertion", "config.write", target="api", detail="x"
        )
        await asyncio.wait_for(task, timeout=2.0)

        assert received[0]["type"] == "audit"
        row = received[0]["row"]
        assert row["action"] == "config.write"
        assert row["actor"] == "alice"
        assert row["id"] is not None  # carries the origin id for idempotent mirroring

    asyncio.run(scenario())


def test_audit_broadcast_no_subscribers_is_noop(tmp_path):
    # Recording with nobody listening must not raise or block.
    async def scenario():
        jm = JobManager(lambda: _cfg(tmp_path))
        jm.record_audit("bob", "admin-cert", "catalog.purge", target="u1")
        await asyncio.sleep(0)

    asyncio.run(scenario())
