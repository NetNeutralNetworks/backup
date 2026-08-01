"""Run the control-plane API with uvicorn over HTTPS with **mandatory** mTLS.

There is a single transport. The server **consumes** TLS material but never
generates it: on startup it requires cert + key + CA to be present and exits
otherwise (generate them with ``nbctl pki init``). uvicorn is then configured
with ``ssl_cert_reqs=CERT_REQUIRED`` and a protocol that lifts the peer cert into
the ASGI scope for authorization.

HTTPS binding:
- ``localhost`` binds both loopback addresses; the IPv6 wildcard ``::`` binds a
  single dual-stack socket; any other address is bound as-is.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import os
import pathlib
import socket
import ssl
import tempfile

import uvicorn
from pydantic import ValidationError

from .api import create_api_app
from .config import (
    TlsConfig,
    load_api_config,
    load_management_config,
)
from .security import ClientCertProtocol, server_cert_names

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

    with contextlib.suppress(ValueError):  # host is not an IP literal
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(host).version == 6
            else socket.AF_INET
        )
        return [_bind(family, host, port)]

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
        server_header=False,  # don't advertise the server software (least disclosure)
        # No reverse proxy fronts this listener (it terminates mTLS directly), so
        # never trust X-Forwarded-* — a client could otherwise spoof request.client.
        proxy_headers=False,
        # Open SSE streams would otherwise make a Ctrl+C/SIGTERM wait forever.
        timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
    )


def _require_tls_present(tls: TlsConfig) -> None:
    """Fail fast unless the server's TLS material is present AND loadable.

    The server only consumes TLS material; it never generates PKI. The CA +
    server + admin/ui/metrics certs are generated (idempotently) by the CLI:
    `nbctl pki init` (or set NC_BACKUP_INIT_CERTS=1 in the container),
    which also stages the UI's client bundle. Refuse to start otherwise.

    Existence alone is not enough: an empty, truncated, or mismatched file
    passes a bare exists() check and then blows up deep inside uvicorn with an
    opaque `[SSL] PEM lib` traceback. So we load the material the same way the
    listeners do — parse the CA, then load the cert chain (which also verifies
    the key parses and matches the cert) — and fail here with a clear message.
    """
    if not tls.files_present():
        logger.error(
            "TLS material missing (need cert=%s, key=%s, cacert=%s). "
            "Generate it first with `nbctl pki init`.",
            tls.cert,
            tls.key,
            tls.cacert,
        )
        raise SystemExit(1)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.load_verify_locations(cafile=str(tls.cacert))
    except (ssl.SSLError, OSError) as exc:
        logger.error(
            "CA cert '%s' is not loadable (%s). Regenerate it with `nbctl pki init`.",
            tls.cacert,
            exc,
        )
        raise SystemExit(1) from exc
    try:
        ctx.load_cert_chain(certfile=str(tls.cert), keyfile=str(tls.key))
    except (ssl.SSLError, OSError) as exc:
        # Covers empty/truncated/mismatched cert or key and password-protected
        # keys — the material exists but can't serve TLS.
        logger.error(
            "TLS cert/key not loadable (cert=%s, key=%s): %s. The files must be "
            "unencrypted PEM and the key must match the cert; regenerate with "
            "`nbctl pki init`.",
            tls.cert,
            tls.key,
            exc,
        )
        raise SystemExit(1) from exc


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
    _require_config_dir(path)  # API persists config here; must be writable
    try:
        service = load_api_config(path, initialize=True)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    config = service.backup_server
    _require_tls_present(service.tls)

    app = create_api_app(
        config=config,
        config_path=path,
        # Audience binding for ui assertions: the names our own TLS cert carries.
        assertion_servers=server_cert_names(service.tls.cert),
    )

    bind_host = host or config.config.api.host
    bind_port = port or config.config.api.port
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
        service = load_management_config(path, initialize=True)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    config = service.management
    _require_tls_present(service.tls)

    app = create_ui_app(config)

    bind_host = host or config.host
    bind_port = port or config.port
    logger.info(
        "listening on https://%s:%s (CA=%s)",
        bind_host,
        bind_port,
        service.tls.cacert,
    )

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
            server_header=False,  # don't advertise the server software (least disclosure)
            proxy_headers=False,  # no proxy in front; don't trust X-Forwarded-*
            ssl_certfile=str(service.tls.cert),
            ssl_keyfile=str(service.tls.key),
        )
    )
    _quiet_shutdown_cancellations()
    try:
        server.run(sockets=_listen_sockets(bind_host, bind_port))
    except KeyboardInterrupt:
        # Ctrl+C: uvicorn has already run its graceful shutdown; Python 3.14's
        # asyncio.run re-raises the SIGINT as KeyboardInterrupt. Swallow it so
        # we exit cleanly instead of dumping a traceback.
        logger.info("shutting down")
