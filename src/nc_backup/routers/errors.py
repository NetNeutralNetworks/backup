"""The body of every error, and how an operation declares what it answers."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ErrorItem(BaseModel):
    loc: list[str | int]  # where the refused value is
    msg: str  # why it is refused


class ErrorDetail(BaseModel):
    code: str = Field(
        description="What went wrong, for a program: the status's name "
        "(`not_found`, `conflict`, `forbidden`, …), `validation` or `vm_busy`."
    )
    message: str = Field(description="The same for a person.")
    errors: list[ErrorItem] | None = Field(
        None, description="With `validation`: each refused value."
    )
    running_job: str | None = Field(
        None,
        description="With `vm_busy`: the job holding the VM, `pending` while "
        "it has no id yet, null for catalog maintenance.",
    )


class ErrorResponse(BaseModel):
    """Every error of the API."""

    detail: ErrorDetail


WHY = {
    400: "The request cannot be carried out as given.",
    403: "The caller is not identified or lacks the permission.",
    404: "What the request names does not exist.",
    409: "It conflicts with what is there or running; `vm_busy` for a VM.",
    422: "A value does not validate; `errors` lists each.",
    500: "The server failed; the message says no more.",
    502: "A hypervisor, Ceph or CloudStack did not answer as needed.",
    503: "A part of the server this needs is not available.",
}


def errors(*statuses: int) -> dict[int | str, dict[str, Any]]:
    """`responses=` of a route or router: the errors it answers besides those
    every operation shares (403, 422, 500, and 404 where the path names
    something), which the schema adds itself."""
    return {s: {"model": ErrorResponse, "description": WHY[s]} for s in statuses}
