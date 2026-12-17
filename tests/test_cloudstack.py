"""CloudStack: config, signed API client, cache and the virtual infrastructure API."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
from urllib.parse import parse_qs, urlsplit

import httpx2 as httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, CloudStackServer, redacted_dict
from nc_backup.virtual_infrastructure import cloudstack
from nc_backup.virtual_infrastructure.cloudstack import CloudStackError, CloudStackVm
from nc_backup.virtual_infrastructure.inventory import VirtualInfrastructureCache

URL = "https://cloud.example/client/api"
VM1 = "a1a1a1a1-1111-4111-8111-111111111111"
VM2 = "a2a2a2a2-2222-4222-8222-222222222222"
VM3 = "a3a3a3a3-3333-4333-8333-333333333333"
VM4 = "a4a4a4a4-4444-4444-8444-444444444444"
VM5 = "a5a5a5a5-5555-4555-8555-555555555555"


def _server(**kw) -> CloudStackServer:
    return CloudStackServer(
        **{"name": "cs", "url": URL, "api_key": "AK", "secret_key": "SK", **kw}
    )


# ---- config -----------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://cloud.example/client/api",
        "https://user:pw@cloud.example/client/api",
        "https://cloud.example/client/api?command=x",
        "ftp://cloud.example/",
    ],
)
def test_url_is_refused(url):
    with pytest.raises(ValidationError):
        _server(url=url)


def test_http_only_to_loopback():
    assert _server(url="http://127.0.0.1:8080/client/api").url.startswith("http:")
    assert _server(url="http://[::1]:8080/client/api")
    with pytest.raises(ValidationError):
        _server(url="http://localhost.example:8080/client/api")


def test_keys_are_redacted_and_names_unique():
    cfg = AppConfig(virtual_infrastructure=[_server()])
    assert redacted_dict(cfg)["virtual_infrastructure"][0] == {
        "type": "cloudstack",
        "name": "cs",
        "url": URL,
        "api_key": "***",
        "secret_key": "***",
        "ca_cert": None,
    }
    with pytest.raises(ValidationError, match="duplicate virtual infrastructure"):
        AppConfig(virtual_infrastructure=[_server(), _server()])
    with pytest.raises(ValidationError):
        _server(ca_cert="not a certificate")


# ---- client -----------------------------------------------------------------


def test_query_is_signed_over_its_canonical_form():
    query = cloudstack.signed_query(
        {"command": "listX", "name": "a b*~/", "apiKey": "K+"}, "secret"
    )
    canonical = "apiKey=K%2B&command=listX&name=a%20b*%7E%2F"
    assert query.startswith(canonical + "&signature=")
    digest = hmac.new(b"secret", canonical.lower().encode(), hashlib.sha1).digest()
    sig = parse_qs(query)["signature"][0]
    assert sig == base64.b64encode(digest).decode()


def _vm(vm_id, name, **kw):
    return {"id": vm_id, "name": name, **kw}


def _transport(pages, seen, hosts=(), zones=(), system=(), routers=None, pools=()):
    """Serves `listVirtualMachines` pages, `pages[(project, page)]`, and one
    page of hosts, of zones, of system VMs, of routers by project and of
    storage pools."""

    def handler(request: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        seen.append(q)
        first = q["page"] == "1"
        if q["command"] == "listHosts":
            body = {"listhostsresponse": {"host": list(hosts) if first else []}}
        elif q["command"] == "listZones":
            body = {"listzonesresponse": {"zone": list(zones) if first else []}}
        elif q["command"] == "listStoragePools":
            items = list(pools) if first else []
            body = {"liststoragepoolsresponse": {"storagepool": items}}
        elif q["command"] == "listSystemVms":
            items = list(system) if first else []
            body = {"listsystemvmsresponse": {"systemvm": items}}
        elif q["command"] == "listRouters":
            items = (routers or {}).get(q.get("projectid"), []) if first else []
            body = {"listroutersresponse": {"router": items}}
        else:
            items = pages.get((q.get("projectid"), q["page"]), [])
            body = {"listvirtualmachinesresponse": {"virtualmachine": items}}
        return httpx.Response(200, json=body)

    return httpx.MockTransport(handler)


def _use(monkeypatch, transport):
    monkeypatch.setattr(
        cloudstack,
        "_client",
        lambda server, timeout: httpx.AsyncClient(transport=transport),
    )


def test_read_pages_projects_and_matches_by_uuid(monkeypatch):
    monkeypatch.setattr(cloudstack, "_PAGE_SIZE", 2)
    seen: list[dict] = []
    pages = {
        (None, "1"): [
            _vm(VM2.upper(), "web", displayname="Web server", instancename="i-2-5-VM"),
            _vm("not-a-uuid", "junk"),
        ],
        (None, "2"): [_vm(VM1, "app", state="Stopped", zonename="z1")],
        ("-1", "1"): [_vm(VM3, "proj", project="p1"), _vm(VM1, "app")],
    }
    hosts = [
        {
            "name": "kvm1",
            "hypervisor": "KVM",
            "ipaddress": "10.0.0.1",
            "zonename": "z1",
        },
        {"name": "esx1", "hypervisor": "VMware", "zonename": "z1"},
    ]
    system = [{"id": VM4.upper(), "name": "v-1-VM"}]
    routers = {None: [{"id": VM5, "name": "r-7-VM"}], "-1": [{"id": "junk"}]}
    pools = [
        {
            "id": VM1,
            "name": "ceph",
            "type": "RBD",
            "path": "rbd",
            "scope": "CLUSTER",
            "clusterid": "c1",
            "state": "Up",
            "zonename": "z1",
            "hypervisor": "KVM",
            "ipaddress": "192.0.2.1",
            "disksizetotal": 100,
            "disksizeused": "junk",
        },
        {"id": VM2, "name": "vmfs", "hypervisor": "VMware"},
        {"id": "junk", "name": "bad"},
    ]
    transport = _transport(pages, seen, hosts, [{"name": "z1"}], system, routers, pools)
    _use(monkeypatch, transport)
    found = asyncio.run(cloudstack.read(_server(), timeout=5))
    assert found.system == [VM4, VM5]
    (pool,) = found.pools
    assert (pool.id, pool.name, pool.type, pool.path) == (VM1, "ceph", "RBD", "rbd")
    assert (pool.scope, pool.cluster, pool.zone) == ("CLUSTER", "c1", "z1")
    assert (pool.total_bytes, pool.used_bytes, pool.address) == (100, 0, "192.0.2.1")
    vms = found.vms
    assert [(v.id, v.name) for v in vms] == [(VM1, "app"), (VM3, "proj"), (VM2, "web")]
    web = vms[2]
    assert (web.display_name, web.instance_name) == ("Web server", "i-2-5-VM")
    assert [(h.name, h.ip, h.zone) for h in found.hosts] == [("kvm1", "10.0.0.1", "z1")]
    assert found.zones == ["z1"]
    assert {q["command"]: q.get("type") for q in seen}["listHosts"] == "Routing"
    seen = [q for q in seen if q["command"] == "listVirtualMachines"]
    assert [(q.get("projectid"), q["page"]) for q in seen] == [
        (None, "1"),
        (None, "2"),
        ("-1", "1"),
        ("-1", "2"),
    ]
    q = seen[0]
    assert q["command"] == "listVirtualMachines" and q["listall"] == "true"
    assert q["apikey"] == "AK" and q["signatureversion"] == "3" and q["expires"]
    # The signature is base64 and may hold "SK" by chance.
    assert not any("SK" in v for q in seen for k, v in q.items() if k != "signature")


def test_api_errors_are_raised_without_the_key(monkeypatch):
    def refused(request):
        return httpx.Response(
            401,
            json={"listvirtualmachinesresponse": {"errorcode": 401, "errortext": "no"}},
        )

    _use(monkeypatch, httpx.MockTransport(refused))
    with pytest.raises(CloudStackError, match="listVirtualMachines: no"):
        asyncio.run(cloudstack.read(_server(), timeout=5))

    def down(request):
        raise httpx.ConnectError(f"cannot reach {request.url}")

    _use(monkeypatch, httpx.MockTransport(down))
    with pytest.raises(CloudStackError) as exc:
        asyncio.run(cloudstack.read(_server(api_key="KEY123"), timeout=5))
    assert "KEY123" not in str(exc.value) and "signature" not in str(exc.value)

    _use(monkeypatch, httpx.MockTransport(lambda r: httpx.Response(200, text="<html>")))
    with pytest.raises(CloudStackError, match="not a JSON reply"):
        asyncio.run(cloudstack.read(_server(), timeout=5))


def test_the_last_read_is_served_while_another_is_under_way(monkeypatch):
    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()
        reads = 0

        async def read(server, *, timeout):
            nonlocal reads
            reads += 1
            if reads == 2:
                started.set()
                await release.wait()
            return cloudstack.Inventory(vms=[], hosts=[], zones=[f"z{reads}"])

        monkeypatch.setattr(cloudstack, "read", read)
        cache = VirtualInfrastructureCache(AppConfig)
        assert (await cache.get(_server())).zones == ["z1"]
        slow = asyncio.create_task(cache.get(_server(), refresh=True))
        await started.wait()
        assert (await asyncio.wait_for(cache.get(_server()), 1)).zones == ["z1"]
        release.set()
        assert (await slow).zones == ["z2"]

    asyncio.run(scenario())


# ---- API --------------------------------------------------------------------


@pytest.fixture
def fake_cloud(monkeypatch):
    """`read` answering from a dict, counting reads."""
    state = {"vms": [], "hosts": [], "zones": [], "reads": 0, "error": None}

    async def read(server, *, timeout):
        state["reads"] += 1
        if state["error"]:
            raise CloudStackError(state["error"])
        return cloudstack.Inventory(
            vms=state["vms"], hosts=state["hosts"], zones=state["zones"]
        )

    monkeypatch.setattr(cloudstack, "read", read)
    return state


@pytest.fixture
def client(tmp_path, monkeypatch):
    import nc_backup.hypervisor.discovery as discovery

    def fake_list_domains(hypervisors, virsh_command="virsh", **_):
        return (
            [
                discovery.DomainInfo("hv1", VM1, "i-2-3-VM", "running"),
                discovery.DomainInfo("hv1", VM2, "plain", "running"),
            ],
            [],
        )

    monkeypatch.setattr(discovery, "list_domains", fake_list_domains)
    app = create_api_app(config=AppConfig(), config_path=tmp_path / "config.yaml")
    c = TestClient(app)
    c.post(
        "/api/v1/clusters",
        json={"name": "c1", "hypervisors": [{"name": "hv1", "fqdn": "x"}]},
    )
    return c


BODY = {"name": "cs", "url": URL, "api_key": "AK", "secret_key": "SK"}


def test_server_crud_keeps_keys_secret(client, tmp_path):
    assert client.post("/api/v1/virtual-infrastructure", json=BODY).status_code == 201
    assert client.post("/api/v1/virtual-infrastructure", json=BODY).status_code == 409
    listed = client.get("/api/v1/virtual-infrastructure").json()[
        "virtual_infrastructure"
    ]
    assert listed[0]["api_key"] == "***" and listed[0]["secret_key"] == "***"
    assert "SK" in (tmp_path / "config.yaml").read_text()

    # Echoing the redacted value back is refused; omitting a key keeps it.
    r = client.patch("/api/v1/virtual-infrastructure/cs", json={"api_key": "***"})
    assert r.status_code == 422
    r = client.patch("/api/v1/virtual-infrastructure/cs", json={"ca_cert": None})
    assert r.status_code == 200
    # Stored keys never follow the server to a new address.
    moved = {"url": "https://other.example/client/api"}
    r = client.patch("/api/v1/virtual-infrastructure/cs", json=moved)
    assert r.status_code == 422
    r = client.patch(
        "/api/v1/virtual-infrastructure/cs",
        json={**moved, "api_key": "A2", "secret_key": "S2"},
    )
    assert r.status_code == 200 and r.json()["url"] == moved["url"]
    r = client.patch("/api/v1/virtual-infrastructure/cs", json={"name": "renamed"})
    assert r.status_code == 400

    assert client.delete("/api/v1/virtual-infrastructure/cs").status_code == 204
    assert client.get("/api/v1/virtual-infrastructure/cs").status_code == 404


def test_vms_are_matched_to_domains_and_configured_vms(client, fake_cloud):
    fake_cloud["vms"] = [
        CloudStackVm(id=VM1, name="app", display_name="App", instance_name="i-2-3-VM"),
        CloudStackVm(id=VM3, name="stopped", state="Stopped"),
    ]
    client.post("/api/v1/virtual-infrastructure", json=BODY)
    client.post("/api/v1/clusters/c1/vms", json={"uuid": VM3, "name": "stopped"})

    data = client.get("/api/v1/virtual-infrastructure/cs/vms").json()
    by_id = {v["id"]: v for v in data["vms"]}
    keys = ("name", "display_name", "cluster", "hypervisor", "configured")
    assert [by_id[VM1][k] for k in keys] == ["app", "App", "c1", "hv1", False]
    assert (by_id[VM3]["cluster"], by_id[VM3]["hypervisor"]) == ("c1", None)
    assert by_id[VM3]["configured"] is True
    assert data["errors"] == [] and data["as_of"]

    # A KVM cluster's discover list leaves CloudStack's domains out, unless
    # picked by hand in it: then it names the domain as CloudStack does.
    def refs():
        domains = client.get("/api/v1/clusters/c1/discover").json()["domains"]
        return {d["uuid"]: d["cloudstack"] for d in domains}

    assert VM1 not in refs() and refs()[VM2] is None
    client.post("/api/v1/clusters/c1/vms", json={"uuid": VM1, "name": "app"})
    assert refs()[VM1] == {"server": "cs", "name": "app", "display_name": "App"}
    assert fake_cloud["reads"] == 1  # served from the last read

    client.get("/api/v1/clusters/c1/discover?refresh=true")
    assert fake_cloud["reads"] == 2


def test_a_failed_read_keeps_the_last_vms(client, fake_cloud):
    fake_cloud["vms"] = [CloudStackVm(id=VM1, name="app")]
    client.post("/api/v1/virtual-infrastructure", json=BODY)
    assert len(client.get("/api/v1/virtual-infrastructure/cs/vms").json()["vms"]) == 1
    fake_cloud["error"] = "listVirtualMachines: down"
    data = client.get("/api/v1/virtual-infrastructure/cs/vms?refresh=true").json()
    assert data["errors"][0] == "listVirtualMachines: down"
    assert [v["id"] for v in data["vms"]] == [VM1]
    discover = client.get("/api/v1/clusters/c1/discover").json()
    assert discover["errors"] == ["cs: listVirtualMachines: down"]


def test_changed_settings_are_read_afresh(client, fake_cloud):
    client.post("/api/v1/virtual-infrastructure", json=BODY)
    client.get("/api/v1/virtual-infrastructure/cs/vms")
    client.patch(
        "/api/v1/virtual-infrastructure/cs",
        json={"url": "https://b.example/client/api", "api_key": "a", "secret_key": "b"},
    )
    client.get("/api/v1/virtual-infrastructure/cs/vms")
    assert fake_cloud["reads"] == 2


def test_no_server_means_no_reads(client, fake_cloud):
    assert client.get("/api/v1/clusters/c1/discover").json()["errors"] == []
    assert fake_cloud["reads"] == 0


def test_a_change_is_posted_signed_and_its_job_waited_out(monkeypatch):
    monkeypatch.setattr(cloudstack, "_JOB_POLL", 0)
    seen: list[tuple[str, dict]] = []
    polls = iter([0, 0, 1, 2])

    def handler(request: httpx.Request) -> httpx.Response:
        query = request.content.decode() or urlsplit(str(request.url)).query
        q = {k: v[0] for k, v in parse_qs(query).items()}
        seen.append((request.method, q))
        if q["command"] == "queryAsyncJobResult":
            status = next(polls)
            result = {"volume": {"id": "v1"}} if status == 1 else {"errortext": "full"}
            body = {"jobstatus": status, "jobresult": result if status else None}
            return httpx.Response(200, json={"queryasyncjobresultresponse": body})
        if q["command"] == "deleteVolume":
            return httpx.Response(200, json={"deletevolumeresponse": {"success": True}})
        return httpx.Response(200, json={"importvolumeresponse": {"jobid": "j1"}})

    _use(monkeypatch, httpx.MockTransport(handler))

    async def scenario():
        async with cloudstack.Api(_server(), timeout=5) as api:
            done = await api.job("importVolume", storageid="p", path="a b")
            plain = await api.job("deleteVolume", id="v1")  # no job: its reply
            with pytest.raises(CloudStackError, match="importVolume: full"):
                await api.job("importVolume", storageid="p", path="c")
            return done, plain

    assert asyncio.run(scenario()) == ({"volume": {"id": "v1"}}, {"success": True})
    method, q = seen[0]
    # The key and signature are in the body, not in the URL a server logs.
    assert method == "POST" and (q["path"], q["apikey"]) == ("a b", "AK")
    assert q["signature"] and q["signatureversion"] == "3"
    assert [m for m, q in seen if q["command"] == "queryAsyncJobResult"] == ["GET"] * 4


def test_one_vm_is_looked_up_in_projects_too(monkeypatch):
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        q = {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}
        seen.append(q)
        if q["id"] == VM3:
            body = {"errorcode": 530, "errortext": "down"}
        elif q["id"] == VM2 or "projectid" not in q:
            # As CloudStack answers for an id the key sees nothing by.
            body = {"errorcode": 431, "errortext": "entity does not exist"}
        else:
            body = {"virtualmachine": [_vm(VM1.upper(), "web")]}
        return httpx.Response(200, json={"listvirtualmachinesresponse": body})

    _use(monkeypatch, httpx.MockTransport(handler))

    async def vm(uuid):
        async with cloudstack.Api(_server(), timeout=5) as api:
            return await api.vm(uuid)

    assert asyncio.run(vm(VM1))["name"] == "web"
    assert [q.get("projectid") for q in seen] == [None, "-1"]
    assert asyncio.run(vm(VM2)) is None
    with pytest.raises(CloudStackError, match="down"):
        asyncio.run(vm(VM3))
