"""Run the control-plane API with uvicorn over HTTPS with **mandatory** mTLS.

There is a single transport. On startup, if the operator hasn't supplied a full
TLS config (cert + key + ca), the service **bootstraps its own PKI** (CA, server
cert, admin client cert) under the TLS directory (see ``pki.py``) and persists
the resolved paths back to the config file. uvicorn is then configured with
``ssl_cert_reqs=CERT_REQUIRED`` and a protocol that lifts the peer cert into the
ASGI scope for authorization.

HTTPS binding:
- ``localhost`` binds both loopback addresses; the IPv6 wildcard ``::`` binds a
  single dual-stack socket; any other address is bound as-is.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import pathlib
import shutil
import socket
import ssl
import tempfile

import uvicorn
from pydantic import ValidationError

from . import pki
from .api import create_api_app
from .config import (
    DEFAULT_MGMT_MTLS_DIR,
    DEFAULT_PKI_DIR,
    DEFAULT_TLS_DIR,
    ManagementConfig,
    TlsConfig,
    load_service_config,
    save_service_section,
)
from .security import ClientCertProtocol

# Handler/format/level setup is central (log.configure_logging, called once by
# __main__); modules — this one included — only ever name themselves.
logger = logging.getLogger(__name__)


# How long a Ctrl+C / SIGTERM waits for in-flight requests before force-closing
# the stragglers. Long-lived SSE streams (job/event streams, and the UI's
# dashboard stream through the proxy) never end on their own, so without a
# ceiling uvicorn would wait forever.
_GRACEFUL_SHUTDOWN_SECONDS = 3


class _ShutdownCancelledFilter(logging.Filter):
    """Silence uvicorn's graceful-shutdown-timeout noise on `uvicorn.error`.

    When a long-lived SSE stream (job/event/mount stream, or the UI's dashboard
    stream through the proxy) is still open on Ctrl+C/SIGTERM, it outlives the
    graceful-shutdown window and uvicorn force-cancels it. That is expected
    teardown, not an error, but uvicorn logs it at ERROR twice:

    - a one-line "Cancel N running task(s), timeout graceful shutdown exceeded", and
    - a full "Exception in ASGI application" traceback whose ``CancelledError`` reads
      "Task cancelled, timeout graceful shutdown exceeded".

    Both carry the stable marker "graceful shutdown exceeded" (in the message or the
    exception), so we drop exactly those and keep every other record. Matching the
    marker rather than an exact string survives uvicorn's rewordings across versions
    (the one-line form in particular changed, and has no ``exc_info`` to match on).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            text += f" {record.exc_info[1]}"
        return "graceful shutdown exceeded" not in text


def _quiet_shutdown_cancellations() -> None:
    logging.getLogger("uvicorn.error").addFilter(_ShutdownCancelledFilter())


def _bind(
    family: socket.AddressFamily, host: str, port: int, v6only: bool | None = None
) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if (
        family == socket.AF_INET6
        and v6only is not None
        and hasattr(socket, "IPV6_V6ONLY")
    ):
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, int(v6only))
    sock.bind((host, port))
    return sock


def _is_ipv6_wildcard(host: str) -> bool:
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.version == 6 and addr.is_unspecified


def _listen_sockets(host: str, port: int) -> list[socket.socket]:
    """Return the TCP socket(s) to listen on for the given host."""
    if host == "localhost":
        return [
            _bind(socket.AF_INET, "127.0.0.1", port),
            _bind(socket.AF_INET6, "::1", port, v6only=True),
        ]
    if _is_ipv6_wildcard(host):
        return [_bind(socket.AF_INET6, host, port, v6only=False)]

    try:
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(host).version == 6
            else socket.AF_INET
        )
        return [_bind(family, host, port)]
    except ValueError:
        pass

    sockets: list[socket.socket] = []
    seen: set[str] = set()
    for family, _, _, _, sockaddr in socket.getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    ):
        ip = sockaddr[0]
        if ip in seen:
            continue
        seen.add(ip)
        sockets.append(
            _bind(family, ip, port, v6only=(family == socket.AF_INET6) or None)
        )
    return sockets


