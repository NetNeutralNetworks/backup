"""The job exceptions.

A leaf module so `jobs.py` and the mixins it composes (`jobs_metrics`,
`jobs_space`) can all raise these without importing each other. Both names are
re-exported from `nc_backup.jobs`, which stays the import path callers use.
"""

from __future__ import annotations


class JobConflict(Exception):
    """A job is already running for this VM."""

    def __init__(self, uuid: str, job_id: str) -> None:
        super().__init__(f"a job is already running for VM '{uuid}'")
        self.uuid = uuid
        self.job_id = job_id


class JobUnsupported(Exception):
    """The request is valid, but this kind of chain can't do it."""


class JobError(Exception):
    """A job could not be prepared or run; the message is the failure reason."""
