"""MetricsRelay: on-demand upstream refcount lifecycle + scoped fan-out."""

from __future__ import annotations

import asyncio

from nc_backup.management.metrics_relay import MetricsRelay


def _relay(monkeypatch):
    relay = MetricsRelay(
        clients={},
        mint_assertion=lambda sid, user, role: "tok",
        servers=["a", "b"],
        user="gw",
        role="metrics",
    )

    # Replace the real upstream with a sleeper so subscribe() starts a harmless
    # task we can assert on (no network).
    async def _sleeper(_server_id):
        await asyncio.Event().wait()

    monkeypatch.setattr(relay, "_upstream", _sleeper)
    return relay


def test_refcount_opens_and_closes_upstream(monkeypatch):
    relay = _relay(monkeypatch)

    async def go():
        q1 = relay.subscribe(["a"])
        assert set(relay._tasks) == {"a"}  # first viewer opened a's upstream
        assert relay._refcount["a"] == 1
        q2 = relay.subscribe(["a"])  # second viewer of a — no new task
        assert relay._refcount["a"] == 2 and set(relay._tasks) == {"a"}
        task = relay._tasks["a"]
        relay.unsubscribe(q1)
        assert relay._refcount["a"] == 1 and not task.cancelled()
        relay.unsubscribe(q2)  # last viewer leaves → upstream torn down
        assert "a" not in relay._tasks and "a" not in relay._refcount
        await asyncio.sleep(0)  # let the cancellation propagate
        assert task.cancelled()
        return q1, q2

    asyncio.run(go())


def test_publish_is_scope_filtered(monkeypatch):
    relay = _relay(monkeypatch)

    async def go():
        qa = relay.subscribe(["a"])
        qb = relay.subscribe(["b"])
        relay._publish("a", {"server_id": "a", "type": "host", "data": {}})
        assert qa.qsize() == 1 and qb.qsize() == 0  # only a's subscriber gets it
        assert qa.get_nowait()["server_id"] == "a"
        relay.unsubscribe(qa)
        relay.unsubscribe(qb)

    asyncio.run(go())


def test_publish_drops_on_full_queue(monkeypatch):
    relay = _relay(monkeypatch)
    relay._maxsize = 1

    async def go():
        q = relay.subscribe(["a"])
        relay._publish("a", {"server_id": "a", "n": 1})
        relay._publish("a", {"server_id": "a", "n": 2})  # full → dropped, no raise
        assert q.qsize() == 1 and q.get_nowait()["n"] == 1
        relay.unsubscribe(q)

    asyncio.run(go())


def test_subscribe_none_scope_means_all(monkeypatch):
    relay = _relay(monkeypatch)

    async def go():
        q = relay.subscribe(None)
        assert set(relay._tasks) == {"a", "b"}
        relay.unsubscribe(q)
        await asyncio.sleep(0)
        assert relay._tasks == {}

    asyncio.run(go())
