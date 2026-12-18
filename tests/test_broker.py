"""Unit tests for the gateway event broker (aggregate SSE fan-out)."""

from __future__ import annotations

import asyncio

import pytest

from nc_backup.gateway.broker import EventBroker


def test_channels_are_isolated():
    b = EventBroker()
    jq, aq = b.subscribe("jobs"), b.subscribe("audit")
    b.publish("jobs", "s", {"id": 1})
    assert jq.qsize() == 1 and aq.qsize() == 0


def test_unsubscribe_stops_delivery():
    b = EventBroker()
    q = b.subscribe("jobs")
    b.unsubscribe("jobs", q)
    b.publish("jobs", "s", {"id": 1})
    assert q.qsize() == 0


def test_full_queue_drops_without_error():
    b = EventBroker(maxsize=1)
    q = b.subscribe("jobs")
    b.publish("jobs", "s", {"id": 1})
    b.publish("jobs", "s", {"id": 2})  # queue full → dropped, no raise
    assert q.get_nowait() == ("s", {"id": 1})
    with pytest.raises(asyncio.QueueEmpty):
        q.get_nowait()


def test_subscribe_unknown_channel_raises():
    with pytest.raises(KeyError):
        EventBroker().subscribe("bogus")
