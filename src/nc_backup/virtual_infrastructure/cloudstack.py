"""CloudStack API client.

Requests are signed (HMAC-SHA1 over the sorted, lower-cased query, version 3
with a short expiry), so the secret key never crosses the wire. A CloudStack
VM's `id` is the UUID libvirt gives its domain, so it matches `Vm.uuid`.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import ssl
import uuid as uuidlib
from urllib.parse import quote

import httpx2 as httpx
from pydantic import BaseModel

from ..config import CloudStackServer

_PAGE_SIZE = 500
_MAX_PAGES = 200
_MAX_BODY = 64 * 1024 * 1024
_EXPIRES = datetime.timedelta(minutes=5)
_JOB_POLL = 2.0  # seconds between two looks at an async job
_JOB_TIMEOUT = 900.0
_NO_ENTITY = 431  # a parameter names nothing the key can see


class CloudStackError(Exception):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code  # CloudStack's errorcode, when it gave one


class CloudStackVm(BaseModel):
    id: str  # the libvirt domain UUID
    name: str  # as the CloudStack UI lists it
    display_name: str | None = None
    instance_name: str | None = None  # the libvirt domain name, e.g. i-2-3-VM
    state: str | None = None
    zone: str | None = None
    host: str | None = None
    account: str | None = None
    domain: str | None = None
    project: str | None = None


def _enc(value: str) -> str:
    # Java's URLEncoder, as CloudStack re-encodes the query to check it.
    return quote(value, safe="*").replace("~", "%7E")


def signed_query(params: dict[str, str], secret_key: str) -> str:
    query = "&".join(f"{k}={_enc(params[k])}" for k in sorted(params))
    digest = hmac.new(secret_key.encode(), query.lower().encode(), hashlib.sha1)
    signature = base64.b64encode(digest.digest()).decode()
    return f"{query}&signature={quote(signature, safe='')}"


def _expires(now: datetime.datetime) -> str:
    return (now + _EXPIRES).astimezone(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S+0000")


def _verify(server: CloudStackServer) -> ssl.SSLContext | bool:
    if not server.ca_cert:
        return True
    try:
        return ssl.create_default_context(cadata=server.ca_cert)
    except (ssl.SSLError, ValueError) as exc:
        raise CloudStackError(f"ca_cert: {exc}") from None


def _client(server: CloudStackServer, timeout: float) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=timeout, verify=_verify(server))


async def _call(
    client: httpx.AsyncClient,
    server: CloudStackServer,
    command: str,
    *,
    post: bool = False,
    **params: str,
) -> dict:
    query = signed_query(
        {
            **params,
            "command": command,
            "response": "json",
            "apikey": server.api_key,
            "signatureversion": "3",
            "expires": _expires(datetime.datetime.now(datetime.UTC)),
        },
        server.secret_key,
    )
    if post:
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        request = client.stream("POST", str(server.url), content=query, headers=form)
    else:
        request = client.stream("GET", f"{server.url}?{query}")
    try:
        async with request as resp:
            body = bytearray()
            async for chunk in resp.aiter_bytes():
                body += chunk
                if len(body) > _MAX_BODY:
                    raise CloudStackError(f"{command}: response too large")
    except httpx.HTTPError as exc:
        # The query carries the key and signature: keep it out of the message.
        msg = str(exc).replace(query, "…").replace(server.api_key, "***")
        raise CloudStackError(f"{command}: {type(exc).__name__}: {msg}") from None
    try:
        data = json.loads(body)
        inner = next(iter(data.values()))
    except ValueError, StopIteration, AttributeError:
        inner = None
    if not isinstance(inner, dict):
        raise CloudStackError(f"{command}: HTTP {resp.status_code}, not a JSON reply")
    if resp.status_code != 200 or "errortext" in inner:
        text = inner.get("errortext") or f"HTTP {resp.status_code}"
        code = inner.get("errorcode")
        raise CloudStackError(f"{command}: {text}", code if type(code) is int else None)
    return inner


def _id(item: dict) -> str | None:
    """An entry's id as libvirt writes a domain's UUID."""
    try:
        return str(uuidlib.UUID(item["id"]))
    except KeyError, TypeError, ValueError, AttributeError:
        return None


def _vm(item: dict) -> CloudStackVm | None:
    """One `listVirtualMachines` entry, or None when it can't be matched."""
    vm_id = _id(item)
    if vm_id is None or not isinstance(item.get("name"), str):
        return None

    def text(key: str) -> str | None:
        value = item.get(key)
        return value if isinstance(value, str) and value else None

    return CloudStackVm(
        id=vm_id,
        name=item["name"],
        display_name=text("displayname"),
        instance_name=text("instancename"),
        state=text("state"),
        zone=text("zonename"),
        host=text("hostname"),
        account=text("account"),
        domain=text("domain"),
        project=text("project"),
    )


class CloudStackHost(BaseModel):
    name: str
    ip: str | None = None
    zone: str | None = None
    cluster: str | None = None  # its CloudStack cluster's id
    state: str | None = None  # Up, Down, Disconnected, ...
    resource_state: str | None = None  # Enabled, Maintenance, ...


def _host(item: dict) -> CloudStackHost | None:
    """One `listHosts` entry, or None when it is not a KVM host."""
    if not isinstance(item.get("name"), str) or item.get("hypervisor") != "KVM":
        return None

    def text(key: str) -> str | None:
        value = item.get(key)
        return value if isinstance(value, str) and value else None

    return CloudStackHost(
        name=item["name"],
        ip=text("ipaddress"),
        zone=text("zonename"),
        cluster=text("clusterid"),
        state=text("state"),
        resource_state=text("resourcestate"),
    )


