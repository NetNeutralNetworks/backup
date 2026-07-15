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

import copy
import enum
import logging
import os
import pathlib
import secrets
import tempfile
from typing import Any, ClassVar, Literal

import yaml
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .passwords import hash_password, is_hashed

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = pathlib.Path("/etc/ncubed/backup/config/config.yaml")

# Server-facing TLS presented by both listeners: server cert/key + the public CA
# cert (server_cert/server_key/ca_cert). Bootstrapped here if not operator-supplied.
# Lives here (not pki.py) so the CLI can reference it without importing the
# cryptography-backed pki/ca modules.
DEFAULT_TLS_DIR = pathlib.Path("/etc/ncubed/backup/tls")
# The API's private PKI: the CA *key* (issuance) plus the minted client
# identities (admin + ui-user). Kept apart from the server-facing tls dir so the
# issuance key and client bundles aren't distributed with the server cert.
DEFAULT_PKI_DIR = pathlib.Path("/etc/ncubed/backup/api/pki")
# SSH identity + pinned known_hosts for qemu+ssh:// connections.
DEFAULT_QEMU_SSH_DIR = pathlib.Path("/etc/ncubed/backup/api/qemu-ssh")
# Client certs (clientcert.pem/clientkey.pem/cacert.pem) for qemu+tls://
# connections; passed to libvirt as `?pkipath=<dir>` when a qemu+tls URI is used.
DEFAULT_QEMU_TLS_DIR = pathlib.Path("/etc/ncubed/backup/api/qemu-tls")
# Where the management UI's client-cert bundle (to reach the API over mTLS)
# defaults to.
DEFAULT_MGMT_MTLS_DIR = pathlib.Path("/etc/ncubed/backup/management/mtls")

# The API is served over a single transport: HTTPS with **mandatory** mTLS.
# The PKI (CA, server cert, admin client cert) is generated on first boot if
# absent (see pki.py). There is no plain-HTTP and no Unix-socket transport.
DEFAULT_API_HOST = "localhost"
DEFAULT_API_PORT = 8443
DEFAULT_UI_HOST = "localhost"
DEFAULT_UI_PORT = 9443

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
    # Rotation-period cron for chained (`auto`) VMs — when a new period folder
    # (fresh chain) starts. `copy` VMs are standalone fulls (each backup is its
    # own folder), so they have no rotation: it must be unset for a copy, and
    # defaults to monthly for an auto VM.
    rotation: str | None = None
    retention: RetentionPolicy | None = (
        None  # overrides top-level retention for this VM
    )
    # Minimum amount of changed data (bytes) required to run an incremental or
    # differential backup (virtnbdbackup --threshold). When less than this has
    # changed since the last checkpoint the inc/diff is skipped; a full is never
    # skipped. None/unset = always back up. API takes bytes only; the CLI/UI
    # accept human sizes (e.g. "1MB") and convert before sending.
    threshold: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _validate_crons(self) -> Vm:
        if self.schedule is not None:
            _validate_cron(self.schedule, "schedule")
        if self.type == BackupType.COPY:
            # A copy is a standalone full — each backup lands in its own folder,
            # so a rotation period is meaningless and must not be set.
            if self.rotation is not None:
                raise ValueError(
                    "rotation: 'copy' VMs do not use a rotation (each copy is a "
                    "standalone full in its own folder); leave it unset"
                )
        else:
            if self.rotation is None:
                self.rotation = "0 0 1 * *"  # monthly default for chained VMs
            _validate_cron(self.rotation, "rotation")
        return self


