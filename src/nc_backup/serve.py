"""Run the control-plane API with uvicorn over HTTPS with **mandatory** mTLS.

One transport only. The server consumes TLS material but never generates it: it
requires the server cert + key + CA (``nbctl tls init``) and, for the API, the
client CA (``nbctl pki init``) on startup and exits otherwise. uvicorn then gets
``ssl_cert_reqs=CERT_REQUIRED`` plus a protocol that lifts the peer cert into
the ASGI scope for authorization.

Binding: ``localhost`` binds both loopback addresses, the IPv6 wildcard ``::``
binds one dual-stack socket, anything else is bound as-is.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import os
import pathlib
import socket
import sqlite3
import ssl
import tempfile
from typing import Any

import uvicorn
from pydantic import ValidationError

from . import config_store
from .api import create_api_app
from .auth.security import ClientCertProtocol, server_cert_names
from .config import (
    ca_cert,
    client_ca_cert,
    load_api_config,
    load_gateway_config,
    server_cert,
    server_key,
    tls_files_present,
)

# Handler/format/level setup is central (__main__.configure_logging, called
# once at startup); modules — this one included — only ever name themselves.
logger = logging.getLogger(__name__)


# How long a Ctrl+C / SIGTERM waits for in-flight requests before force-closing
# the stragglers. Long-lived SSE streams never end on their own, so without a
# ceiling uvicorn would wait forever.
_GRACEFUL_SHUTDOWN_SECONDS = 3


class _ShutdownCancelledFilter(logging.Filter):
    """Drop uvicorn's two ERROR records for SSE streams force-cancelled at shutdown.

    An SSE stream open on Ctrl+C/SIGTERM outlives the graceful-shutdown window and
    is force-cancelled — expected teardown, not an error. Both records carry the
    stable marker "graceful shutdown exceeded", in the message or the exception;
    matching that rather than an exact string survives uvicorn's rewordings (the
    one-line form has no ``exc_info`` to match on).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        if record.exc_info and record.exc_info[1] is not None:
            text += f" {record.exc_info[1]}"
        return "graceful shutdown exceeded" not in text


def _quiet_shutdown_cancellations() -> None:
    logging.getLogger("uvicorn.error").addFilter(_ShutdownCancelledFilter())


class _HealthProbeFilter(logging.Filter):
    """Drop uvicorn's access line for the container healthcheck's `GET /health`.

    The probe runs every 15s against both listeners, so at INFO its lines bury real
    traffic while saying nothing `docker ps` doesn't. Only a *passing* probe is
    dropped: any other status is an anomaly worth a line. Matched on uvicorn's
    access args (client, method, path, version, status); an unexpected shape keeps
    the record, so a format change costs noise rather than swallowed access logs.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) == 5:
            return not (args[1] == "GET" and args[2] == "/health" and args[4] == 200)
        return True


def _quiet_health_probes(log_level: str | int) -> None:
    """Hide the healthcheck's access lines, except when serving at debug level."""
    if str(log_level).lower() == "debug":
        return
    logging.getLogger("uvicorn.access").addFilter(_HealthProbeFilter())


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
    log_level: str = "info",
    *,
    mtls: bool = True,
) -> uvicorn.Config:
    """A uvicorn Config for an HTTPS listener; mandatory mTLS by default.

    `mtls=False` (the gateway) still serves HTTPS from the same cert/key but
    lets clients in without a certificate — browsers authenticate per-session
    instead. Both listeners accept TLS 1.3 only."""
    mtls_kwargs: dict[str, object] = (
        {
            "ssl_ca_certs": str(client_ca_cert()),
            "ssl_cert_reqs": ssl.CERT_REQUIRED,  # reject clients without a CA-signed cert
            "http": ClientCertProtocol,  # lift the peer cert into the ASGI scope
        }
        if mtls
        else {}
    )
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        loop="auto",  # use uvloop when installed (it is), else fall back to asyncio
        ssl_certfile=str(server_cert()),
        ssl_keyfile=str(server_key()),
        server_header=False,  # don't advertise the server software (least disclosure)
        # No reverse proxy fronts these listeners, so never trust X-Forwarded-* —
        # a client could otherwise spoof request.client.
        proxy_headers=False,
        # Open SSE streams would otherwise make a Ctrl+C/SIGTERM wait forever.
        timeout_graceful_shutdown=_GRACEFUL_SHUTDOWN_SECONDS,
        **mtls_kwargs,
    )
    config.load()  # builds config.ssl, which uvicorn then serves as-is
    config.ssl.minimum_version = ssl.TLSVersion.TLSv1_3
    return config


