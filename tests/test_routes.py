"""Route-shape guardrails: no static path is shadowed by a `{param}` sibling.

FastAPI matches routes in registration order, so a static segment sharing a
level with a `{param}` must be registered first (else it's unreachable). The
convention is to avoid putting a static word beside a user-controlled `{param}`
at all (e.g. cluster status lives at `/clusters/{cluster}/status`, a sibling of
the static `hypervisors`/`vms` collections, not under `hypervisors/{hypervisor}`).
These tests fail if a future route reintroduces the collision.
"""

from __future__ import annotations

import pathlib
import tempfile

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, Hypervisor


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


# ---- cluster status is a cluster-level route, so no name needs reserving ----


def test_cluster_status_is_a_cluster_level_route():
    """Status lives at /clusters/{cluster}/status — a sibling of the static
    `hypervisors`/`vms` collections, not under `hypervisors/{hypervisor}` — so nothing
    sits beside a user-named param and no hypervisor name needs reserving."""
    paths = {p for p, _r, _i in _api_routes(_app())}
    assert "/api/v1/clusters/{cluster}/status" in paths
    assert "/api/v1/clusters/{cluster}/hypervisors/status" not in paths


def test_hypervisor_named_status_is_allowed():
    # The reservation is gone: `status` no longer collides with any path.
    Hypervisor(name="status", fqdn="h")


def test_jobs_stream_is_not_shadowed_by_job_id():
    # Structural: /jobs/stream must be registered before /jobs/{job_id}.
    routes = _api_routes(_app())
    idx = {p: i for p, _r, i in routes}
    assert idx["/api/v1/jobs/stream"] < idx["/api/v1/jobs/{job_id}"]
