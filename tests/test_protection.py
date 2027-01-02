"""Protection rules: config, resolution, and what the API and scheduler run on."""

from __future__ import annotations

import asyncio
import functools

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import nc_backup.hypervisor.discovery as discovery
from nc_backup import protection
from nc_backup.api import create_api_app
from nc_backup.config import AppConfig, Cluster, Vm
from nc_backup.jobs.manager import JobManager
from nc_backup.jobs.scheduler import BackupScheduler
from nc_backup.protection import Candidate
from nc_backup.repository import catalog
from nc_backup.virtual_infrastructure import cloudstack
from nc_backup.virtual_infrastructure.cloudstack import (
    CloudStackHost,
    CloudStackPool,
    CloudStackVm,
)

VM1 = "a1a1a1a1-1111-4111-8111-111111111111"
VM2 = "a2a2a2a2-2222-4222-8222-222222222222"
VM3 = "a3a3a3a3-3333-4333-8333-333333333333"
VM4 = "a4a4a4a4-4444-4444-8444-444444444444"
VM5 = "a5a5a5a5-5555-4555-8555-555555555555"
SERVER = {
    "name": "cs",
    "url": "https://cloud.example/client/api",
    "api_key": "AK",
    "secret_key": "SK",
}


# ---- config -----------------------------------------------------------------


def test_settings_left_out_stay_inherited_through_a_save():
    vm = Vm(uuid=VM1, schedule="0 2 * * *")
    assert vm.type == "auto" and vm.verify and vm.rotation == "0 0 1 * *"
    assert vm.model_dump(mode="json") == {
        "uuid": VM1,
        "name": None,
        "disks": [],
        "schedule": "0 2 * * *",
    }
    again = Vm.model_validate(vm.model_dump(mode="json"))
    assert again.model_fields_set == {"uuid", "name", "disks", "schedule"}
    # Written out, a null is a setting: no schedule, whatever the rule says.
    assert Vm(uuid=VM1, schedule=None).model_dump(mode="json")["schedule"] is None


@pytest.mark.parametrize(
    "cluster",
    [
        {"protection": {"rules": [{"name": "r", "match": {}}]}},
        {"protection": {"rules": [{"name": "r", "match": {"name": "a", "vms": []}}]}},
        {
            "protection": {
                "rules": [
                    {"name": "r", "match": {"name": "a"}},
                    {"name": "r", "match": {"name": "b"}},
                ]
            }
        },
        {
            "protection": {
                "rules": [
                    {"name": "a", "match": {"vms": [VM1]}},
                    {"name": "b", "match": {"vms": [VM1]}},
                ]
            }
        },
        {
            "protection": {
                "rules": [
                    {
                        "name": "r",
                        "match": {"name": "a"},
                        "exclude": True,
                        "settings": {"verify": False},
                    }
                ]
            }
        },
        {"protection": {"settings": {"compress_level": 4}}},
        {
            "cloudstack": {"server": "cs", "zone": "z"},
            "hypervisors": [{"name": "h", "fqdn": "h"}],
        },
        {"cloudstack": {"server": "cs", "zone": "z", "uri": "qemu+ext://x/"}},
        {"cloudstack": {"server": "cs", "zone": "z", "hosts": {"-oProxy": {}}}},
    ],
)
def test_cluster_is_refused(cluster):
    with pytest.raises(ValidationError):
        Cluster.model_validate({"name": "c", **cluster})


def test_zone_and_repository_references_are_checked():
    zone = {"name": "a", "cloudstack": {"server": "cs", "zone": "z"}}
    with pytest.raises(ValidationError, match="unknown virtual infrastructure"):
        AppConfig(clusters=[zone])
    with pytest.raises(ValidationError, match="more than one cluster"):
        AppConfig(
            virtual_infrastructure=[SERVER], clusters=[zone, {**zone, "name": "b"}]
        )
    rule = {"name": "r", "match": {"name": "*"}, "settings": {"repository": "gone"}}
    with pytest.raises(ValidationError, match="rule 'r': unknown repository 'gone'"):
        AppConfig(clusters=[{"name": "c", "protection": {"rules": [rule]}}])