class Hypervisor(_Model):
    name: str
    # Substituted into `uri`'s {fqdn}. Optional: a local URI (qemu:///system)
    # needs none, so it may be omitted or empty.
    fqdn: str | None = None
    uri: str = "qemu+ssh://root@{fqdn}/system"  # {fqdn} substituted at run time
    nbd_ip: str | None = None
    nbd_tls: bool = False
    # Per-hypervisor override for the max simultaneous backups on this host;
    # None uses system.max_concurrent_backups_per_hypervisor.
    max_concurrent_backups: int | None = Field(default=None, ge=1)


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
    # The server-facing TLS the listeners present. The paths default to the
    # bootstrap output under DEFAULT_TLS_DIR; first boot generates the files there
    # if they don't exist (see serve._ensure_tls), placing the CA
    # (cacert.pem + cacert.key) + client certs under `system.pki`. Point cert/key/
    # cacert elsewhere (to existing files) to supply your own server TLS.
    server_names: list[str] = Field(
        default_factory=list
    )  # extra SANs for the server cert
    cert: pathlib.Path = Field(default_factory=lambda: DEFAULT_TLS_DIR / "server.pem")
    key: pathlib.Path = Field(default_factory=lambda: DEFAULT_TLS_DIR / "server.key")
    cacert: pathlib.Path = Field(default_factory=lambda: DEFAULT_TLS_DIR / "cacert.pem")

    def files_present(self) -> bool:
        """True when the cert, key and CA cert all exist on disk."""
        return all(
            pathlib.Path(p).exists() for p in (self.cert, self.key, self.cacert)
        )


class ApiConfig(_Model):
    # Server TLS is shared at the service level (ServiceConfig.tls), not here.
    # Whether to run the API is `backup_server.enabled`, not a field here.
    host: str = DEFAULT_API_HOST  # HTTPS bind address
    port: int = DEFAULT_API_PORT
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
    region: JsmRegion = JsmRegion.US  # selects the alerts endpoint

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

    # The API's private PKI dir: the CA key (issuance) + the minted admin/ui-user
    # client certs are bootstrapped here (see pki.py).
    pki: pathlib.Path = DEFAULT_PKI_DIR
    # SSH identity + pinned known_hosts for qemu+ssh:// connections.
    qemu_ssh: pathlib.Path = DEFAULT_QEMU_SSH_DIR
    # Client certs for qemu+tls:// connections; passed as `?pkipath=<dir>` on a
    # qemu+tls URI. Populate with clientcert.pem/clientkey.pem/cacert.pem (e.g.
    # from `cmk issueCertificate`). Not otherwise wired yet.
    qemu_tls: pathlib.Path = DEFAULT_QEMU_TLS_DIR
    max_workers: int | None = None  # max simultaneous backups (default: CPU count)
    # Max simultaneous backups per hypervisor; excess backups queue (they are
    # not skipped). A per-hypervisor override wins (Hypervisor.max_concurrent_backups).
    max_concurrent_backups_per_hypervisor: int = Field(default=2, ge=1)
    # How often (seconds) the per-VM storage breakdown is recomputed in the
    # background. The Storage view serves the last snapshot instantly instead of
    # walking the whole backup volume on every open; a walk is also triggered
    # (debounced) whenever a backup finishes. Default 15 min.
    storage_refresh_seconds: int = Field(default=900, ge=10)
    # Read-only file-restore mounts (see MountManager): where a mapped backup's
    # filesystems are mounted, and the pool of /dev/nbdN device indices the mapper
    # may claim. The nbd kernel module must be loaded on the host with partition
    # support (`modprobe nbd max_part=16`) and /dev/nbd* exposed to the container.
    mount_dir: pathlib.Path = pathlib.Path("/var/tmp/nc-backup-mounts")
    # Device indices usable for mounts (/dev/nbd{first..last}). Keep clear of any
    # indices virtnbdbackup itself might use; a mount claims one for its lifetime.
    mount_nbd_first: int = Field(default=8, ge=0)
    mount_nbd_last: int = Field(default=15, ge=0)
    # Auto-close a mount left idle (no browse/download) this long, so a forgotten
    # session never leaks a block device + mount indefinitely. 0 disables reaping.
    mount_idle_timeout_seconds: int = Field(default=1800, ge=0)
    # How long to wait for virtnbdmap to report the mapped /dev/nbdN before giving
    # up. A large VM's mapper spends minutes writing its block map before it
    # reports "Done mapping", so this must comfortably exceed that; raise it for
    # very large disks. 0 = wait indefinitely (bounded only by the mapper staying
    # alive — if it exits, the mount fails at once regardless).
    mount_ready_timeout_seconds: int = Field(default=600, ge=0)

    @model_validator(mode="after")
    def _validate_mount_pool(self) -> SystemConfig:
        if self.mount_nbd_last < self.mount_nbd_first:
            raise ValueError("mount_nbd_last must be >= mount_nbd_first")
        return self


