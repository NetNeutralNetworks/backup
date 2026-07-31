"""Unit tests for the gateway event broker (aggregate SSE fan-out)."""

from __future__ import annotations

import asyncio

import pytest

from nc_backup.management.broker import AUDIT, JOBS, EventBroker


def test_publish_delivers_to_subscriber():
    b = EventBroker()
    q = b.subscribe(JOBS)
    b.publish(JOBS, "srv1", {"id": "j1"})
    assert q.get_nowait() == ("srv1", {"id": "j1"})


def test_channels_are_isolated():
    b = EventBroker()
    jq, aq = b.subscribe(JOBS), b.subscribe(AUDIT)
    b.publish(JOBS, "s", {"id": 1})
    assert jq.qsize() == 1 and aq.qsize() == 0


def test_unsubscribe_stops_delivery():
    b = EventBroker()
    q = b.subscribe(JOBS)
    b.unsubscribe(JOBS, q)
    b.publish(JOBS, "s", {"id": 1})
    assert q.qsize() == 0


def test_full_queue_drops_without_error():
    b = EventBroker(maxsize=1)
    q = b.subscribe(JOBS)
    b.publish(JOBS, "s", {"id": 1})
    b.publish(JOBS, "s", {"id": 2})  # queue full → dropped, no raise
    assert q.get_nowait() == ("s", {"id": 1})
    with pytest.raises(asyncio.QueueEmpty):
        q.get_nowait()


def test_subscribe_unknown_channel_raises():
    with pytest.raises(KeyError):
        EventBroker().subscribe("bogus")


def test_publish_unknown_channel_is_noop():
    EventBroker().publish("bogus", "s", {})  # no subscribers, no raise