def test_zone_hosts_become_hypervisors():
    zone = Cluster.model_validate(
        {
            "name": "z",
            "cloudstack": {
                "server": "cs",
                "zone": "z",
                "uri": "qemu+tls://root@{fqdn}/system",
                "address": "ip",
                "nbd_tls": True,
                "max_concurrent_backups": 3,
                "hosts": {"kvm2": {"fqdn": "kvm2.backup", "nbd_ip": "10.9.0.2"}},
            },
        }
    ).cloudstack
    hv = zone.hypervisor("kvm1", "10.0.0.1")
    assert (hv.fqdn, hv.nbd_ip, hv.nbd_tls) == ("10.0.0.1", None, True)
    assert hv.max_concurrent_backups == 3
    hv = zone.hypervisor("kvm2", "10.0.0.2")
    assert (hv.fqdn, hv.nbd_ip) == ("kvm2.backup", "10.9.0.2")
    with pytest.raises(ValueError):
        zone.hypervisor("kvm3", None)  # CloudStack reports no address
    with pytest.raises(ValueError):
        zone.hypervisor("kvm3", "-oProxyCommand=x")


# ---- resolution -------------------------------------------------------------


def _cluster(**protection_) -> Cluster:
    return Cluster.model_validate(
        {
            "name": "c",
            "protection": protection_,
            "vms": [{"uuid": VM1, "name": "listed", "retention": None}],
        }
    )


def _by_uuid(cluster, seen):
    return {r.candidate.uuid: r for r in protection.resolve(cluster, seen)}


SEEN = [
    Candidate(VM1, "db-1", account="acme"),
    Candidate(VM2, "db-2", account="acme"),
    Candidate(VM3, "ci-1", project="ci"),
    Candidate(VM4, "tmpl-x", account="acme"),
]


def test_only_picked_vms_are_protected_by_default():
    got = _by_uuid(_cluster(), SEEN)
    assert {u: r.status for u, r in got.items()} == {
        VM1: "protected",
        VM2: "unprotected",
        VM3: "unprotected",
        VM4: "unprotected",
    }
    assert got[VM1].listed and got[VM1].vm.name == "listed"


def test_the_most_specific_statement_wins():
    cluster = _cluster(
        mode="all",
        exclude=[VM2],
        rules=[
            {"name": "templates", "match": {"name": "tmpl-*"}, "exclude": True},
            {"name": "acme", "match": {"account": "acme"}},
            {"name": "ci", "match": {"project": "ci"}, "exclude": True},
            {"name": "picked", "match": {"vms": [VM4]}},
        ],
    )
    got = _by_uuid(cluster, [*SEEN, Candidate("b" * 8 + VM1[8:], "other")])
    assert {r.candidate.name: (r.status, r.rule) for r in got.values()} == {
        "db-1": ("protected", "acme"),  # picked by hand, settings from its rule
        "db-2": ("excluded", None),
        "ci-1": ("excluded", "ci"),
        "tmpl-x": ("protected", "picked"),  # by hand beats account and name
        "other": ("protected", None),  # mode all
    }


def test_a_vm_picked_by_hand_is_not_excluded_by_a_rule():
    cluster = _cluster(
        rules=[
            {"name": "no", "match": {"account": "acme"}, "exclude": True},
            {"name": "db", "match": {"name": "db-*"}},
        ]
    )
    got = _by_uuid(cluster, SEEN)
    assert (got[VM1].status, got[VM1].rule) == ("protected", "db")
    assert got[VM2].status == "excluded"


