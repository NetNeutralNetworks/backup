"""Configuration models and YAML persistence.

The YAML file is the source of truth. These Pydantic models validate it,
serialize it back out (atomic write), and redact secrets for API responses.

Schema (clean break from the legacy flat `hosts:` layout):

    clusters:
      - name: ...
        hypervisors: [{name, fqdn, uri, nbd_ip, nbd_tls}, ...]
        vms:         [{uuid, name, type, compress, schedule, rotation}, ...]

plus top-level system / backup / runner / notifications / api / scheduler settings.
"""

from __future__ import annotations

import enum
import os
import pathlib
import tempfile
from typing import Any, ClassVar, Literal

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, model_validator

DEFAULT_CONFIG_PATH = pathlib.Path("/etc/ncubed/backup/config.yaml")

# The API is served over a single transport: HTTPS with **mandatory** mTLS.
# The PKI (CA, server cert, admin client cert) is generated on first boot if
# absent (see pki.py). There is no plain-HTTP and no Unix-socket transport.
DEFAULT_API_HOST = "localhost"
DEFAULT_API_PORT = 8443

# Placeholder shown instead of secret values in API responses.
REDACTED = "***"


def _validate_cron(expr: str, field: str) -> None:
    if not croniter.is_valid(expr):
        raise ValueError(f"{field}: invalid cron expression '{expr}'")
    fields = expr.split()
    if len(fields) >= 5 and fields[-3] != "*" and fields[-1] != "*":
        raise ValueError(
            f"{field}: '{expr}' sets both day-of-month and day-of-week — ambiguous "
            "across the scheduler (ANDs fields) and rotation (ORs them); restrict only one"
        )


class BackupType(enum.StrEnum):
    AUTO = "auto"  # full + incremental chain
    COPY = "copy"  # standalone full (qcow2, no persistent bitmaps)


class RetentionUnit(enum.StrEnum):
    ROTATIONS = "rotations"
    DAYS = "days"
    WEEKS = "weeks"
    MONTHS = "months"


class NotificationType(enum.StrEnum):
    JIRA_SERVICE_MANAGEMENT = "jira_service_management"
    # Future: "pagerduty", "slack", "webhook", ...


class JsmRegion(enum.StrEnum):
    US = "us"
    EU = "eu"


class _Model(BaseModel):
    # Reject unknown keys so typos / stale schemas fail loudly.
    model_config = ConfigDict(extra="forbid")


class RetentionPolicy(_Model):
    """How much backup history to keep.

    `unit=rotations` keeps the newest `count` rotation folders; the time units
    delete folders older than `count` of that unit. Applied per whole rotation
    folder at cleanup time.
    """

    count: int = Field(ge=1)
    unit: RetentionUnit


class Vm(_Model):
    uuid: str  # libvirt domain UUID — the stable identity
    name: str | None = None  # last-known display name (informational)
    type: BackupType = BackupType.AUTO
    compress: bool = False
    raw: bool = False  # also back up raw (non-qcow2) disks (virtnbdbackup --raw)
    disks: list[str] = Field(
        default_factory=list
    )  # target dev names to back up; empty = all
    schedule: str | None = None  # cron; no schedule → not auto-backed-up
    rotation: str = "0 0 1 * *"
    retention: RetentionPolicy | None = (
        None  # overrides top-level retention for this VM
    )

    @model_validator(mode="after")
    def _validate_crons(self) -> Vm:
        if self.schedule is not None:
            _validate_cron(self.schedule, "schedule")
        _validate_cron(self.rotation, "rotation")
        return self


class Hypervisor(_Model):
    name: str
    fqdn: str
    uri: str = "qemu+ssh://root@{fqdn}/system"  # {fqdn} substituted at run time
    nbd_ip: str | None = None
    nbd_tls: bool = False


class Cluster(_Model):
    name: str
    hypervisors: list[Hypervisor] = Field(default_factory=list)
    vms: list[Vm] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_children(self) -> Cluster:
        hv_names = [h.name for h in self.hypervisors]
        if len(hv_names) != len(set(hv_names)):
            raise ValueError(f"duplicate hypervisor name in cluster '{self.name}'")
        uuids = [v.uuid for v in self.vms]
        if len(uuids) != len(set(uuids)):
            raise ValueError(f"duplicate VM uuid in cluster '{self.name}'")
        return self


class TlsConfig(_Model):
    # Explicit paths override the auto-generated PKI; leave unset to let first
    # boot bootstrap them under `dir` (see pki.py).
    dir: pathlib.Path | None = (
        None  # where to bootstrap the PKI (default pki.DEFAULT_TLS_DIR)
    )
    server_names: list[str] = Field(
        default_factory=list
    )  # extra SANs for the server cert
    cert: pathlib.Path | None = None  # server cert
    key: pathlib.Path | None = None  # server key
    ca: pathlib.Path | None = None  # CA that signs server + client certs
    ca_key: pathlib.Path | None = (
        None  # CA private key; enables server-side cert issuance
    )

    @property
    def complete(self) -> bool:
        """True when cert+key+ca are all set (server can serve HTTPS with these)."""
        return self.cert is not None and self.key is not None and self.ca is not None

    @property
    def can_issue(self) -> bool:
        """True when the CA cert *and* key are present — required to sign client certs."""
        return self.ca is not None and self.ca_key is not None

    @model_validator(mode="after")
    def _all_or_nothing(self) -> TlsConfig:
        present = [f for f in ("cert", "key", "ca") if getattr(self, f) is not None]
        if present and len(present) != 3:
            missing = [f for f in ("cert", "key", "ca") if getattr(self, f) is None]
            raise ValueError(
                "api.tls needs cert, key and ca together (mandatory mTLS); "
                f"missing: {', '.join(missing)}"
            )
        return self


