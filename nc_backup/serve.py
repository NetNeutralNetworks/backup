"""Run the control-plane API with uvicorn.

Runs plain HTTP for now; mTLS enforcement arrives in the security-hardening
slice. The scheduler and notifications heartbeat start in the app lifespan.
Tolerates a missing config file so the service starts on defaults during local
iteration.

Binding:
- ``localhost`` (the default) binds **both loopback addresses** — a dedicated
  socket on ``127.0.0.1`` and one on ``::1`` — so the service is reachable over
  IPv4 and IPv6 loopback but not exposed on any external interface.
- The IPv6 wildcard ``::`` binds a single dual-stack socket (``IPV6_V6ONLY``
  off) accepting IPv6 and IPv4 on all interfaces, independent of the host's
  ``net.ipv6.bindv6only`` sysctl.
- Any other specific address is bound as-is.
"""

from __future__ import annotations

import ipaddress
import pathlib
import socket

import uvicorn
from pydantic import ValidationError

from .config import load_config
from .api import create_app
from .log import configure_logging


def _bind(
    family: socket.AddressFamily, host: str, port: int, v6only: bool | None = None
) -> socket.socket:
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if family == socket.AF_INET6 and v6only is not None and hasattr(socket, "IPV6_V6ONLY"):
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
    """Return the socket(s) to listen on for the given host."""
    if host == "localhost":
        # Both loopback addresses, one socket each (a single socket can't cover
        # both 127.0.0.1 and ::1).
        return [
            _bind(socket.AF_INET, "127.0.0.1", port),
            _bind(socket.AF_INET6, "::1", port, v6only=True),
        ]
    if _is_ipv6_wildcard(host):
        # All interfaces, dual-stack on one socket.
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

    # Hostname: resolve and bind each distinct address (IPv6 kept v6only so a
    # resolved v4 + v6 pair don't collide on the port).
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
    loaded = path.exists()
    try:
        config = load_config(path)
    except ValidationError as exc:
        logger.error("Invalid configuration in '%s':\n%s", path, exc)
        raise SystemExit(1)

    app = create_app(config=config, config_path=path, config_loaded=loaded)

    bind_host = host or config.api.host
    bind_port = port or config.api.port
    if not loaded:
        logger.warning(
            "No config at '%s'; serving on defaults (%s:%s).", path, bind_host, bind_port
        )
    else:
        logger.info("Loaded configuration from '%s'.", path)

    server = uvicorn.Server(
        uvicorn.Config(app, host=bind_host, port=bind_port, log_level=log_level)
    )
    server.run(sockets=_listen_sockets(bind_host, bind_port))