def test_settings_come_from_default_then_rule_then_vm():
    cluster = Cluster.model_validate(
        {
            "name": "c",
            "protection": {
                "mode": "all",
                "settings": {
                    "schedule": "0 2 * * *",
                    "compress": True,
                    "compress_level": 9,
                    "compress_chunk_size": 4194304,
                    "retention": {"count": 3, "unit": "rotations"},
                },
                "rules": [
                    {
                        "name": "db",
                        "match": {"name": "db-*"},
                        "settings": {"schedule": "0 * * * *", "compress": False},
                    }
                ],
            },
            "vms": [{"uuid": VM1, "schedule": None, "type": "copy", "disks": ["vda"]}],
        }
    )
    got = _by_uuid(cluster, SEEN)
    vm = got[VM2].vm  # by rule
    assert (vm.schedule, vm.compress, vm.compress_level) == ("0 * * * *", False, None)
    assert vm.compress_chunk_size is None  # goes with compress, as the level
    assert vm.retention.count == 3 and vm.rotation == "0 0 1 * *" and vm.name == "db-2"
    assert got[VM2].sources == {
        "schedule": "rule",
        "compress": "rule",
        "retention": "default",
    }
    vm = got[VM1].vm  # the VM's own settings on top
    assert (vm.schedule, vm.type, vm.rotation, vm.disks) == (
        None,
        "copy",
        None,
        ["vda"],
    )
    assert got[VM1].sources["schedule"] == "vm" and got[VM1].sources["type"] == "vm"
    vm = got[VM3].vm  # the default alone
    assert (vm.schedule, vm.compress_level) == ("0 2 * * *", 9)
    assert vm.compress_chunk_size == 4194304
    # Every setting is there when the result is dumped.
    assert set(Vm.model_fields) == set(vm.model_dump(mode="json"))


def test_a_vm_a_rule_picks_by_uuid_needs_no_discovery():
    cluster = _cluster(rules=[{"name": "r", "match": {"vms": [VM2]}}])
    assert _by_uuid(cluster, [])[VM2].status == "protected"


# ---- API and scheduler ------------------------------------------------------


@pytest.fixture
def cloud(monkeypatch):
    state = {
        "vms": [
            CloudStackVm(id=VM1, name="db-1", zone="z1", host="kvm1", account="acme"),
            CloudStackVm(
                id=VM2, name="web", zone="z1", state="Stopped", project="shop"
            ),
            CloudStackVm(id=VM3, name="elsewhere", zone="z2", account="acme"),
        ],
        "hosts": [
            CloudStackHost(name="kvm1", ip="10.0.0.1", zone="z1", state="Up"),
            CloudStackHost(name="-bad", ip="10.0.0.2", zone="z1"),
            CloudStackHost(name="kvm9", ip="10.0.0.9", zone="z2"),
        ],
        "zones": ["z1", "z2"],
        "system": [],
        "pools": [],
        "error": None,
    }

    async def read(server, *, timeout):
        if state["error"]:
            raise cloudstack.CloudStackError(state["error"])
        keys = ("vms", "hosts", "zones", "system", "pools")
        return cloudstack.Inventory(**{k: state[k] for k in keys})

    monkeypatch.setattr(cloudstack, "read", read)
    return state


@pytest.fixture
def client(tmp_path):
    cfg = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": str(tmp_path / "b")}]}
    )
    with TestClient(create_api_app(cfg, config_path=tmp_path / "config.yaml")) as c:
        yield c


ZONE = {
    "name": "zone-1",
    "cloudstack": {
        "server": "cs",
        "zone": "z1",
        "uri": "qemu+tls://root@{fqdn}/system",
    },
    "protection": {"mode": "all", "settings": {"schedule": "0 2 * * *"}},
}


def _setup_zone(client):
    assert client.post("/api/v1/virtual-infrastructure", json=SERVER).status_code == 201
    assert client.post("/api/v1/clusters", json=ZONE).status_code == 201
    return client.get("/api/v1/clusters/zone-1/inventory").json()


