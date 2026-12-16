"""The job exceptions.

A leaf module so `manager.py` and the mixins it composes (`metrics`,
`space`) can all raise these without importing each other. Both names are
re-exported from `nc_backup.jobs.manager`, which stays the import path callers use.
"""

from __future__ import annotations


class JobConflict(Exception):
    """A job is already running for this VM."""

    def __init__(self, uuid: str, job_id: str) -> None:
        super().__init__(f"a job is already running for VM '{uuid}'")
        self.uuid = uuid
        self.job_id = job_id


class JobError(Exception):
    """A job could not be prepared or run; the message is the failure reason."""