def https_config(
    app: object,
    host: str,
    port: int,
    tls: TlsConfig,
    log_level: str = "info",
) -> uvicorn.Config:
    """A uvicorn Config for the HTTPS listener with mandatory mTLS."""
    return uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        loop="auto",  # use uvloop when installed (it is), else fall back to asyncio
        ssl_certfile=str(tls.cert),
        ssl_keyfile=str(tls.key),
        ssl_ca_certs=str(tls.cacert),
        ssl_cert_reqs=ssl.CERT_REQUIRED,  # reject any client without a CA-signed cert
        http=ClientCertProtocol,  # lift the peer cert into the ASGI scope
        # Open SSE streams would otherwise make a Ctrl+C/SIGTERM wait forever.
        timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
    )


def _ensure_tls(
    tls: TlsConfig,
    admin_cn: str,
    config_path: pathlib.Path,
    pki_dir: pathlib.Path | None = None,
    tls_dir: pathlib.Path | None = None,
) -> bool:
    """Ensure the shared TLS material exists, bootstrapping a PKI if needed.

    The CA + client certs land in `pki_dir` (`system.pki`); server certs (plus a
    copy of the CA cert) land in `tls_dir` (fixed at DEFAULT_TLS_DIR — there is no
    configurable `tls.dir`; the param exists for tests). Sets the resolved paths
    on `tls` and persists them under the top-level `tls` section (preserving
    backup_server/management). Returns True if a bootstrap happened, False if the
    operator supplied their own TLS.
    """
    if tls.files_present():
        return False  # cert/key/cacert already on disk (own or prior bootstrap)

    tls_dir = tls_dir or DEFAULT_TLS_DIR
    pki_dir = pki_dir or DEFAULT_PKI_DIR
    resolved = pki.bootstrap(
        tls_dir,
        admin_cn=admin_cn,
        server_names=tls.server_names,
        hostname=socket.gethostname(),
        pki_dir=pki_dir,
    )
    tls.cert = resolved.server_cert
    tls.key = resolved.server_key
    tls.cacert = resolved.ca_cert
    logger.info(
        "PKI ready (tls=%s, pki=%s); admin bundle: %s , %s , %s",
        resolved.tls_dir,
        resolved.pki_dir,
        resolved.admin_cert,
        resolved.admin_key,
        resolved.pki_ca_cert,
    )
    try:
        save_service_section(config_path, "tls", tls.model_dump(mode="json"))
    except OSError as exc:
        logger.warning(
            "could not persist bootstrapped TLS paths to %s: %s", config_path, exc
        )
    return True


def _stage_management_mtls(pki_dir: pathlib.Path, cacert: pathlib.Path) -> None:
    """Provision the management UI's mTLS client bundle from the API's PKI.

    The UI must authenticate to the API with the non-admin ``ui-user`` client
    cert, but it must **not** see the API's private PKI (the admin cert and the
    CA key). The API — which owns the CA — copies just the ui-user bundle + the
    CA cert into ``DEFAULT_MGMT_MTLS_DIR`` (the management volume), so the UI
    reads only what it needs. Best-effort: skipped if the sources are absent
    (e.g. operator-supplied server TLS with no minted ui-user) or the target
    isn't writable. Custom ``management.servers`` paths are provisioned by hand.
    """
    sources = {
        "ui-user.pem": pki_dir / "ui-user.pem",
        "ui-user.key": pki_dir / "ui-user.key",
        "cacert.pem": pathlib.Path(cacert),
    }
    if not all(src.exists() for src in sources.values()):
        return
    try:
        DEFAULT_MGMT_MTLS_DIR.mkdir(parents=True, exist_ok=True)
        for name, src in sources.items():
            dst = DEFAULT_MGMT_MTLS_DIR / name
            shutil.copyfile(src, dst)
            dst.chmod(0o600 if name.endswith(".key") else 0o644)
    except OSError as exc:
        logger.warning(
            "could not stage management mTLS bundle in %s: %s",
            DEFAULT_MGMT_MTLS_DIR, exc,
        )
        return
    logger.info("staged management mTLS bundle (ui-user) in %s", DEFAULT_MGMT_MTLS_DIR)


def _require_config_dir(config_path: pathlib.Path) -> None:
    """Ensure the config directory exists and is readable + writable, else exit.

    The service must read the config file and write to its directory (persist the
    bootstrapped TLS paths and config edits). A permission problem there is fatal
    and unrecoverable, so fail fast with a clear message rather than crashing
    mid-request later.
    """
    cfg_dir = config_path.parent
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("cannot create config directory '%s': %s", cfg_dir, exc)
        raise SystemExit(1)
    try:  # writability probe (mirrors the config's atomic write)
        fd, tmp = tempfile.mkstemp(dir=str(cfg_dir), prefix=".nc-backup-perm-")
        os.close(fd)
        os.unlink(tmp)
    except OSError as exc:
        logger.error("config directory '%s' is not writable: %s", cfg_dir, exc)
        raise SystemExit(1)
    if config_path.exists() and not os.access(config_path, os.R_OK):
        logger.error("config file '%s' is not readable", config_path)
        raise SystemExit(1)