def test_a_zone_cluster_takes_hosts_and_vms_from_cloudstack(client, cloud):
    zones = (
        client.post("/api/v1/virtual-infrastructure", json=SERVER)
        and client.get("/api/v1/virtual-infrastructure/cs/zones").json()["zones"]
    )
    assert zones == [
        {"name": "z1", "hosts": 2, "vms": 2, "cluster": None},
        {"name": "z2", "hosts": 1, "vms": 1, "cluster": None},
    ]
    assert client.post("/api/v1/clusters", json=ZONE).status_code == 201
    view = client.get("/api/v1/clusters/zone-1/inventory").json()
    assert {v["name"]: v["status"] for v in view["vms"]} == {
        "db-1": "protected",
        "web": "protected",
    }
    web = next(v for v in view["vms"] if v["name"] == "web")
    assert (web["project"], web["state"]) == ("shop", "Stopped")
    assert web["settings"]["schedule"] == "0 2 * * *"
    assert web["sources"] == {"schedule": "default"}
    hosts = {h["name"]: h for h in view["hosts"]}
    assert hosts["kvm1"]["hypervisor"]["uri"] == "qemu+tls://root@{fqdn}/system"
    assert hosts["-bad"]["hypervisor"] is None and "invalid" in hosts["-bad"]["error"]
    assert view["errors"] == [] and view["as_of"]
    one = client.get(f"/api/v1/clusters/zone-1/inventory?uuid={web['uuid']}").json()
    assert one["vms"] == [web] and one["hosts"] == view["hosts"]

    # As configured, the cluster holds neither; as backed up, it holds both.
    stored = client.get("/api/v1/clusters/zone-1").json()
    assert stored["hypervisors"] == [] and stored["vms"] == []
    backed = client.get("/api/v1/inventory").json()["clusters"][0]
    assert [h["name"] for h in backed["hypervisors"]] == ["kvm1"]
    assert {v["uuid"] for v in backed["vms"]} == {VM1, VM2}
    assert backed["vms"][0]["verify"] is True  # in full
    zones = client.get("/api/v1/virtual-infrastructure/cs/zones").json()["zones"]
    assert zones[0]["cluster"] == "zone-1"

    # Schedules and the VM's own routes follow.
    recurring = client.get("/api/v1/schedules").json()["recurring"]
    assert {r["uuid"] for r in recurring} == {VM1, VM2}
    r = client.delete("/api/v1/virtual-infrastructure/cs")
    assert r.status_code == 409 and "zone-1" in r.json()["detail"]["message"]


def test_rules_and_vm_settings_are_edited_in_place(client, cloud):
    _setup_zone(client)
    patch = {
        "protection": {
            "exclude": [VM1],
            "rules": [
                {
                    "name": "shop",
                    "match": {"project": "shop"},
                    "settings": {"schedule": "0 * * * *"},
                }
            ],
        }
    }
    r = client.patch("/api/v1/clusters/zone-1", json=patch)
    assert r.status_code == 200 and r.json()["protection"]["mode"] == "all"
    view = {
        v["name"]: v
        for v in client.get("/api/v1/clusters/zone-1/inventory").json()["vms"]
    }
    assert view["db-1"]["status"] == "excluded" and view["db-1"]["settings"] is None
    assert view["web"]["rule"] == "shop"
    assert view["web"]["sources"]["schedule"] == "rule"
    assert [r["uuid"] for r in client.get("/api/v1/schedules").json()["recurring"]] == [
        VM2
    ]
    # The rules alone: a setting left out is inherited, a null is a setting.
    rules = client.get("/api/v1/clusters/zone-1/protection").json()
    assert rules["settings"] == {"schedule": "0 2 * * *"}
    rules["settings"] = {"schedule": None, "verify": False}
    r = client.put("/api/v1/clusters/zone-1/protection", json=rules)
    assert r.status_code == 200 and r.json()["settings"] == rules["settings"]
    rules["settings"] = {"schedule": "0 2 * * *"}
    client.put("/api/v1/clusters/zone-1/protection", json=rules)
    bad = {"protection": {"rules": [{"name": "x", "match": {}}]}}
    assert client.patch("/api/v1/clusters/zone-1", json=bad).status_code == 422
    assert (
        client.patch("/api/v1/clusters/zone-1", json={"name": "z"}).status_code == 400
    )

    # A setting on the VM itself, then back to what it inherits.
    own = {"uuid": VM2, "verify": False}
    assert client.post("/api/v1/clusters/zone-1/vms", json=own).status_code == 201
    web = client.get("/api/v1/inventory").json()["clusters"][0]["vms"][0]
    assert (web["verify"], web["schedule"], web["name"]) == (False, "0 * * * *", "web")
    assert client.get("/api/v1/clusters/zone-1/vms").json()["vms"] == [
        {"uuid": VM2, "name": None, "disks": [], "verify": False}
    ]
    assert client.delete(f"/api/v1/clusters/zone-1/vms/{VM2}").status_code == 204
    web = client.get("/api/v1/inventory").json()["clusters"][0]["vms"][0]
    assert web["verify"] is True  # still backed up, by its rule


# ---- what a write stops backing up -------------------------------------------