class BackupConfig(_Model):
    """What/where to back up."""

    dir: pathlib.Path | None = None  # base directory backups are written to
    # Default retention: 2 months. Set explicitly to null to keep forever.
    retention: RetentionPolicy | None = Field(
        default_factory=lambda: RetentionPolicy(count=2, unit=RetentionUnit.MONTHS)
    )
    # Free space (percent of the backup volume) that must remain after this and
    # every running/queued backup completes; a backup that would breach it is
    # refused at start time. 0 disables the check.
    min_free_percent: float = Field(default=10, ge=0, le=100)


class RunnerConfig(_Model):
    """How virtnbdbackup/virtnbdrestore are invoked (global per backup server)."""

    backup_command: str = "virtnbdbackup"
    restore_command: str = "virtnbdrestore"
    map_command: str = (
        "virtnbdmap"  # maps a chain to /dev/nbdN for read-only file restores
    )
    virsh_command: str = (
        "virsh"  # used for discovery + recovery (same privilege as runner)
    )
    keyscan_command: str = (
        "ssh-keyscan"  # collects hypervisor SSH host keys (hostkeys API)
    )
    start_domain: bool = True
    scratch_dir: pathlib.Path = pathlib.Path("/var/tmp")
    # Per-virsh-call timeout (seconds) for discovery/recovery probes; bounds
    # how long an unreachable hypervisor can stall a backup submission.
    discovery_timeout: float = Field(default=30, gt=0)
    # Wall-clock ceiling (seconds) for a backup/restore run; a job past it is
    # cancelled via the normal SIGTERM→SIGKILL path and marked failed.
    # None (default) = no limit.
    job_timeout: float | None = Field(default=None, gt=0)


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


# ---- service-level config (backup server + management UI in one file) --------


class BackupServerConfig(AppConfig):
    """The backup API config, plus a service-level enable flag.

    Subclasses AppConfig so every consumer (api.py, scheduler.py, jobs.py) keeps
    receiving an AppConfig-compatible object — only `serve-api` reads `enabled`.
    """

    enabled: bool = True


class AuthMode(enum.StrEnum):
    NONE = "none"  # no login (dev; bind to localhost)
    LOCAL = "local"  # a single fixed user
    OAUTH = "oauth"  # OpenID Connect


class LocalAuthConfig(_Model):
    username: str
    password: str  # plaintext (dev) or a "pbkdf2_sha256$iters$salt$hash" string

    secret_fields: ClassVar[tuple[str, ...]] = ("password",)


class OAuthConfig(_Model):
    issuer: str  # OIDC discovery base ({issuer}/.well-known/openid-configuration)
    client_id: str
    client_secret: str
    redirect_base: str  # + /auth/callback (must be registered at the provider)
    scopes: list[str] = Field(default_factory=lambda: ["openid", "email", "profile"])

    secret_fields: ClassVar[tuple[str, ...]] = ("client_secret",)


class AuthConfig(_Model):
    mode: AuthMode = AuthMode.NONE
    local: LocalAuthConfig | None = None
    oauth: OAuthConfig | None = None

    @model_validator(mode="after")
    def _mode_requires_block(self) -> AuthConfig:
        if self.mode == AuthMode.LOCAL and self.local is None:
            raise ValueError("auth.mode=local requires auth.local")
        if self.mode == AuthMode.OAUTH and self.oauth is None:
            raise ValueError("auth.mode=oauth requires auth.oauth")
        return self


