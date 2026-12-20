"""Tests for the /schedules router (recurring read-model + one-off backups).

The in-process TestClient caller is a config.admin superuser, so `backup.run`
is granted; these cover the functional behavior (a backup now, a one-off later,
listing, cancellation). `submit_backup` is stubbed so a backup now never touches
libvirt. The scheduler stays None (it's exercised in test_scheduler.py); the
router tolerates that (next_run null, trigger registration skipped).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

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


def test_a_backup_now_returns_its_job(tmp_path):
    client, started = _recording(_app(tmp_path))
    for body in (None, {}, {"level": "full"}):
        r = client.post(f"/api/v1/vms/{_U1}/backup", json=body)
        assert r.status_code == 202, body
        assert r.json()["id"] == "job000111222x"
    assert started == [(_U1, None), (_U1, None), (_U1, "full")]
    # Nothing is persisted for it.
    assert client.get("/api/v1/schedules").json()["oneoff"] == []
    assert client.post(f"/api/v1/vms/{_U1}/backup", json={"at": 1}).status_code == 422
    unknown = "/api/v1/vms/99999999-9999-9999-9999-999999999999/backup"
    assert client.post(unknown).status_code == 404


def test_a_oneoff_takes_a_future_time(tmp_path):
    client, started = _recording(_app(tmp_path))
    soon = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    for run_at, status in (
        (soon, 202),
        (soon.replace("+00:00", ""), 202),  # naive: read as UTC
        ("2000-01-01T00:00:00+00:00", 422),
        (datetime.now(timezone.utc).isoformat(), 422),
    ):
        r = client.post(
            "/api/v1/schedules/oneoff", json={"uuid": _U1, "run_at": run_at}
        )
        assert r.status_code == status, run_at
    assert (
        client.post("/api/v1/schedules/oneoff", json={"uuid": _U1}).status_code == 422
    )
    r = client.post(
        "/api/v1/schedules/oneoff/batch",
        json={"uuids": [_U1], "run_at": "2000-01-01T00:00:00+00:00"},
    )
    assert r.status_code == 422 and "must be in the future" in r.text
    assert started == []
    assert len(client.get("/api/v1/schedules").json()["oneoff"]) == 2


def test_oneoff_future_is_persisted_and_cancellable(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff",
        json={"uuid": _U1, "run_at": _FUTURE, "level": "full"},
    )
    assert r.status_code == 202
    oneoff = r.json()
    oneoff_id = oneoff["id"]
    assert (oneoff["status"], oneoff["job_id"]) == ("pending", None)

    listed = client.get("/api/v1/schedules").json()["oneoff"]
    assert [o["id"] for o in listed] == [oneoff_id]
    assert listed[0]["level"] == "full"
    assert client.get(f"/api/v1/schedules/oneoff/{oneoff_id}").json() == oneoff

    # Cancel it; a second cancel is a 409 (no longer pending).
    assert client.delete(f"/api/v1/schedules/oneoff/{oneoff_id}").status_code == 204
    assert client.get("/api/v1/schedules").json()["oneoff"] == []  # pending only
    again = client.delete(f"/api/v1/schedules/oneoff/{oneoff_id}")
    assert again.status_code == 409
    # It can still be read, and an unknown one cannot.
    one = client.get(f"/api/v1/schedules/oneoff/{oneoff_id}")
    assert one.json()["status"] == "cancelled"
    assert client.get("/api/v1/schedules/oneoff/nope").status_code == 404


def test_oneoff_unknown_vm_is_404(tmp_path):
    client = TestClient(_app(tmp_path))
    # A malformed uuid is rejected by validation before any lookup.
    r = client.post(
        "/api/v1/schedules/oneoff", json={"uuid": "nope", "run_at": _FUTURE}
    )
    assert r.status_code == 422
    r = client.post(
        "/api/v1/schedules/oneoff",
        json={"uuid": "99999999-9999-9999-9999-999999999999", "run_at": _FUTURE},
    )
    assert r.status_code == 404


def _recording(app):
    """The app's client and the backups it starts."""
    started = []

    async def submit(cluster, vm, level, *, requested_by=None, accepted=None):
        started.append((vm.uuid, level))
        if accepted is not None:
            accepted(_FakeJob())
        return _FakeJob()

    app.state.jobs.submit_backup = submit
    return TestClient(app), started