def _chains(tmp_path, uuid, *rotations):
    for rotation in rotations:
        chain = tmp_path / "b" / uuid / rotation / rotation
        chain.mkdir(parents=True)
        (chain / "vda.full.data").write_bytes(b"x")


def _orphans(client) -> dict:
    return {o["uuid"]: o for o in client.get("/api/v1/orphans").json()["orphans"]}


def _exclude_by_put(client):
    cluster = client.get("/api/v1/clusters/zone-1").json()
    cluster["protection"]["exclude"] = [VM1]
    return client.put("/api/v1/clusters/zone-1", json=cluster)


@pytest.mark.parametrize(
    "write",
    [
        lambda c: c.put(
            "/api/v1/clusters/zone-1/protection",
            json={**ZONE["protection"], "exclude": [VM1]},
        ),
        lambda c: c.patch(
            "/api/v1/clusters/zone-1", json={"protection": {"exclude": [VM1]}}
        ),
        _exclude_by_put,
        lambda c: c.delete("/api/v1/clusters/zone-1"),
    ],
    ids=["protection", "patch", "put", "delete"],
)
def test_a_vm_a_write_stops_backing_up_keeps_its_backups(
    client, cloud, tmp_path, write
):
    _setup_zone(client)
    _chains(tmp_path, VM1, "20240601_000000", "20240701_000000")
    jobs = client.app.state.jobs
    jobs._claim_vm(VM1, "j1")
    before = client.get("/api/v1/clusters/zone-1").json()
    assert write(client).status_code == 409  # busy: nothing is saved
    assert client.get("/api/v1/clusters/zone-1").json() == before
    assert _orphans(client) == {}
    jobs._release_vm(VM1)

    assert write(client).status_code in (200, 204)
    assert not jobs.is_active(VM1)
    orphan = _orphans(client)[VM1]
    assert (orphan["name"], orphan["cluster"]) == ("db-1", "zone-1")
    assert orphan["chains"] == 2 and orphan["deleted_at"]


def test_a_write_reserves_only_the_vms_it_stops_backing_up(client, cloud, tmp_path):
    _setup_zone(client)
    _chains(tmp_path, VM1, "r")
    client.app.state.jobs._claim_vm(VM2, "j1")  # another VM is busy
    patch = {"protection": {"exclude": [VM1]}}
    assert client.patch("/api/v1/clusters/zone-1", json=patch).status_code == 200
    assert set(_orphans(client)) == {VM1}
    # Nor does a write that takes no VM's protection wait for any.
    patch = {"protection": {"settings": {"schedule": "0 3 * * *"}}}
    assert client.patch("/api/v1/clusters/zone-1", json=patch).status_code == 200