def serve_api(
    config_path: pathlib.Path | str,
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    """Run the backup control-plane API (a separate process from the web UI)."""
    path = pathlib.Path(config_path)
    _require_config_dir(path)  # API persists TLS/config here; must be writable
    try:
        service = load_service_config(path, initialize=True)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    config = service.backup_server
    if not config.enabled:
        logger.warning("backup_server.enabled is false; nothing to serve.")
        return

    try:
        _ensure_tls(service.tls, config.api.admin_cn, path, config.system.pki)
    except OSError as exc:
        logger.error("could not bootstrap TLS material: %s", exc)
        raise SystemExit(1)

    # Hand the UI just its client bundle (never the API's private PKI).
    if service.management.enabled:
        _stage_management_mtls(config.system.pki, service.tls.cacert)

    app = create_api_app(config=config, config_path=path, tls=service.tls)

    bind_host = host or config.api.host
    bind_port = port or config.api.port
    logger.info(
        "listening on https://%s:%s (mTLS required, CA=%s)",
        bind_host,
        bind_port,
        service.tls.cacert,
    )
    server = uvicorn.Server(
        https_config(app, bind_host, bind_port, service.tls, log_level)
    )
    _quiet_shutdown_cancellations()
    try:
        server.run(sockets=_listen_sockets(bind_host, bind_port))
    except KeyboardInterrupt:
        # Ctrl+C: uvicorn has already run its graceful shutdown; Python 3.14's
        # asyncio.run re-raises the SIGINT as KeyboardInterrupt. Swallow it so we
        # exit cleanly instead of dumping a traceback. (systemd stops send
        # SIGTERM, which uvicorn handles without raising.)
        logger.info("shutting down")


def serve_management(
    config_path: pathlib.Path | str,
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    """Run the management web UI (a separate process from the backup API)."""
    from .management.app import create_app as create_ui_app

    path = pathlib.Path(config_path)
    _require_config_dir(path)  # generates + hardens the config here
    try:
        service = load_service_config(path, initialize=True)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    mgmt: ManagementConfig = service.management
    if not mgmt.enabled:
        logger.warning("management.enabled is false; nothing to serve.")
        return

    app = create_ui_app(mgmt)
    bind_host = host or mgmt.host
    bind_port = port or mgmt.port

    ssl_kwargs: dict[str, object] = {}
    scheme = "http"
    if mgmt.https:
        tls = service.tls
        if not (pathlib.Path(tls.cert).exists() and pathlib.Path(tls.key).exists()):
            logger.error(
                "management.https is true but the server cert/key are missing "
                "(%s). Start the backup service to bootstrap TLS, point "
                "tls.cert/key at existing files, or set management.https: false.",
                tls.cert,
            )
            raise SystemExit(1)
        ssl_kwargs = {
            "ssl_certfile": str(tls.cert),
            "ssl_keyfile": str(tls.key),
        }
        scheme = "https"

    logger.info("management UI on %s://%s:%s", scheme, bind_host, bind_port)
    _quiet_shutdown_cancellations()
    # Bind through _listen_sockets (as serve_api does), not uvicorn's own
    # host binding: an IPv6 wildcard ("::") is then created with IPV6_V6ONLY=0
    # so it also accepts IPv4. uvicorn.run(host="::") binds IPv6-only, which
    # silently refuses (RSTs) IPv4 clients reaching the UI remotely.
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=bind_host,
            port=bind_port,
            log_level=log_level,
            loop="auto",  # use uvloop when installed (it is), else fall back to asyncio
            timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
            **ssl_kwargs,
        )
    )
    try:
        server.run(sockets=_listen_sockets(bind_host, bind_port))
    except KeyboardInterrupt:
        # Ctrl+C: uvicorn has already run its graceful shutdown; Python 3.14's
        # asyncio.run re-raises the SIGINT as KeyboardInterrupt. Swallow it so
        # we exit cleanly instead of dumping a traceback.
        logger.info("shutting down")
