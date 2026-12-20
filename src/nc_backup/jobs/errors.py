"""The job exceptions.

A leaf module so `manager.py` and the mixins it composes (`metrics`,
`space`) can all raise these without importing each other. Both names are
re-exported from `nc_backup.jobs.manager`, which stays the import path callers use.
"""

from __future__ import annotations

from enum import Enum


class VmReservation(Enum):
    """Values reported as running_job while the VM has no job ID."""

    PENDING = "pending"
    CATALOG = None


class JobConflict(Exception):
    """The VM is reserved for a job or catalog maintenance."""

    def __init__(self, uuid: str, job_id: str | VmReservation) -> None:
        if job_id is VmReservation.CATALOG:
            super().__init__(f"catalog maintenance in progress for VM '{uuid}'")
        else:
            super().__init__(f"a job is already running for VM '{uuid}'")
        self.job_id = job_id.value if isinstance(job_id, VmReservation) else job_id
        self.uuid = uuid


class RestoreRefused(ValueError):
    """A restore request that cannot be queued; `uuid` is its VM."""

    def __init__(self, uuid: str, reason: str) -> None:
        super().__init__(reason)
        self.uuid = uuid


class JobError(Exception):
    """A job could not be prepared or run; the message is the failure reason."""