def test_a_saved_change_is_audited_whatever_its_disk_phase_comes_to(
    client, cloud, tmp_path, monkeypatch
):
    _setup_zone(client)
    _chains(tmp_path, VM1, "r")

    def read_only(*args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(catalog, "write_meta", read_only)
    patch = {"protection": {"exclude": [VM1]}}
    response = client.patch("/api/v1/clusters/zone-1", json=patch)
    assert response.status_code == 500
    assert "saved" in response.json()["detail"]["message"]
    saved = client.get("/api/v1/clusters/zone-1").json()
    assert saved["protection"]["exclude"] == [VM1]
    rows = client.get("/api/v1/audit").json()["audit"]
    log = {(r["action"], r["target"]) for r in rows}
    assert {("inventory.cluster.update", "zone-1"), ("inventory.vm.orphan", VM1)} <= log
    # A change that is refused is no entry.
    before = len(rows)
    assert client.patch("/api/v1/clusters/nope", json=patch).status_code == 404
    assert len(client.get("/api/v1/audit").json()["audit"]) == before


def test_every_chain_is_asked_for_its_ceph_snapshots(
    client, cloud, tmp_path, monkeypatch
):
    """A copy leaves the snapshot with the chain before it."""
    _setup_zone(client)
    _chains(tmp_path, VM1, "20240601_000000", "20240701_000000")
    asked = []
    monkeypatch.setattr(
        client.app.state.jobs,
        "drop_rbd_anchors",
        lambda cluster, *chains: asked.append(sorted(c.name for c in chains)),
    )
    patch = {"protection": {"exclude": [VM1]}}
    assert client.patch("/api/v1/clusters/zone-1", json=patch).status_code == 200
    assert asked == [["20240601_000000", "20240701_000000"]]


def test_a_changed_zone_orphans_nothing(client, cloud, tmp_path):
    _setup_zone(client)
    _chains(tmp_path, VM1, "r")
    client.app.state.jobs._claim_vm(VM1, "j1")  # not asked for
    cloud["error"] = "listHosts: down"  # nor is a failed read a reason
    patch = {"cloudstack": {"zone": "z2"}}
    assert client.patch("/api/v1/clusters/zone-1", json=patch).status_code == 200
    assert not (tmp_path / "b" / VM1 / "meta.json").exists()


def test_a_failed_read_keeps_what_was_seen(client, cloud, tmp_path):
    _setup_zone(client)
    cloud["error"] = "listHosts: down"
    view = client.get("/api/v1/clusters/zone-1/inventory?refresh=true").json()
    assert view["errors"] == ["listHosts: down"]
    assert len(view["vms"]) == 2 and len(view["hosts"]) == 2
    # And a restart, with CloudStack still down, starts from the same.
    cfg = client.app.state.config
    with TestClient(create_api_app(cfg, config_path=tmp_path / "config.yaml")) as c:
        backed = c.get("/api/v1/inventory").json()["clusters"][0]
        assert len(backed["vms"]) == 2 and len(backed["hypervisors"]) == 1


def test_a_kvm_cluster_protects_every_domain_when_asked(client, monkeypatch):
    found = {
        "domains": [discovery.DomainInfo("hv1", VM1, "wiki", "running")],
        "errors": [],
    }
    monkeypatch.setattr(
        discovery, "list_domains", lambda *a, **k: (found["domains"], found["errors"])
    )
    cluster = {"name": "office", "hypervisors": [{"name": "hv1", "fqdn": "h"}]}
    assert client.post("/api/v1/clusters", json=cluster).status_code == 201
    view = client.get("/api/v1/clusters/office/inventory").json()
    assert [(v["name"], v["status"]) for v in view["vms"]] == [("wiki", "unprotected")]
    assert client.get("/api/v1/inventory").json()["clusters"][0]["vms"] == []

    client.patch("/api/v1/clusters/office", json={"protection": {"mode": "all"}})
    backed = client.get("/api/v1/inventory").json()["clusters"][0]
    assert [v["name"] for v in backed["vms"]] == ["wiki"]

    # A new domain is picked up; one on a host that can't be read is kept.
    found["domains"] = [discovery.DomainInfo("hv1", VM2, "crm", "running")]
    found["errors"] = ["hv2: unreachable"]
    view = client.get("/api/v1/clusters/office/inventory?refresh=true").json()
    assert {v["name"] for v in view["vms"]} == {"wiki", "crm"}
    assert view["errors"] == ["hv2: unreachable"]
    found["errors"] = []
    view = client.get("/api/v1/clusters/office/inventory?refresh=true").json()
    assert {v["name"] for v in view["vms"]} == {"crm"}


def test_a_zone_hosts_pools_come_from_cloudstack(client, cloud, monkeypatch):
    """Those of its zone, of its CloudStack cluster and its own, as CloudStack
    last listed them: the host is not asked."""

    def pool(n, name, kind, scope, **kw):
        kw = {"zone": "z1", "state": "Up", "path": f"/{name}", **kw}
        return CloudStackPool(
            id=f"00000000-0000-4000-8000-{n:012d}",
            name=name,
            type=kind,
            scope=scope,
            total_bytes=100,
            used_bytes=40,
            **kw,
        )

    cloud["hosts"][0] = CloudStackHost(
        name="kvm1", ip="10.0.0.1", zone="z1", cluster="c1", state="Up"
    )
    cloud["pools"] = [
        pool(1, "ceph", "RBD", "ZONE"),
        pool(2, "nfs", "NetworkFilesystem", "CLUSTER", cluster="c1"),
        pool(3, "nfs-c2", "NetworkFilesystem", "CLUSTER", cluster="c2"),
        pool(4, "local", "Filesystem", "HOST", address="10.0.0.1"),
        pool(5, "local-9", "Filesystem", "HOST", address="10.0.0.9"),
        pool(6, "ceph-z2", "RBD", "ZONE", zone="z2"),
        pool(7, "shared", "SharedMountPoint", "ZONE", state="Maintenance"),
        pool(8, "odd", "Linstor", "ZONE"),
    ]

    def never(*a, **k):
        raise AssertionError("the host is not asked")

    monkeypatch.setattr(discovery, "list_pools", never)
    _setup_zone(client)
    base = "/api/v1/clusters/zone-1/hypervisors/kvm1/pools"
    listed = client.get(f"{base}?kind=file").json()["pools"]
    assert [(p["title"], p["type"], p["active"]) for p in listed] == [
        ("nfs", "netfs", True),
        ("local", "dir", True),
        ("shared", "dir", False),
    ]
    assert listed[0]["name"] == "00000000-0000-4000-8000-000000000002"
    assert (listed[0]["capacity_bytes"], listed[0]["available_bytes"]) == (100, 60)
    (ceph,) = client.get(f"{base}?kind=rbd").json()["pools"]
    assert (ceph["title"], ceph["type"], ceph["path"]) == ("ceph", "rbd", "ceph")

    # As after a restart with CloudStack away: refused, the host still not asked.
    cloud["error"] = "connection refused"
    client.app.state.virtual_infrastructure._entries.clear()
    reply = client.get(f"{base}?kind=rbd")
    assert (
        reply.status_code == 502
        and "connection refused" in reply.json()["detail"]["message"]
    )


def _office(client, monkeypatch, found, **extra):
    """A KVM cluster that backs up every domain on its one host."""
    monkeypatch.setattr(discovery, "list_domains", lambda *a, **k: (list(found), []))
    client.post("/api/v1/virtual-infrastructure", json=SERVER)
    cluster = {
        "name": "office",
        "hypervisors": [{"name": "kvm1", "fqdn": "h"}],
        "protection": {"mode": "all"},
        **extra,
    }
    assert client.post("/api/v1/clusters", json=cluster).status_code == 201


def test_a_kvm_cluster_leaves_cloudstack_domains_to_their_zone(
    client, cloud, monkeypatch
):
    """A host can run both kinds. CloudStack's VMs, system VMs and routers are
    not the KVM cluster's, unless picked by hand in it."""
    cloud["system"] = [VM4]
    found = [
        discovery.DomainInfo("kvm1", VM1, "i-2-4-VM", "running"),
        discovery.DomainInfo("kvm1", VM2, "i-2-5-VM", "running"),
        discovery.DomainInfo("kvm1", VM4, "v-1-VM", "running"),
        discovery.DomainInfo("kvm1", VM5, "wiki", "running"),
    ]
    _office(client, monkeypatch, found, vms=[{"uuid": VM2, "name": "web"}])
    view = client.get("/api/v1/clusters/office/inventory").json()
    assert {v["uuid"]: v["status"] for v in view["vms"]} == {
        VM2: "protected",
        VM5: "protected",
    }
    assert view["errors"] == []
    backed = client.get("/api/v1/inventory").json()["clusters"][0]
    assert {v["uuid"] for v in backed["vms"]} == {VM2, VM5}
    found = client.get("/api/v1/clusters/office/discover?refresh=true").json()
    assert {d["uuid"] for d in found["domains"]} == {VM2, VM5}


def test_no_new_domain_is_taken_up_while_cloudstack_is_unread(
    client, cloud, monkeypatch
):
    """Until a server is read its domains can't be told apart."""
    cloud["error"] = "connection refused"
    found = [
        discovery.DomainInfo("kvm1", VM1, "i-2-4-VM", "running"),
        discovery.DomainInfo("kvm1", VM5, "wiki", "running"),
    ]
    _office(client, monkeypatch, found)
    view = client.get("/api/v1/clusters/office/inventory").json()
    assert view["vms"] == []
    assert view["errors"] == [
        "CloudStack server 'cs' is not read yet: new VMs are not listed"
    ]
    assert client.get("/api/v1/inventory").json()["clusters"][0]["vms"] == []

    cloud["error"] = None
    inventory = client.app.state.inventory
    client.portal.call(inventory.refresh)
    view = client.get("/api/v1/clusters/office/inventory").json()
    assert [v["uuid"] for v in view["vms"]] == [VM5] and view["errors"] == []

    # As after a restart: what was seen before stays, nothing new comes in.
    cloud["error"] = "connection refused"
    client.app.state.virtual_infrastructure._entries.clear()
    found.append(discovery.DomainInfo("kvm1", VM3, "crm", "running"))
    client.portal.call(inventory.refresh)
    view = client.get("/api/v1/clusters/office/inventory").json()
    assert [v["uuid"] for v in view["vms"]] == [VM5] and len(view["errors"]) == 1


def test_views_serve_the_last_read(client, cloud, monkeypatch):
    """A view reads only a cluster never read. The background reads every
    cluster; after a config change, only what was never read."""
    reads = {"kvm": 0, "cloudstack": 0}

    def list_domains(*a, **k):
        reads["kvm"] += 1
        return [discovery.DomainInfo("hv1", VM1, "wiki", "running")], []

    cloud_read = cloudstack.read

    async def read(server, *, timeout):
        reads["cloudstack"] += 1
        return await cloud_read(server, timeout=timeout)

    monkeypatch.setattr(discovery, "list_domains", list_domains)
    monkeypatch.setattr(cloudstack, "read", read)
    client.post("/api/v1/virtual-infrastructure", json=SERVER)
    cluster = {"name": "office", "hypervisors": [{"name": "hv1", "fqdn": "h"}]}
    for body in (ZONE, cluster):
        assert client.post("/api/v1/clusters", json=body).status_code == 201
    for _ in range(2):
        client.get("/api/v1/clusters/office/inventory")
        client.get("/api/v1/clusters/zone-1/inventory")
        client.get("/api/v1/virtual-infrastructure/cs/zones")
    assert reads == {"kvm": 1, "cloudstack": 1}

    inventory = client.app.state.inventory
    client.portal.call(functools.partial(inventory.refresh, missing=True))
    assert reads == {"kvm": 1, "cloudstack": 1}
    client.portal.call(inventory.refresh)
    assert reads == {"kvm": 2, "cloudstack": 2}


def test_a_failed_first_read_is_not_repeated_by_every_view(client, cloud):
    cloud["error"] = "connection refused"
    client.post("/api/v1/virtual-infrastructure", json=SERVER)
    assert client.post("/api/v1/clusters", json=ZONE).status_code == 201
    view = client.get("/api/v1/clusters/zone-1/inventory").json()
    assert view["as_of"] is None and "connection refused" in view["errors"][0]
    cloud["error"] = None  # a later view serves the failure, it does not read
    assert client.get("/api/v1/clusters/zone-1/inventory").json()["as_of"] is None
    view = client.get("/api/v1/clusters/zone-1/inventory?refresh=true").json()
    assert view["as_of"] and len(view["vms"]) == 2


def test_a_stopped_vm_is_skipped_only_when_asked(tmp_path, monkeypatch):
    def cfg(skip):
        return AppConfig(
            repositories={"repositories": [{"name": "d", "dir": str(tmp_path / "b")}]},
            virtual_infrastructure=[SERVER],
            clusters=[
                {
                    "name": "z",
                    "cloudstack": {"server": "cs", "zone": "z1"},
                    "protection": {"skip_stopped": skip},
                    "vms": [{"uuid": VM1, "schedule": "0 2 * * *"}],
                }
            ],
        )

    def gone(hypervisors, uuid, *a, **k):
        raise discovery.DomainNotFound(uuid)

    monkeypatch.setattr(discovery, "locate", gone)

    async def fire(sched, jobs):
        await sched._fire("z", VM1)
        (job,) = jobs._jobs.values()
        await job.done.wait()

    for skip, stopped, status in (
        (True, True, "skipped"),
        (True, False, "failed"),
        (False, True, "failed"),
    ):
        config = cfg(skip)
        jobs = JobManager(lambda: config)
        sched = BackupScheduler(jobs, lambda: config, stopped=lambda c, u: stopped)
        asyncio.run(fire(sched, jobs))
        assert [j.status for j in jobs._jobs.values()] == [status]