def _require_tls_present(*, mtls: bool = False) -> None:
    """Fail fast unless the listener's TLS material is present AND loadable.

    The server never generates certificates, only consumes them (`nbctl tls
    init` for the server cert, `nbctl pki init` for the client PKI; both via
    NC_BACKUP_INIT_CERTS=1 in the container). Existence alone is not enough: an
    empty, truncated or mismatched file passes exists() and then blows up deep
    inside uvicorn with an opaque `[SSL] PEM lib` traceback. So load it the way
    the listeners do and fail here with a clear message.

    `mtls` additionally demands the client CA the API listener verifies
    clients against.
    """
    if not tls_files_present():
        logger.error(
            "TLS material missing (need cert=%s, key=%s, cacert=%s). "
            "Generate it first with `nbctl tls init`.",
            server_cert(),
            server_key(),
            ca_cert(),
        )
        raise SystemExit(1)

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    try:
        ctx.load_verify_locations(cafile=str(ca_cert()))
    except (ssl.SSLError, OSError) as exc:
        logger.error(
            "CA cert '%s' is not loadable (%s). Regenerate it with `nbctl tls init`.",
            ca_cert(),
            exc,
        )
        raise SystemExit(1) from exc
    try:
        ctx.load_cert_chain(certfile=str(server_cert()), keyfile=str(server_key()))
    except (ssl.SSLError, OSError) as exc:
        # Covers empty/truncated/mismatched cert or key and password-protected
        # keys — the material exists but can't serve TLS.
        logger.error(
            "TLS cert/key not loadable (cert=%s, key=%s): %s. The files must be "
            "unencrypted PEM and the key must match the cert; regenerate with "
            "`nbctl tls init`.",
            server_cert(),
            server_key(),
            exc,
        )
        raise SystemExit(1) from exc

    if not mtls:
        return
    try:
        ctx.load_verify_locations(cafile=str(client_ca_cert()))
    except (ssl.SSLError, OSError) as exc:
        # mTLS is mandatory on the API listener, so a missing/unloadable client
        # CA means nothing could ever connect — refuse to start instead.
        logger.error(
            "client CA '%s' is not loadable (%s). Generate the client PKI with "
            "`nbctl pki init`.",
            client_ca_cert(),
            exc,
        )
        raise SystemExit(1) from exc


def _require_config_dir(config_path: pathlib.Path) -> None:
    """Ensure the config directory exists and is readable + writable, else exit.

    The service must persist config edits there, so a permission problem is fatal;
    fail fast rather than crashing mid-request later.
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


def _load_service(config_path: pathlib.Path, loader: Any) -> Any:
    """Load a service config with `loader`, exiting on an invalid file."""
    _require_config_dir(config_path)  # both services persist config here
    try:
        return loader(config_path, initialize=True)
    except ValidationError as exc:
        logger.error(
            "Invalid configuration in '%s': %s",
            config_path,
            exc.errors(include_input=False, include_context=False, include_url=False),
        )
        raise SystemExit(1)
    except ValueError as exc:  # refused while hardening (e.g. example password)
        logger.error("Invalid configuration in '%s': %s", config_path, exc)
        raise SystemExit(1)


def _run(config: uvicorn.Config, host: str, port: int) -> None:
    """Serve on explicitly bound sockets; exit quietly on Ctrl+C.

    Bind through _listen_sockets, not uvicorn's own host binding: an IPv6
    wildcard ("::") is then created with IPV6_V6ONLY=0 so it also accepts
    IPv4. uvicorn.run(host="::") binds IPv6-only, which silently refuses
    (RSTs) IPv4 clients."""
    _quiet_shutdown_cancellations()
    _quiet_health_probes(config.log_level)
    server = uvicorn.Server(config)
    try:
        server.run(sockets=_listen_sockets(host, port))
    except KeyboardInterrupt:
        # Ctrl+C: uvicorn has already run its graceful shutdown; Python 3.14's
        # asyncio.run re-raises the SIGINT as KeyboardInterrupt. Swallow it so we
        # exit cleanly instead of dumping a traceback. (systemd stops send
        # SIGTERM, which uvicorn handles without raising.)
        logger.info("shutting down")


def serve_api(
    config_path: pathlib.Path | str,
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    """Run the backup control-plane API (a separate process from the gateway)."""
    path = pathlib.Path(config_path)
    _require_config_dir(path)
    try:
        config = config_store.at_start(
            path, lambda: _load_service(path, load_api_config).backup_server
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        logger.error("could not restore '%s' from the database: %s", path, exc)
        raise SystemExit(1)
    _require_tls_present(mtls=True)

    app = create_api_app(
        config=config,
        config_path=path,
        # Audience binding for gateway assertions: the names our own TLS cert carries.
        assertion_servers=server_cert_names(server_cert()),
    )

    bind_host = host or config.config.api.host
    bind_port = port or config.config.api.port
    logger.info(
        "listening on https://%s:%s (mTLS required, client CA=%s)",
        bind_host,
        bind_port,
        client_ca_cert(),
    )
    _run(https_config(app, bind_host, bind_port, log_level), bind_host, bind_port)


class _RedactCallbackQuery(logging.Filter):
    """Keep the OIDC callback's authorization code and state out of the access log."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        # uvicorn.access args: (client, method, path with query, http version, status)
        if (
            isinstance(args, tuple)
            and len(args) > 2
            and str(args[2]).startswith("/auth/callback?")
        ):
            record.args = (*args[:2], "/auth/callback?<redacted>", *args[3:])
        return True


def serve_gateway(
    config_path: pathlib.Path | str,
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    """Run the gateway (a separate process from the backup API)."""
    from .gateway.app import create_app

    path = pathlib.Path(config_path)
    service = _load_service(path, load_gateway_config)
    config = service.gateway
    _require_tls_present()

    app = create_app(config, config_path=path)

    bind_host = host or config.host
    bind_port = port or config.port
    logger.info(
        "listening on https://%s:%s (CA=%s)",
        bind_host,
        bind_port,
        ca_cert(),
    )
    server_config = https_config(app, bind_host, bind_port, log_level, mtls=False)
    # After https_config: uvicorn configures its loggers when the Config is built.
    logging.getLogger("uvicorn.access").addFilter(_RedactCallbackQuery())
    _run(server_config, bind_host, bind_port)