class CloudStackPool(BaseModel):
    """A primary storage pool. Its hosts hold it as the libvirt pool `id`."""

    id: str
    name: str
    type: str | None = None  # RBD, NetworkFilesystem, Filesystem, ...
    path: str | None = None  # the Ceph pool, export or directory
    scope: str | None = None  # ZONE, CLUSTER or HOST
    state: str | None = None  # Up, Maintenance, ...
    zone: str | None = None
    cluster: str | None = None  # a CLUSTER pool's cluster id
    address: str | None = None  # a HOST pool's host
    total_bytes: int = 0
    used_bytes: int = 0


def _pool(item: dict) -> CloudStackPool | None:
    """One `listStoragePools` entry, or None when it is not a KVM host's."""
    pool_id = _id(item)
    if pool_id is None or not isinstance(item.get("name"), str):
        return None
    if item.get("hypervisor") not in (None, "KVM"):
        return None

    def text(key: str) -> str | None:
        value = item.get(key)
        return value if isinstance(value, str) and value else None

    def size(key: str) -> int:
        value = item.get(key)
        return value if type(value) is int and value > 0 else 0

    return CloudStackPool(
        id=pool_id,
        name=item["name"],
        type=text("type"),
        path=text("path"),
        scope=text("scope"),
        state=text("state"),
        zone=text("zonename"),
        cluster=text("clusterid"),
        address=text("ipaddress"),
        total_bytes=size("disksizetotal"),
        used_bytes=size("disksizeused"),
    )


async def _list(
    client: httpx.AsyncClient,
    server: CloudStackServer,
    command: str,
    key: str,
    **params: str,
) -> list[dict]:
    """Every page of a list command; `key` is where its reply holds the items."""
    items: list[dict] = []
    for page in range(1, _MAX_PAGES + 1):
        inner = await _call(
            client,
            server,
            command,
            listall="true",
            page=str(page),
            pagesize=str(_PAGE_SIZE),
            **params,
        )
        batch = inner.get(key) or []
        if not isinstance(batch, list):
            raise CloudStackError(f"{command}: malformed reply")
        items += [i for i in batch if isinstance(i, dict)]
        if len(batch) < _PAGE_SIZE:
            return items
    raise CloudStackError(f"{command}: too many pages")


class Inventory(BaseModel):
    vms: list[CloudStackVm] = []
    hosts: list[CloudStackHost] = []
    zones: list[str] = []
    system: list[str] = []  # ids of its system VMs and virtual routers
    pools: list[CloudStackPool] = []


async def read(server: CloudStackServer, *, timeout: float) -> Inventory:
    """Its zones, KVM hosts, storage pools and every VM the key can see: user
    VMs, project VMs included, and the ids of system VMs and virtual routers."""
    async with _client(server, timeout) as client:
        items = await _list(client, server, "listVirtualMachines", "virtualmachine")
        # Project VMs are listed only when asked for (-1: every project).
        items += await _list(
            client, server, "listVirtualMachines", "virtualmachine", projectid="-1"
        )
        system = await _list(client, server, "listSystemVms", "systemvm")
        system += await _list(client, server, "listRouters", "router")
        system += await _list(client, server, "listRouters", "router", projectid="-1")
        hosts = await _list(client, server, "listHosts", "host", type="Routing")
        pools = await _list(client, server, "listStoragePools", "storagepool")
        zones = await _list(client, server, "listZones", "zone")
    vms = {vm.id: vm for vm in map(_vm, items) if vm is not None}
    return Inventory(
        vms=sorted(vms.values(), key=lambda v: (v.name.lower(), v.id)),
        hosts=sorted(filter(None, map(_host, hosts)), key=lambda h: h.name),
        zones=sorted({z["name"] for z in zones if isinstance(z.get("name"), str)}),
        system=sorted(set(filter(None, map(_id, system)))),
        pools=sorted(filter(None, map(_pool, pools)), key=lambda p: (p.name, p.id)),
    )


class Api:
    """A server's API over one connection, for a run of calls."""

    def __init__(self, server: CloudStackServer, *, timeout: float) -> None:
        self._server = server
        self._client = _client(server, timeout)

    async def __aenter__(self) -> Api:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._client.aclose()

    async def list(self, command: str, key: str, **params: str) -> list[dict]:
        return await _list(self._client, self._server, command, key, **params)

    async def job(self, command: str, **params: str) -> dict:
        """A call that changes state, sent as a POST. Where it starts a job,
        waits for it and returns its result."""
        inner = await _call(self._client, self._server, command, post=True, **params)
        job_id = inner.get("jobid")
        if not isinstance(job_id, str):
            return inner
        deadline = asyncio.get_running_loop().time() + _JOB_TIMEOUT
        while True:
            reply = await _call(
                self._client, self._server, "queryAsyncJobResult", jobid=job_id
            )
            status, result = reply.get("jobstatus"), reply.get("jobresult")
            if not isinstance(result, dict):
                result = {}
            if status == 1:
                return result
            if status != 0:
                text = result.get("errortext") or "failed"
                raise CloudStackError(f"{command}: {text}")
            if asyncio.get_running_loop().time() > deadline:
                raise CloudStackError(
                    f"{command}: job {job_id} did not end in {_JOB_TIMEOUT:.0f} s"
                )
            await asyncio.sleep(_JOB_POLL)

    async def vm(self, uuid: str) -> dict | None:
        """The `listVirtualMachines` entry of one VM, in a project or not;
        None when CloudStack has no such VM."""
        for scope in ({}, {"projectid": "-1"}):
            try:
                items = await self.list(
                    "listVirtualMachines", "virtualmachine", id=uuid, **scope
                )
            except CloudStackError as exc:
                if exc.code != _NO_ENTITY:
                    raise
                continue
            for item in items:
                if _id(item) == uuid:
                    return item
        return None
