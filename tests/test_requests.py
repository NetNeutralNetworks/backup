"""Request bodies refuse what they do not declare."""

import typing

from pydantic import BaseModel

from nc_backup.routers import ALL_ROUTERS


def _models(annotation, seen):
    """Every pydantic model reachable from a body's type."""
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if annotation not in seen:
            seen.add(annotation)
            for field in annotation.model_fields.values():
                _models(field.annotation, seen)
    for arg in typing.get_args(annotation):
        _models(arg, seen)
    return seen


def test_every_body_model_forbids_unknown_fields():
    seen = set()
    for router in ALL_ROUTERS:
        for route in router.routes:
            if getattr(route, "body_field", None) is not None:
                _models(route.body_field.field_info.annotation, seen)
    assert len(seen) > 20  # the walk found the bodies
    loose = sorted(m.__name__ for m in seen if m.model_config.get("extra") != "forbid")
    assert loose == []
