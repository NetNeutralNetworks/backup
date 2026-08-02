"""The gateway's shared JSON error responses.

One definition per refusal, so the wording and status a browser sees can't drift
between the proxy, the fleet endpoints and the server-management routes.
"""

from __future__ import annotations

from http import HTTPStatus

from starlette.responses import JSONResponse


def error(detail: str, status: HTTPStatus | int) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def unauthorized() -> JSONResponse:
    return error("authentication required", HTTPStatus.UNAUTHORIZED)


def admin_required() -> JSONResponse:
    return error("admin role required", HTTPStatus.FORBIDDEN)


def cross_origin_refused() -> JSONResponse:
    return error("cross-origin request refused", HTTPStatus.FORBIDDEN)
