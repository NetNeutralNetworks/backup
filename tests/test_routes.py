"""Route-shape guardrails: no static path is shadowed by a `{param}` sibling.

FastAPI matches routes in registration order, so a static segment sharing a
level with a `{param}` must be registered first (else it's unreachable). The
convention is to avoid putting a static word beside a user-controlled `{param}`
at all (e.g. cluster status lives at `/clusters/{cluster}/status`, a sibling of
the static `hypervisors`/`vms` collections, not under `hypervisors/{hypervisor}`).
This test fails if a future route reintroduces the collision.
"""

from __future__ import annotations

import pathlib
import tempfile

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig


def _app():
    tmp = pathlib.Path(tempfile.mkdtemp())
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp / "b")}]},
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
    collisions = list(_collisions(_api_routes(_app())))
    # A known pair proves the walk reached the included routers.
    pairs = {(s, p) for s, _si, p, _pi, _seg in collisions}
    assert ("/api/v1/jobs/stream", "/api/v1/jobs/{job_id}") in pairs
    for static_path, si, param_path, pi, _seg in collisions:
        assert si < pi, (
            f"{static_path!r} is registered after its param sibling "
            f"{param_path!r} and would be shadowed — register the static route first"
        )
