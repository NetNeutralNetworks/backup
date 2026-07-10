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
import os
import pathlib
import socket
import ssl
import tempfile

import uvicorn
from pydantic import ValidationError

from . import pki
from .api import create_app
from .config import AppConfig, TlsConfig, load_config, save_config
from .log import configure_logging
from .security import ClientCertProtocol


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
        ssl_certfile=str(tls.cert),
        ssl_keyfile=str(tls.key),
        ssl_ca_certs=str(tls.ca),
        ssl_cert_reqs=ssl.CERT_REQUIRED,  # reject any client without a CA-signed cert
        http=ClientCertProtocol,  # lift the peer cert into the ASGI scope
    )


def _ensure_tls(config: AppConfig, config_path: pathlib.Path, logger) -> bool:
    """Ensure the config has usable TLS material, bootstrapping a PKI if needed.

    Sets the resolved paths on `config` and persists them (creating the config
    file if none exists). Returns True if a bootstrap happened, False if the
    operator supplied their own TLS.
    """
    if config.api.tls.complete:
        return False  # operator supplied their own cert/key/ca — respect it

    tls_dir = config.api.tls.dir or pki.DEFAULT_TLS_DIR
    resolved = pki.bootstrap(
        tls_dir,
        admin_cn=config.api.admin_cn,
        server_names=config.api.tls.server_names,
        hostname=socket.gethostname(),
    )
    config.api.tls.cert = resolved.server_cert
    config.api.tls.key = resolved.server_key
    config.api.tls.ca = resolved.ca_cert
    config.api.tls.ca_key = resolved.ca_key
    logger.info(
        "PKI ready in %s; admin bundle: %s , %s , %s",
        resolved.tls_dir,
        resolved.admin_cert,
        resolved.admin_key,
        resolved.ca_cert,
    )
    # Persist the resolved paths — creating the config file if none exists.
    # save_config dumps the full loaded config, so an existing file's contents
    # (clusters/VMs) are preserved and augmented with the TLS paths.
    try:
        save_config(config, config_path)
    except OSError as exc:
        logger.warning(
            "could not persist bootstrapped TLS paths to %s: %s", config_path, exc
        )
    return True


def _require_config_dir(config_path: pathlib.Path, logger) -> None:
    """Ensure the config directory exists and is readable + writable, else exit.

    The service must read the config file and write to its directory (persist the
    bootstrapped TLS paths, config edits, and the PKI when `tls.dir` defaults
    under it). A permission problem there is fatal and unrecoverable, so fail
    fast with a clear message rather than crashing mid-request later.
    """
    cfg_dir = config_path.parent
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.error("cannot create config directory '%s': %s", cfg_dir, exc)
        raise SystemExit(1)
    try:  # writability probe (mirrors save_config's atomic write)
        fd, tmp = tempfile.mkstemp(dir=str(cfg_dir), prefix=".nc-backup-perm-")
        os.close(fd)
        os.unlink(tmp)
    except OSError as exc:
        logger.error("config directory '%s' is not writable: %s", cfg_dir, exc)
        raise SystemExit(1)
    if config_path.exists() and not os.access(config_path, os.R_OK):
        logger.error("config file '%s' is not readable", config_path)
        raise SystemExit(1)


def serve(
    config_path: pathlib.Path | str,
    host: str | None = None,
    port: int | None = None,
    log_level: str = "info",
) -> None:
    # uvicorn understands "trace"; Python's logging does not — map it to DEBUG.
    py_level = "DEBUG" if log_level == "trace" else log_level.upper()
    logger = configure_logging(py_level)

    path = pathlib.Path(config_path)
    _require_config_dir(path, logger)
    loaded = path.exists()
    try:
        config = load_config(path)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    if not config.api.enabled:
        logger.warning("api.enabled is false; nothing to serve.")
        return

    if loaded:
        logger.info("Loaded configuration from '%s'.", path)
    else:
        logger.warning("No config at '%s'; using defaults + first-boot PKI.", path)

    try:
        _ensure_tls(config, path, logger)
    except OSError as exc:
        logger.error("could not bootstrap TLS material: %s", exc)
        raise SystemExit(1)

    app = create_app(config=config, config_path=path, config_loaded=loaded)

    bind_host = host or config.api.host
    bind_port = port or config.api.port
    logger.info(
        "listening on https://%s:%s (mTLS required, CA=%s)",
        bind_host,
        bind_port,
        config.api.tls.ca,
    )
    server = uvicorn.Server(
        https_config(app, bind_host, bind_port, config.api.tls, log_level)
    )
    try:
        server.run(sockets=_listen_sockets(bind_host, bind_port))
    except KeyboardInterrupt:
        # Ctrl+C: uvicorn has already run its graceful shutdown; Python 3.14's
        # asyncio.run re-raises the SIGINT as KeyboardInterrupt. Swallow it so we
        # exit cleanly instead of dumping a traceback. (systemd stops send
        # SIGTERM, which uvicorn handles without raising.)
        logger.info("shutting down")