def test_oneoff_invalid_run_at_is_422(tmp_path):
    client, started = _recording(_app(tmp_path))
    for bad in ("not-a-time", "", 0, None, "1900000000", 1900000000.5):
        for path, target in (
            ("oneoff", {"uuid": _U1}),
            ("oneoff/batch", {"uuids": [_U1]}),
        ):
            r = client.post(f"/api/v1/schedules/{path}", json={**target, "run_at": bad})
            assert r.status_code == 422, (path, bad)
    assert started == []


def test_a_misspelled_field_starts_nothing(tmp_path):
    client, started = _recording(_app(tmp_path))
    r = client.post("/api/v1/schedules/oneoff", json={"uuid": _U1, "runAt": _FUTURE})
    assert r.status_code == 422
    r = client.post(
        "/api/v1/schedules/oneoff/batch", json={"uuids": [_U1], "runAt": _FUTURE}
    )
    assert r.status_code == 422
    assert started == []
    assert client.get("/api/v1/schedules").json()["oneoff"] == []


def test_every_pending_oneoff_is_listed(tmp_path):
    app = _app(tmp_path)
    row = {
        "uuid": _U1,
        "cluster": "c1",
        "name": None,
        "level": None,
        "run_at": _FUTURE,
        "status": "pending",
        "requested_by": None,
        "created_at": _FUTURE,
        "job_id": None,
    }
    app.state.jobs.add_oneoff(*({**row, "id": f"{n:012x}"} for n in range(1001)))
    assert len(TestClient(app).get("/api/v1/schedules").json()["oneoff"]) == 1001


def test_cancel_unknown_oneoff_is_404(tmp_path):
    client = TestClient(_app(tmp_path))
    assert client.delete("/api/v1/schedules/oneoff/nope").status_code == 404


_U2 = "a2a2a2a2-2222-2222-2222-222222222222"


def test_batch_makes_a_pending_oneoff_per_vm(tmp_path):
    client = TestClient(_app(tmp_path))
    r = client.post(
        "/api/v1/schedules/oneoff/batch",
        json={"uuids": [_U1, _U2], "level": "full", "run_at": _FUTURE},
    )
    assert r.status_code == 202
    oneoffs = r.json()["oneoffs"]
    assert [o["uuid"] for o in oneoffs] == [_U1, _U2]
    assert {o["status"] for o in oneoffs} == {"pending"}
    assert {o["level"] for o in oneoffs} == {"full"}
    assert {o["run_at"] for o in oneoffs} == {_FUTURE}
    listed = client.get("/api/v1/schedules").json()["oneoff"]
    assert {o["id"] for o in listed} == {o["id"] for o in oneoffs}
    actions = [r["action"] for r in client.get("/api/v1/audit").json()["audit"]]
    assert actions.count("schedule.oneoff.create") == 2


def test_batch_now_is_pending_at_about_now(tmp_path):
    app = _app(tmp_path)

    async def no_submit(*a, **k):
        raise AssertionError("a batch never starts a job in the request")

    app.state.jobs.submit_backup = no_submit
    client = TestClient(app)
    before = datetime.now(timezone.utc)
    r = client.post("/api/v1/schedules/oneoff/batch", json={"uuids": [_U1]})
    assert r.status_code == 202
    (oneoff,) = r.json()["oneoffs"]
    assert oneoff["status"] == "pending"
    run_at = datetime.fromisoformat(oneoff["run_at"])
    assert before - timedelta(seconds=1) <= run_at <= datetime.now(timezone.utc)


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
