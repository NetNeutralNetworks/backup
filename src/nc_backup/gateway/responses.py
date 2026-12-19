"""The gateway's shared JSON error responses, and its capped body read.

One definition per refusal, so the wording and status a browser sees can't drift
between the proxy, the fleet endpoints and the server-management routes.
"""

from __future__ import annotations

from http import HTTPStatus

from starlette.requests import Request
from starlette.responses import JSONResponse


def error(detail: str, status: HTTPStatus | int) -> JSONResponse:
    return JSONResponse({"detail": detail}, status_code=status)


def unauthorized() -> JSONResponse:
    return error("authentication required", HTTPStatus.UNAUTHORIZED)


def admin_required() -> JSONResponse:
    return error("admin role required", HTTPStatus.FORBIDDEN)


def cross_origin_refused() -> JSONResponse:
    return error("cross-origin request refused", HTTPStatus.FORBIDDEN)


def body_too_large() -> JSONResponse:
    return error("request body too large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)


async def read_body(request: Request, limit: int) -> bytes | None:
    """The request body, or None once it passes `limit`: no more of it is read."""
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)
