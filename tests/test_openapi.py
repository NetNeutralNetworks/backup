"""docs/openapi.api.yaml is the app's schema: regenerate it with
scripts/gen-openapi.py when a route or model changes."""

import importlib.util
import pathlib

import yaml
from fastapi.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig

_SCRIPT = pathlib.Path(__file__).parent.parent / "scripts" / "gen-openapi.py"


def test_the_checked_in_schema_matches_the_app(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("gen_openapi", _SCRIPT)
    gen = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gen)
    # The script sets this itself; set here so the test's end restores it.
    monkeypatch.setenv("NC_BACKUP_STATE_DIR", str(tmp_path))
    assert gen.render() == gen.DST.read_text(), "run scripts/gen-openapi.py"


def _operations():
    schema = yaml.safe_load(
        (_SCRIPT.parent.parent / "docs/openapi.api.yaml").read_text()
    )
    return schema, [
        (method, path, operation)
        for path, item in schema["paths"].items()
        for method, operation in item.items()
    ]


def test_every_operation_says_what_it_needs_and_how_it_fails():
    schema, operations = _operations()
    assert len(operations) > 100
    json_error = {
        "application/json": {"schema": {"$ref": "#/components/schemas/ErrorResponse"}}
    }
    errors = {}
    for method, path, operation in operations:
        needs = operation.get("x-permissions")
        assert bool(needs) == (path != "/health"), (method, path)
        if needs:
            assert f"`{needs[-1]}`." in operation["description"], (method, path)
        answers = operation["responses"]
        found = errors[method, path] = {int(s) for s in answers if s >= "400"}
        for status in found:
            assert answers[str(status)]["content"] == json_error, (method, path)
        # What every operation shares, by what it is.
        takes_input = bool(operation.get("parameters") or operation.get("requestBody"))
        shared = {500} | ({403} if needs else set()) | ({404} if "{" in path else set())
        assert shared <= found and (422 in found) == takes_input, (method, path)
    assert "HTTPValidationError" not in schema["components"]["schemas"]
    # And what it alone answers.
    v1 = "/api/v1"
    assert errors["get", "/health"] == {500}
    assert errors["get", f"{v1}/clusters"] == {403, 500}
    assert errors["post", f"{v1}/vms/{{uuid}}/backup"] == {403, 404, 409, 422, 500}
    assert errors["post", f"{v1}/restores/batch"] >= {400, 404, 409}
    assert errors["get", f"{v1}/metrics/success"] >= {503}
    assert (
        502
        in errors["get", f"{v1}/clusters/{{cluster}}/hypervisors/{{hypervisor}}/pools"]
    )
    assert not errors["get", f"{v1}/vms"] & {400, 404, 409, 502, 503}
    # A write needs more than reading does.
    by_path = {(m, p): o.get("x-permissions") for m, p, o in operations}
    assert by_path["post", "/api/v1/repositories"] == ["all.read", "config.admin"]
    assert by_path["get", "/api/v1/repositories"] == ["all.read"]
    assert by_path["get", "/api/v1/audit"] == ["audit.read"]


def test_job_filters_take_only_what_a_job_can_be(tmp_path):
    client = TestClient(create_api_app(AppConfig(), config_path=tmp_path / "c.yaml"))
    assert client.get("/api/v1/jobs?status=failed&kind=backup").status_code == 200
    for query in ("status=done", "kind=backups"):
        detail = client.get(f"/api/v1/jobs?{query}").json()["detail"]
        assert detail["code"] == "validation", query