class ManagedServer(_Model):
    """A backup server the management UI (and CLI) reach over mTLS."""

    id: str  # used in /s/{id}/... URLs and `client --server <id>`
    label: str  # shown in the UI picker
    url: str  # backend base URL, e.g. https://host:8443
    # Client bundle the UI/CLI present over mTLS; defaults to the ui-user bundle
    # under DEFAULT_MGMT_MTLS_DIR (the entrypoint stages it there from the PKI).
    cert: pathlib.Path = Field(
        default_factory=lambda: DEFAULT_MGMT_MTLS_DIR / "ui-user.pem"
    )
    key: pathlib.Path = Field(
        default_factory=lambda: DEFAULT_MGMT_MTLS_DIR / "ui-user.key"
    )
    cacert: pathlib.Path = Field(  # CA that signed the server cert
        default_factory=lambda: DEFAULT_MGMT_MTLS_DIR / "cacert.pem"
    )
    default: bool = False  # the CLI's default target when --server is omitted


class ManagementConfig(_Model):
    """The web UI / management gateway."""

    enabled: bool = False
    host: str = DEFAULT_UI_HOST
    port: int = DEFAULT_UI_PORT
    https: bool = True  # serve over the shared TLS cert (else plain HTTP)
    session_secret: str | None = None  # signs the session cookie; random if unset
    # Idle-session timeout: a logged-in session with no requests for this many
    # minutes is expired and must re-authenticate. Sliding — each request resets
    # the clock. 0 disables it. Applies to `local` and `oauth` sessions (`none`
    # has no session); an `oauth` session is additionally capped by the IdP access
    # token's own expiry, whichever comes first.
    session_idle_timeout_minutes: int = Field(default=30, ge=0)
    auth: AuthConfig = Field(default_factory=AuthConfig)
    servers: list[ManagedServer] = Field(default_factory=list)

    secret_fields: ClassVar[tuple[str, ...]] = ("session_secret",)

    @model_validator(mode="after")
    def _unique_and_single_default(self) -> ManagementConfig:
        ids = [s.id for s in self.servers]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate management server id")
        if sum(1 for s in self.servers if s.default) > 1:
            raise ValueError("at most one management server may be default")
        return self

    def default_server(self) -> ManagedServer | None:
        """The CLI's implicit target: the marked default, else the first."""
        return next((s for s in self.servers if s.default), None) or (
            self.servers[0] if self.servers else None
        )


class ServiceConfig(_Model):
    """The whole service: shared TLS + the two (independently enabled) parts."""

    tls: TlsConfig = Field(default_factory=TlsConfig)
    backup_server: BackupServerConfig = Field(default_factory=BackupServerConfig)
    management: ManagementConfig = Field(default_factory=ManagementConfig)


# Top-level keys that mark a file as already using the new nested schema.
_SERVICE_KEYS = {"tls", "backup_server", "management"}
# Top-level keys of the legacy flat AppConfig layout.
_LEGACY_KEYS = {
    "system",
    "backup",
    "runner",
    "notifications",
    "api",
    "scheduler",
    "clusters",
}


def _migrate_legacy(data: dict[str, Any]) -> dict[str, Any]:
    """Wrap a legacy flat AppConfig dict as `backup_server`, lifting api.tls to
    the shared top-level `tls`. A file already in the nested schema is returned
    unchanged."""
    if not data or _SERVICE_KEYS & data.keys() or not (_LEGACY_KEYS & data.keys()):
        return data
    backup = copy.deepcopy(data)  # never mutate the caller's (nested) dict
    tls = (
        (backup.get("api") or {}).pop("tls", None)
        if isinstance(backup.get("api"), dict)
        else None
    )
    migrated: dict[str, Any] = {"backup_server": backup}
    if tls:
        migrated["tls"] = tls
    return migrated