class ApiConfig(_Model):
    enabled: bool = True
    host: str = DEFAULT_API_HOST  # HTTPS bind address
    port: int = DEFAULT_API_PORT
    tls: TlsConfig = Field(default_factory=TlsConfig)
    admin_cn: str = "nc-backup-admin"  # CN of the cert allowed to issue client certs
    allowed_clients: list[str] = Field(default_factory=list)
    expose_commands: bool = True  # include executed commands in job detail/stream


class SchedulerConfig(_Model):
    enabled: bool = True
    misfire_grace_time: int = 3600  # seconds a missed run may still fire (coalesced)


class JiraServiceManagementConfig(_Model):
    """Jira Service Management (Cloud) — the successor to OpsGenie."""

    type: Literal[NotificationType.JIRA_SERVICE_MANAGEMENT] = (
        NotificationType.JIRA_SERVICE_MANAGEMENT
    )
    api_key: str  # integration API key (secret)
    region: JsmRegion = JsmRegion.US  # selects the alerts/heartbeat endpoint
    heartbeat_name: str | None = None  # optional; enables heartbeat pings

    # Field names masked by redacted_dict.
    secret_fields: ClassVar[tuple[str, ...]] = ("api_key",)


# The active provider, discriminated on `type`. A single provider today; when a
# second is added, widen to Annotated[A | B, Field(discriminator="type")].
NotificationProvider = JiraServiceManagementConfig


class NotificationsConfig(_Model):
    enabled: bool = False
    provider: NotificationProvider | None = None

    @model_validator(mode="after")
    def _require_provider_when_enabled(self) -> NotificationsConfig:
        if self.enabled and self.provider is None:
            raise ValueError(
                "notifications.enabled is true but no provider is configured"
            )
        return self


class SystemConfig(_Model):
    """How the backup server runs and connects to hypervisors."""

    ssh_dir: pathlib.Path = pathlib.Path("/root/.ssh/")
    max_workers: int | None = None  # max simultaneous backups (default: CPU count)


class BackupConfig(_Model):
    """What/where to back up."""

    dir: pathlib.Path | None = None  # base directory backups are written to
    retention: RetentionPolicy | None = None  # default; None = keep forever


class RunnerConfig(_Model):
    """How virtnbdbackup/virtnbdrestore are invoked (global per backup server)."""

    backup_command: str = "virtnbdbackup"
    restore_command: str = "virtnbdrestore"
    virsh_command: str = (
        "virsh"  # used for discovery + recovery (same privilege as runner)
    )
    start_domain: bool = False
    scratch_dir: pathlib.Path = pathlib.Path("/var/tmp")


class AppConfig(_Model):
    system: SystemConfig = Field(default_factory=SystemConfig)
    backup: BackupConfig = Field(default_factory=BackupConfig)
    runner: RunnerConfig = Field(default_factory=RunnerConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    scheduler: SchedulerConfig = Field(default_factory=SchedulerConfig)
    clusters: list[Cluster] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_clusters_and_vms(self) -> AppConfig:
        names = [c.name for c in self.clusters]
        if len(names) != len(set(names)):
            raise ValueError("duplicate cluster name")
        uuids = [v.uuid for c in self.clusters for v in c.vms]
        if len(uuids) != len(set(uuids)):
            raise ValueError("duplicate VM uuid across clusters")
        return self

    def retention_for(self, vm: Vm) -> RetentionPolicy | None:
        """Effective retention for a VM: its override, else the backup default."""
        return vm.retention if vm.retention is not None else self.backup.retention


def load_config(path: pathlib.Path | str) -> AppConfig:
    """Parse the YAML config, or return defaults if the file is absent.

    Raises `pydantic.ValidationError` if the file exists but is invalid.
    """
    path = pathlib.Path(path)
    if not path.exists():
        return AppConfig()
    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return AppConfig.model_validate(data)


def save_config(config: AppConfig, path: pathlib.Path | str) -> None:
    """Write the config to YAML atomically (temp file + os.replace)."""
    path = pathlib.Path(path)
    data = config.model_dump(mode="json")
    text = yaml.safe_dump(data, sort_keys=False, default_flow_style=False)
    _atomic_write(path, text)


def _atomic_write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def redacted_dict(config: AppConfig) -> dict[str, Any]:
    """JSON-serializable config with secret values masked (for API responses)."""
    data = config.model_dump(mode="json")
    provider = config.notifications.provider
    if provider is not None:
        provider_data = data["notifications"]["provider"]
        for field in provider.secret_fields:
            if provider_data.get(field) is not None:
                provider_data[field] = REDACTED
    return data
