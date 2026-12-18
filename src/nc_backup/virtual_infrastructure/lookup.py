"""What a restore into a CloudStack zone can choose from: owners, networks,
compute offerings and templates. Read on request, never kept."""

from __future__ import annotations

from pydantic import BaseModel

from .cloudstack import Api


class Domain(BaseModel):
    id: str
    path: str  # e.g. ROOT/customers/acme


class Account(BaseModel):
    name: str


class Project(BaseModel):
    id: str
    name: str


class Owners(BaseModel):
    """Who can own a VM or volume in one domain."""

    accounts: list[Account]
    projects: list[Project]


class Network(BaseModel):
    id: str
    name: str
    cidr: str | None
    type: str | None  # Isolated | Shared | L2


class Offering(BaseModel):
    id: str
    name: str
    cpu: int | None
    memory: int | None  # MiB
    custom: bool  # CPU and memory are given with the VM


class Template(BaseModel):
    id: str
    name: str
    os: str | None  # the OS type a VM deployed from it gets


def _text(item: dict, key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) and value else None


def _int(item: dict, key: str) -> int | None:
    value = item.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None


async def domains(api: Api) -> list[Domain]:
    found = [
        Domain(id=i, path=_text(d, "path") or _text(d, "name") or i)
        for d in await api.list("listDomains", "domain")
        if (i := _text(d, "id"))
    ]
    return sorted(found, key=lambda d: d.path.casefold())


async def owners(api: Api, domain: str) -> Owners:
    """The accounts and projects of `domain` itself, not of those under it."""
    accounts = await api.list("listAccounts", "account", domainid=domain)
    projects = await api.list("listProjects", "project", domainid=domain)
    return Owners(
        accounts=sorted(
            (Account(name=n) for a in accounts if (n := _text(a, "name"))),
            key=lambda a: a.name.casefold(),
        ),
        projects=sorted(
            (
                Project(id=i, name=_text(p, "name") or i)
                for p in projects
                if (i := _text(p, "id"))
            ),
            key=lambda p: p.name.casefold(),
        ),
    )


async def networks(api: Api, zone: str, owner: dict[str, str]) -> list[Network]:
    """The networks of zone `zone` (its name) that `owner` can put a NIC on."""
    found = [
        Network(
            id=i,
            name=_text(n, "name") or i,
            cidr=_text(n, "cidr"),
            type=_text(n, "type"),
        )
        for n in await api.list("listNetworks", "network", **owner)
        if (i := _text(n, "id")) and n.get("zonename") == zone
    ]
    return sorted(found, key=lambda n: n.name.casefold())


async def offerings(api: Api) -> list[Offering]:
    found = [
        Offering(
            id=i,
            name=_text(o, "name") or i,
            cpu=_int(o, "cpunumber"),
            memory=_int(o, "memory"),
            custom=o.get("iscustomized") is True,
        )
        for o in await api.list("listServiceOfferings", "serviceoffering")
        if (i := _text(o, "id"))
    ]
    return sorted(found, key=lambda o: o.name.casefold())


async def templates(api: Api, zone: str, owner: dict[str, str]) -> list[Template]:
    """The KVM templates `owner` can deploy a VM from in zone `zone` (its
    name): its own and the public ones."""
    listed = await api.list(
        "listTemplates", "template", templatefilter="executable", **owner
    )
    found = {
        i: Template(id=i, name=_text(t, "name") or i, os=_text(t, "ostypename"))
        for t in listed
        if (i := _text(t, "id"))
        and t.get("zonename") == zone
        and t.get("hypervisor") == "KVM"
        and t.get("isready") is True
    }
    return sorted(found.values(), key=lambda t: t.name.casefold())