def save_service_config(config: ServiceConfig, path: pathlib.Path | str) -> None:
    """Write the whole unified config to YAML atomically."""
    path = pathlib.Path(path)
    text = yaml.safe_dump(
        config.model_dump(mode="json"), sort_keys=False, default_flow_style=False
    )
    _atomic_write(path, text)


def _harden_management(service: ServiceConfig, path: pathlib.Path) -> None:
    """Hash a plaintext local password and generate a missing session secret,
    persisting both so the plaintext never lingers and sessions survive a
    restart. Only runs when management is enabled; best-effort on write."""
    mgmt = service.management
    if not mgmt.enabled:
        return
    changed = False
    local = mgmt.auth.local
    if (
        mgmt.auth.mode == AuthMode.LOCAL
        and local is not None
        and not is_hashed(local.password)
    ):
        local.password = hash_password(local.password)
        changed = True
        logger.info("hashed the plaintext management password")
    if not mgmt.session_secret:
        mgmt.session_secret = secrets.token_hex(32)
        changed = True
        logger.info("generated a management session_secret")
    if changed:
        try:
            save_service_section(path, "management", mgmt.model_dump(mode="json"))
        except OSError as exc:
            logger.warning("could not persist management secrets to %s: %s", path, exc)


def load_service_config(
    path: pathlib.Path | str, *, initialize: bool = False
) -> ServiceConfig:
    """Parse the unified YAML config (or defaults if absent). Auto-migrates a
    legacy flat AppConfig file.

    With `initialize` (set by the serve commands), the config is prepared for a
    running service: a default file is written when none exists, and management
    secrets are hardened (plaintext password → hash, missing session secret →
    generated) and persisted. Both are best-effort — a read-only dir logs a
    warning and falls back to in-memory values. Read-only callers (the CLI,
    tests) leave `initialize` False so a load never has side effects.
    """
    path = pathlib.Path(path)
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        service = ServiceConfig.model_validate(_migrate_legacy(data))
    else:
        service = ServiceConfig()
        if initialize:
            try:
                save_service_config(service, path)
                logger.info("wrote a default config to %s", path)
            except OSError as exc:
                logger.warning("could not write a default config to %s: %s", path, exc)
    if initialize:
        _harden_management(service, path)
    return service


def save_service_section(path: pathlib.Path | str, key: str, section: Any) -> None:
    """Atomically replace ONE top-level section, preserving the others.

    `section` is a JSON-serializable dict (a model dump). Used by the backup API
    (key="backup_server") and TLS bootstrap (key="tls") so neither clobbers the
    management section written only from the file.
    """
    if key not in _SERVICE_KEYS:
        raise ValueError(f"unknown service section '{key}'")
    path = pathlib.Path(path)
    data: dict[str, Any] = {}
    if path.exists():
        with open(path, "r", encoding="utf-8") as f:
            data = _migrate_legacy(yaml.safe_load(f) or {})
    data[key] = section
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


def _redact_in_place(model: BaseModel, data: dict[str, Any]) -> None:
    """Mask every field a model (or any nested model) lists in `secret_fields`."""
    for name in getattr(model, "secret_fields", ()):
        if data.get(name) is not None:
            data[name] = REDACTED
    for name, value in data.items():
        attr = getattr(model, name, None)
        if isinstance(attr, BaseModel) and isinstance(value, dict):
            _redact_in_place(attr, value)
        elif isinstance(attr, list) and isinstance(value, list):
            for item_model, item_data in zip(attr, value):
                if isinstance(item_model, BaseModel) and isinstance(item_data, dict):
                    _redact_in_place(item_model, item_data)


def redacted_dict(config: BaseModel) -> dict[str, Any]:
    """JSON-serializable dump with secret values masked (for API responses).

    Generic: walks the model tree and masks any field named in a
    `secret_fields` ClassVar (notification provider keys, management
    passwords/OAuth secrets, ...), so a new secret field only needs to be
    declared on its model to be redacted everywhere.
    """
    data = config.model_dump(mode="json")
    _redact_in_place(config, data)
    return data
