"""Tests for the /schedules router (recurring read-model + one-off backups).

The in-process TestClient caller is a config.admin superuser, so `backup.run`
is granted; these cover the functional behavior (immediate vs. scheduled, listing,
cancellation). `submit_backup` is stubbed so the immediate path never touches
libvirt. The scheduler stays None (it's exercised in test_scheduler.py); the
router tolerates that (next_run null, trigger registration skipped).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig

_U1 = "a1a1a1a1-1111-1111-1111-111111111111"
_FUTURE = "2999-01-01T00:00:00+00:00"


class _FakeJob:
    id = "job000111222x"

    def summary(self):
        return {"id": self.id, "status": "queued", "kind": "backup"}


def _app(tmp_path):
    cfg = AppConfig(
        repositories={
            "repositories": [{"name": "default", "dir": str(tmp_path / "b")}]
        },
        clusters=[
            {
                "name": "c1",
                "hypervisors": [{"name": "hv1", "fqdn": "h"}],
                "vms": [
                    {"uuid": _U1, "type": "copy", "schedule": "0 2 * * *"},
                    {"uuid": "a2a2a2a2-2222-2222-2222-222222222222", "type": "copy"},
                ],
            }
        ],
    )
    app = create_api_app(config=cfg, config_path=tmp_path / "config.yaml")

    async def fake_submit(cluster, vm, level, *, requested_by=None):
        return _FakeJob()

    app.state.jobs.submit_backup = fake_submit
    return app


def test_list_schedules_reports_recurring(tmp_path):
    client = TestClient(_app(tmp_path))
    body = client.get("/api/v1/schedules").json()
    recurring = body["recurring"]
    assert len(recurring) == 1  # only the VM with a schedule
    assert recurring[0]["uuid"] == _U1
    assert recurring[0]["schedule"] == "0 2 * * *"
    assert body["oneoff"] == []


def test_oneoff_now_runs_immediately(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post("/api/v1/schedules/oneoff", json={"uuid": _U1})
    assert r.status_code == 202
    body = r.json()
    assert body["mode"] == "started"
    assert body["job"]["id"] == "job000111222x"
    # Nothing persisted for an immediate run.
    assert client.get("/api/v1/schedules").json()["oneoff"] == []


def test_oneoff_past_runs_immediately(tmp_path):
    client = TestClient(_app(tmp_path))
    body = client.post(
        "/api/v1/schedules/oneoff",
        json={"uuid": _U1, "run_at": "2000-01-01T00:00:00+00:00"},
    ).json()
    assert body["mode"] == "started"


def test_oneoff_future_is_persisted_and_cancellable(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff",
        json={"uuid": _U1, "run_at": _FUTURE, "level": "full"},
    )
    assert r.status_code == 202
    body = r.json()
    assert body["mode"] == "scheduled"
    oneoff_id = body["oneoff"]["id"]
    assert body["oneoff"]["status"] == "pending"

    listed = client.get("/api/v1/schedules").json()["oneoff"]
    assert [o["id"] for o in listed] == [oneoff_id]
    assert listed[0]["level"] == "full"

    # Cancel it; a second cancel is a 409 (no longer pending).
    assert client.delete(f"/api/v1/schedules/oneoff/{oneoff_id}").status_code == 204
    assert client.get("/api/v1/schedules").json()["oneoff"][0]["status"] == "cancelled"
    again = client.delete(f"/api/v1/schedules/oneoff/{oneoff_id}")
    assert again.status_code == 409


def test_oneoff_unknown_vm_is_404(tmp_path):
    client = TestClient(_app(tmp_path))
    # A malformed uuid is rejected by validation before any lookup.
    r = client.post("/api/v1/schedules/oneoff", json={"uuid": "nope"})
    assert r.status_code == 422
    r = client.post(
        "/api/v1/schedules/oneoff",
        json={"uuid": "99999999-9999-9999-9999-999999999999"},
    )
    assert r.status_code == 404


def test_oneoff_invalid_run_at_is_400(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff", json={"uuid": _U1, "run_at": "not-a-time"}
    )
    assert r.status_code == 400


def test_cancel_unknown_oneoff_is_404(tmp_path):
    client = TestClient(_app(tmp_path))
    assert client.delete("/api/v1/schedules/oneoff/nope").status_code == 404


_U2 = "a2a2a2a2-2222-2222-2222-222222222222"


def test_batch_makes_a_pending_oneoff_per_vm(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff/batch", json={"uuids": [_U1, _U2], "level": "full"}
    )
    assert r.status_code == 202
    oneoffs = r.json()["oneoffs"]
    assert [o["uuid"] for o in oneoffs] == [_U1, _U2]
    assert {o["status"] for o in oneoffs} == {"pending"}
    assert {o["level"] for o in oneoffs} == {"full"}
    listed = client.get("/api/v1/schedules").json()["oneoff"]
    assert {o["id"] for o in listed} == {o["id"] for o in oneoffs}
    actions = [r["action"] for r in client.get("/api/v1/audit").json()["audit"]]
    assert actions.count("schedule.oneoff.create") == 2


def test_batch_keeps_a_future_run_at(tmp_path):
    client = TestClient(_app(tmp_path))
    body = client.post(
        "/api/v1/schedules/oneoff/batch", json={"uuids": [_U1], "run_at": _FUTURE}
    ).json()
    assert body["oneoffs"][0]["run_at"] == _FUTURE


def test_batch_with_an_unknown_vm_schedules_nothing(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff/batch",
        json={"uuids": [_U1, "99999999-9999-9999-9999-999999999999"]},
    )
    assert r.status_code == 404
    assert client.get("/api/v1/schedules").json()["oneoff"] == []


def test_batch_refuses_bad_lists(tmp_path):
    client = TestClient(_app(tmp_path))
    for uuids in ([], [_U1, _U1], ["nope"]):
        r = client.post("/api/v1/schedules/oneoff/batch", json={"uuids": uuids})
        assert r.status_code == 422, uuids
