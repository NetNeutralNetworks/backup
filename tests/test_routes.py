"""Route-shape guardrails: no static path is shadowed by a `{param}` sibling.

FastAPI matches routes in registration order, so a static segment sharing a
level with a `{param}` must be registered first (else it's unreachable), and
where the param is a user-controlled name the static word must be reserved so it
can't be taken. These tests fail if a future route reintroduces the collision.
"""

from __future__ import annotations

import pathlib
import tempfile

import pytest
from pydantic import ValidationError
from starlette.testclient import TestClient

from nc_backup.api import create_api_app
from nc_backup.config import RESERVED_HYPERVISOR_NAMES, AppConfig, Cluster, Hypervisor


def _app():
    tmp = pathlib.Path(tempfile.mkdtemp())
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp / "b")}]},
        config={"system": {"state_dir": str(tmp)}},
        clusters=[
            {"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "h"}], "vms": []}
        ],
    )
    return create_api_app(config=cfg, config_path=tmp / "config.yaml")


def _flatten(routes, out):
    """Collect leaf routes (path + methods) in traversal/registration order.

    This app wraps each included router in an `_IncludedRouter` exposing the
    real APIRouter as `original_router`; descend into that (definition order is
    what the matcher honors — a static route must precede its `{param}` sibling).
    """
    for r in routes:
        orig = getattr(r, "original_router", None)
        sub = orig.routes if orig is not None else getattr(r, "routes", None)
        if sub:
            _flatten(sub, out)
        elif getattr(r, "path", None) and getattr(r, "methods", None):
            out.append(r)


def _api_routes(app):
    out: list = []
    _flatten(app.routes, out)
    return [(r.path, r, i) for i, r in enumerate(out)]


def _segs(path: str) -> list[str]:
    return path.strip("/").split("/")


def _collisions(routes):
    """Yield (static_path, static_i, param_path, param_i, segment) for every pair
    that differs at exactly one segment where one is a literal and one is `{param}`."""
    for pa, _ra, ia in routes:
        sa = _segs(pa)
        for pb, _rb, ib in routes:
            if pa == pb:
                continue
            sb = _segs(pb)
            if len(sa) != len(sb):
                continue
            diffs = [k for k in range(len(sa)) if sa[k] != sb[k]]
            if len(diffs) != 1:
                continue
            k = diffs[0]
            if not sa[k].startswith("{") and sb[k].startswith("{"):
                yield pa, ia, pb, ib, sa[k]


def test_no_static_route_is_shadowed_by_a_param_sibling():
    routes = _api_routes(_app())
    for static_path, si, param_path, pi, _seg in _collisions(routes):
        assert si < pi, (
            f"{static_path!r} is registered after its param sibling "
            f"{param_path!r} and would be shadowed — register the static route first"
        )


def test_user_named_static_siblings_are_reserved():
    """A static segment next to a user-named `{param}` must be reserved for that
    resource, or a resource of that name would make it unreachable."""
    routes = _api_routes(_app())
    # Map the user-named param level -> its reserved-name set.
    reserved_for = {
        "/api/v1/clusters/{cluster}/hypervisors/{name}": RESERVED_HYPERVISOR_NAMES,
    }
    for param_path, reserved in reserved_for.items():
        siblings = {
            seg
            for static_path, _si, pp, _pi, seg in _collisions(routes)
            if pp == param_path
        }
        missing = {s for s in siblings if s.lower() not in reserved}
        assert not missing, (
            f"static sibling(s) {missing} of {param_path} are not reserved — "
            f"add them to the resource's reserved-name set"
        )


# ---- reserved hypervisor name is unusable across the model + API ----------


def test_hypervisor_named_status_is_rejected():
    with pytest.raises(ValidationError):
        Hypervisor(name="status", fqdn="h")
    with pytest.raises(ValidationError):
        Hypervisor(name="STATUS", fqdn="h")  # case-insensitive
    with pytest.raises(ValidationError):
        Cluster(name="c1", hypervisors=[{"name": "status", "fqdn": "h"}], vms=[])


def test_reserved_hypervisor_name_rejected_by_mutations():
    c = TestClient(_app())
    # DELETE addresses /hypervisors/{name} with name="status" -> reserved 404.
    r = c.delete("/api/v1/clusters/c1/hypervisors/status")
    assert r.status_code == 404 and "reserved" in r.json()["detail"].lower()


def test_jobs_stream_is_not_shadowed_by_job_id():
    # Structural: /jobs/stream must be registered before /jobs/{job_id}.
    routes = _api_routes(_app())
    idx = {p: i for p, _r, i in routes}
    assert idx["/api/v1/jobs/stream"] < idx["/api/v1/jobs/{job_id}"]
