"""The repositories REST resource: usage-augmented reads + CRUD (any client)."""

from __future__ import annotations


from starlette.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.auth.rbac import BUILTIN_ROLES
from nc_backup.auth.security import CallerIdentity, resolve_identity
from nc_backup.config import AppConfig


def _app(tmp_path, repos=None, default=None, clusters=None):
    cfg = AppConfig(
        repositories={
            "repositories": repos or [{"name": "primary", "dir": str(tmp_path / "a")}],
            "default_repository": default,
        },
        clusters=clusters or [],
    )
    return create_api_app(config=cfg, config_path=tmp_path / "config.yaml")


# ---- reads ------------------------------------------------------------------


def test_list_includes_usage_and_default_flag(tmp_path):
    c = TestClient(_app(tmp_path))
    repos = c.get("/api/v1/repositories").json()["repositories"]
    assert [r["name"] for r in repos] == ["primary"]
    r = repos[0]
    assert r["default"] is True and r["max_concurrent"] == 4
    assert "vms" not in r  # only with ?vms=true


def test_get_one_and_unknown_404(tmp_path):
    c = TestClient(_app(tmp_path))
    assert c.get("/api/v1/repositories/primary").json()["name"] == "primary"
    assert c.get("/api/v1/repositories/nope").status_code == 404


# ---- CRUD (admin via in-process TestClient) ---------------------------------


def test_an_operator_changes_no_repository(tmp_path):
    app = _app(tmp_path, default="primary")
    operator = CallerIdentity("op", "op", "operator", BUILTIN_ROLES["operator"], "test")
    app.dependency_overrides[resolve_identity] = lambda: operator
    c = TestClient(app)
    repo = {"name": "primary", "dir": str(tmp_path / "elsewhere")}
    for method, path, body in (
        ("POST", "/api/v1/repositories", {**repo, "name": "archive"}),
        ("PUT", "/api/v1/repositories/primary", repo),
        ("PUT", "/api/v1/repositories/primary/default", None),
        ("DELETE", "/api/v1/repositories/primary", None),
    ):
        assert c.request(method, path, json=body).status_code == 403, (method, path)
    assert c.get("/api/v1/repositories/primary").json()["dir"] == str(tmp_path / "a")
    # A VM's repository is still an operator's to choose.
    vm = {"uuid": "a1a1a1a1-1111-4111-8111-111111111111", "repository": "primary"}
    cluster = {"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "h"}], "vms": [vm]}
    assert c.post("/api/v1/clusters", json=cluster).status_code == 201


def test_add_lists_and_rejects_duplicate(tmp_path):
    c = TestClient(
        _app(tmp_path, default="primary")
    )  # default set so a 2nd repo is valid
    resp = c.post(
        "/api/v1/repositories",
        json={"name": "archive", "dir": str(tmp_path / "b"), "max_concurrent": 2},
    )
    assert resp.status_code == 201
    names = [r["name"] for r in c.get("/api/v1/repositories").json()["repositories"]]
    assert names == ["primary", "archive"]
    # duplicate name
    dup = c.post(
        "/api/v1/repositories", json={"name": "archive", "dir": str(tmp_path / "c")}
    )
    assert dup.status_code == 409


def test_add_rejects_markup_in_name(tmp_path):
    """The name is a display label reaching the SPA and every API client, so it
    is constrained server-side — no client is trusted to sanitize it."""
    c = TestClient(_app(tmp_path, default="primary"))
    for name in ('<img src=x onerror="alert(1)">', "a\nb", "quote'd", 'dq"d'):
        resp = c.post(
            "/api/v1/repositories", json={"name": name, "dir": str(tmp_path / "b")}
        )
        assert resp.status_code == 422, name
    # ordinary names still work
    ok = c.post(
        "/api/v1/repositories", json={"name": "cold storage-2.0", "dir": str(tmp_path)}
    )
    assert ok.status_code == 201


def test_put_updates_and_name_must_match(tmp_path):
    c = TestClient(_app(tmp_path))
    ok = c.put(
        "/api/v1/repositories/primary",
        json={"name": "primary", "dir": str(tmp_path / "moved"), "max_concurrent": 7},
    )
    assert ok.status_code == 200 and ok.json()["max_concurrent"] == 7
    assert c.get("/api/v1/repositories/primary").json()["dir"] == str(
        tmp_path / "moved"
    )
    # body name must match the URL
    bad = c.put(
        "/api/v1/repositories/primary",
        json={"name": "other", "dir": str(tmp_path / "x")},
    )
    assert bad.status_code == 400
    # unknown repo
    missing = c.put(
        "/api/v1/repositories/ghost", json={"name": "ghost", "dir": str(tmp_path / "g")}
    )
    assert missing.status_code == 404


def test_set_default(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    assert c.put("/api/v1/repositories/archive/default").status_code == 200
    repos = {r["name"]: r for r in c.get("/api/v1/repositories").json()["repositories"]}
    assert repos["archive"]["default"] is True and repos["primary"]["default"] is False
    # unknown name
    assert c.put("/api/v1/repositories/ghost/default").status_code == 404


def test_edit_repository_named_default_is_not_swallowed_by_set_default(tmp_path):
    # Regression: a repository literally named "default" must be editable. The
    # set-default route used to sit at PUT /repositories/default and shadowed
    # PUT /repositories/{name}, so editing the default repo was silently routed
    # to set-default and its max_concurrent change was lost.
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "default", "dir": str(tmp_path / "d"), "max_concurrent": 4}
            ],
            default="default",
        )
    )
    r = c.put(
        "/api/v1/repositories/default",
        json={"name": "default", "dir": str(tmp_path / "d"), "max_concurrent": 9},
    )
    assert r.status_code == 200 and r.json()["max_concurrent"] == 9
    assert c.get("/api/v1/repositories/default").json()["max_concurrent"] == 9


def test_delete_removes(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    assert c.delete("/api/v1/repositories/archive").status_code == 204
    assert [
        r["name"] for r in c.get("/api/v1/repositories").json()["repositories"]
    ] == ["primary"]


def test_delete_refused_when_vm_references_it(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "a1a1a1a1-1111-1111-1111-111111111111",
                            "repository": "archive",
                        }
                    ],
                }
            ],
        )
    )
    resp = c.delete("/api/v1/repositories/archive")
    assert (
        resp.status_code == 409
        and "a1a1a1a1-1111-1111-1111-111111111111" in resp.json()["detail"]["message"]
    )


def test_delete_default_with_others_refused(tmp_path):
    c = TestClient(
        _app(
            tmp_path,
            repos=[
                {"name": "primary", "dir": str(tmp_path / "a")},
                {"name": "archive", "dir": str(tmp_path / "b")},
            ],
            default="primary",
        )
    )
    resp = c.delete("/api/v1/repositories/primary")
    assert resp.status_code == 409 and "default" in resp.json()["detail"]["message"]


def test_delete_last_repository_clears_default(tmp_path):
    c = TestClient(_app(tmp_path, default="primary"))
    assert c.delete("/api/v1/repositories/primary").status_code == 204
    assert c.get("/api/v1/repositories").json() == {"repositories": []}
