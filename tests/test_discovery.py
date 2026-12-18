import subprocess

import pytest

from nc_backup.config import Hypervisor
from nc_backup.hypervisor import discovery
from nc_backup.hypervisor.discovery import (
    DomainAmbiguous,
    DomainNotFound,
    disk_sizes,  # bound here → unaffected by the autouse disk_sizes stub
    locate,
    resolve_uri,
)


def _cp(returncode, stdout=""):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=""
    )


def _runner(defined_on: dict[str, str]):
    """Fake virsh: `defined_on` maps a connection URI -> domain name."""

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            name = defined_on.get(uri)
            return _cp(0, name + "\n") if name else _cp(1)
        if sub == "domstate":
            return _cp(0, "shut off\n") if uri in defined_on else _cp(1)
        return _cp(1)

    return run


def _hvs():
    return [
        Hypervisor(name="a", fqdn="a.example.com"),
        Hypervisor(name="b", fqdn="b.example.com"),
    ]


def test_uri_substitution():
    hv = Hypervisor(name="a", fqdn="a.example.com")
    assert resolve_uri(hv) == "qemu+ssh://root@a.example.com/system"


def test_probe_reachability_up_down_and_hostkey():
    hvs = _hvs()
    up_uri = resolve_uri(hvs[0])

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        assert argv[argv.index("-c") + 2] == "hostname"
        if uri == up_uri:
            return _cp(0, "host\n")
        return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

    r = discovery.probe_reachability(hvs, runner=run)
    assert r["a"]["status"] == "up" and r["a"]["error"] is None
    assert r["b"]["status"] == "down" and r["b"]["error"] == "boom"

    hostkey = [Hypervisor(name="x", fqdn="x.example.com")]

    def hk(argv):
        return subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="Host key verification failed"
        )

    assert (
        discovery.probe_reachability(hostkey, runner=hk)["x"]["status"] == "unverified"
    )


def test_probe_reachability_skips_untrusted_ssh_host(tmp_path):
    """With an ssh_dir set, an untrusted host is reported 'unverified' and never
    contacted (no unsolicited connection)."""
    hvs = [Hypervisor(name="a", fqdn="a.example.com")]
    called = []

    def run(argv):
        called.append(argv)
        return _cp(0, "host\n")

    r = discovery.probe_reachability(hvs, runner=run, ssh_dir=tmp_path)
    assert r["a"]["status"] == "unverified"
    assert called == []  # untrusted host was never probed


def test_found_on_one_host():
    hvs = _hvs()
    loc = locate(hvs, "u-1", runner=_runner({resolve_uri(hvs[1]): "domB"}))
    assert loc.hypervisor.name == "b"
    assert loc.name == "domB"
    assert loc.state == "shut off"


def test_not_found_anywhere():
    with pytest.raises(DomainNotFound):
        locate(_hvs(), "u-1", runner=_runner({}))


def test_ambiguous_multiple_hosts():
    hvs = _hvs()
    both = {resolve_uri(hvs[0]): "domA", resolve_uri(hvs[1]): "domB"}
    with pytest.raises(DomainAmbiguous):
        locate(hvs, "u-1", runner=_runner(both))


def test_list_disks_parses_dumpxml():
    xml = """
    <domain>
      <devices>
        <disk type='file' device='disk'><target dev='vda' bus='virtio'/></disk>
        <disk type='file' device='disk'><target dev='vdb' bus='virtio'/></disk>
        <disk type='file' device='cdrom'><target dev='sda' bus='sata'/></disk>
      </devices>
    </domain>
    """

    def run(argv):
        assert argv[argv.index("-c") + 2] == "dumpxml"
        return _cp(0, xml)

    disks = discovery.list_disks(_hvs()[0], "u-1", runner=run)
    assert [d.dev for d in disks] == ["vda", "vdb"]  # cdrom excluded
    assert all(d.type == "file" and d.rbd is None for d in disks)


def test_list_disks_reads_the_format():
    disks = _list_disks_xml("""
        <disk type='file' device='disk'><driver name='qemu' type='raw'/><target dev='vda'/></disk>
        <disk type='block' device='disk'><driver name='qemu' type='raw'/><target dev='vdb'/></disk>
        <disk type='file' device='disk'><driver name='qemu' type='qcow2'/><target dev='vdc'/></disk>
        <disk type='file' device='disk'><target dev='vdd'/></disk>
        <disk type='network' device='disk'><driver name='qemu' type='raw'/>
          <source protocol='rbd' name='vms/disk-1'/><target dev='vde'/></disk>""")
    assert [d.format for d in disks] == ["raw", "raw", "qcow2", "", "raw"]
    assert discovery.raw_disks(disks) == ["vda", "vdb"]  # not the Ceph one


_SECRET = "5f2a1c3e-0d4b-4a6f-9b7e-1c2d3e4f5a6b"


def _list_disks_xml(devices: str):
    xml = f"<domain><devices>{devices}</devices></domain>"
    return discovery.list_disks(_hvs()[0], "u-1", runner=lambda argv: _cp(0, xml))


def test_list_disks_detects_rbd():
    (disk,) = _list_disks_xml(f"""
        <disk type='network' device='disk'>
          <driver name='qemu' type='raw'/>
          <auth username='libvirt'><secret type='ceph' uuid='{_SECRET}'/></auth>
          <source protocol='rbd' name='vms/disk-1'>
            <host name='10.0.0.1' port='6789'/>
            <host name='fd00::2'/>
          </source>
          <target dev='vda' bus='virtio'/>
        </disk>""")
    assert disk.type == "network" and disk.problem is None
    assert disk.rbd.spec == "vms/disk-1"
    assert disk.rbd.auth.mons == ("10.0.0.1:6789", "[fd00::2]")
    assert (disk.rbd.auth.user, disk.rbd.auth.secret) == ("libvirt", _SECRET)


def test_list_disks_rbd_auth_under_source_and_namespace():
    (disk,) = _list_disks_xml(f"""
        <disk type='network' device='disk'>
          <source protocol='rbd' name='vms/tenant/disk-1'>
            <auth username='libvirt'><secret type='ceph' uuid='{_SECRET}'/></auth>
          </source>
          <target dev='vda'/>
        </disk>""")
    assert disk.rbd.spec == "vms/tenant/disk-1"
    assert disk.rbd.auth.mons == () and disk.rbd.auth.secret == _SECRET


def test_list_disks_rbd_without_auth_uses_host_config():
    (disk,) = _list_disks_xml("""
        <disk type='network' device='disk'>
          <source protocol='rbd' name='vms/disk-1'/><target dev='vda'/>
        </disk>""")
    assert disk.rbd.spec == "vms/disk-1" and disk.rbd.auth is None


@pytest.mark.parametrize(
    "source, auth",
    [
        ("vms/-rf", ""),  # would parse as an option
        ("vms/a;reboot", ""),
        ("vms", ""),  # no image
        ("vms/disk-1", "<auth username='libvirt'><secret usage='x'/></auth>"),
        ("vms/disk-1", "<auth username='-x'><secret uuid='%s'/></auth>" % _SECRET),
    ],
)
def test_list_disks_flags_unusable_rbd_disk(source, auth):
    """An rbd disk that can't be used safely is reported, not raised, and the
    other disks still list."""
    bad, good = _list_disks_xml(f"""
        <disk type='network' device='disk'>{auth}
          <source protocol='rbd' name='{source}'/><target dev='vda'/>
        </disk>
        <disk type='file' device='disk'><target dev='vdb'/></disk>""")
    assert bad.rbd is None and bad.problem
    assert good.dev == "vdb" and good.problem is None


def test_list_disks_other_network_protocol_is_not_rbd():
    (disk,) = _list_disks_xml("""
        <disk type='network' device='disk'>
          <source protocol='iscsi' name='iqn.2020-01.com.example/1'/>
          <target dev='vda'/>
        </disk>""")
    assert disk.type == "network" and disk.rbd is None and disk.problem is None


def test_disk_sizes_via_domblkinfo():
    xml = """
    <domain><devices>
      <disk type='file' device='disk'><target dev='vda' bus='virtio'/></disk>
      <disk type='file' device='disk'><target dev='vdb' bus='virtio'/></disk>
    </devices></domain>
    """

    def run(argv):
        sub = argv[argv.index("-c") + 2]
        if sub == "dumpxml":
            return _cp(0, xml)
        if sub == "domblkinfo":
            dev = argv[-1]
            # vda: allocation < capacity → allocation used; vdb: allocation 0 → capacity
            if dev == "vda":
                return _cp(
                    0,
                    "Capacity:   2147483648\nAllocation: 1073741824\nPhysical: 1073741824\n",
                )
            return _cp(0, "Capacity:   5368709120\nAllocation: 0\nPhysical: 0\n")
        return _cp(1)

    sizes = disk_sizes(_hvs()[0], "u-1", runner=run)
    assert sizes == {"vda": 1073741824, "vdb": 5368709120}


def test_virsh_command_prefix_is_used():
    seen = []

    def run(argv):
        seen.append(argv)
        return _cp(1)

    with pytest.raises(DomainNotFound):
        locate(_hvs(), "u-1", virsh_command="sudo virsh", runner=run)
    assert seen[0][:2] == ["sudo", "virsh"]
    assert seen[0][2:4] == ["-c", "qemu+ssh://root@a.example.com/system"]


def test_list_domains_across_hypervisors_dedupes():
    hvs = _hvs()
    uri_a, uri_b = resolve_uri(hvs[0]), resolve_uri(hvs[1])
    domains_by_uri = {uri_a: {"u-1": "vm1"}, uri_b: {"u-1": "vm1", "u-2": "vm2"}}

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        doms = domains_by_uri[uri]
        if sub == "list":
            return _cp(0, "\n".join(doms) + "\n")
        if sub == "domname":
            return _cp(0, doms[argv[-1]] + "\n")
        if sub == "domstate":
            return _cp(0, "shut off\n")
        return _cp(1)

    domains, errors = discovery.list_domains(hvs, runner=run)
    assert errors == []
    assert {(d.uuid, d.name, d.hypervisor) for d in domains} == {
        ("u-1", "vm1", "a"),  # seen on both; first hypervisor wins
        ("u-2", "vm2", "b"),
    }


def test_list_domains_unreachable_hypervisor_reports_error():
    hvs = _hvs()
    reachable = resolve_uri(hvs[1])

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if uri != reachable:
            return _cp(1)
        if sub == "list":
            return _cp(0, "u-9\n")
        if sub == "domname":
            return _cp(0, "vm9\n")
        return _cp(0, "running\n")

    domains, errors = discovery.list_domains(hvs, runner=run)
    assert [(d.uuid, d.state) for d in domains] == [("u-9", "running")]
    assert len(errors) == 1 and errors[0].startswith("a:")


# ---- SSH host-key handling ---------------------------------------------------


def test_resolve_uri_pins_known_hosts(tmp_path):
    hv = Hypervisor(name="a", fqdn="a.example.com")
    uri = discovery.resolve_uri(hv, tmp_path)
    assert uri.startswith("qemu+ssh://root@a.example.com/system?known_hosts=")
    # without ssh_dir (and for non-ssh URIs) nothing changes
    assert discovery.resolve_uri(hv) == "qemu+ssh://root@a.example.com/system"


def test_resolve_uri_pins_pkipath_for_tls(tmp_path):
    hv = Hypervisor(name="a", fqdn="a.example.com", uri="qemu+tls://{fqdn}/system")
    # a qemu+tls URI always gets ?pkipath=<tls_dir>
    uri = discovery.resolve_uri(hv, tmp_path, tmp_path / "qemu-tls")
    assert uri == f"qemu+tls://a.example.com/system?pkipath={tmp_path / 'qemu-tls'}"
    # no tls_dir → untouched; ssh_dir doesn't add pkipath to a tls URI
    assert discovery.resolve_uri(hv, tmp_path) == "qemu+tls://a.example.com/system"
    # an ssh URI is unaffected by tls_dir
    ssh = Hypervisor(name="b", fqdn="b.example.com")
    assert "pkipath" not in discovery.resolve_uri(ssh, None, tmp_path / "qemu-tls")


def test_augment_tls_uri_respects_operator_params(tmp_path):
    # The stored Hypervisor.uri may carry no query params (config validation),
    # so exercise the augment function directly on raw strings.
    tls = tmp_path / "qemu-tls"
    # an explicit pkipath is kept
    assert discovery._augment_tls_uri(
        "qemu+tls://h/system?pkipath=/custom", tls
    ).endswith("pkipath=/custom")
    # a caller-supplied no_verify is stripped and pkipath is still pinned
    out = discovery._augment_tls_uri("qemu+tls://h/system?no_verify=1", tls)
    assert "no_verify" not in out and "pkipath=" in out


def _hostkey_failure(argv):
    return subprocess.CompletedProcess(
        argv, 255, stdout="", stderr="Host key verification failed.\r\n"
    )


def _asked(states: dict[str, str]):
    """Fake virsh: `states` maps a hypervisor's URI to its domain's state.
    Returns the runner and the URIs it was asked `domname` on."""
    asked = []

    def run(argv):
        uri, sub = argv[argv.index("-c") + 1], argv[argv.index("-c") + 2]
        if sub == "domname":
            asked.append(uri)
        if uri not in states:
            return _cp(1)
        return _cp(0, "dom\n" if sub == "domname" else states[uri] + "\n")

    return run, asked


def test_locate_asks_only_the_host_a_vm_last_ran_on():
    a, b = (resolve_uri(hv) for hv in _hvs())
    run, asked = _asked({b: "running"})
    assert locate(_hvs(), "u-1", runner=run, first="b").hypervisor.name == "b"
    assert asked == [b]


def test_locate_asks_every_host_unless_the_vm_runs_on_the_first():
    a, b = (resolve_uri(hv) for hv in _hvs())
    # Moved away: found on the other host.
    run, asked = _asked({a: "running"})
    assert locate(_hvs(), "u-1", runner=run, first="b").hypervisor.name == "a"
    assert sorted(asked) == [a, b]
    # Shut off where it was last seen: another host may run it.
    run, asked = _asked({a: "running", b: "shut off"})
    with pytest.raises(discovery.DomainAmbiguous):
        locate(_hvs(), "u-1", runner=run, first="b")
    assert sorted(asked) == [a, b]
    # A host that is no longer the cluster's is no hint.
    run, asked = _asked({a: "shut off"})
    assert locate(_hvs(), "u-1", runner=run, first="gone").hypervisor.name == "a"
    assert sorted(asked) == [a, b]


def test_locate_raises_hostkey_unverified_instead_of_not_found():
    with pytest.raises(discovery.HostKeyUnverified) as e:
        locate(_hvs(), "u-1", runner=_hostkey_failure)
    assert e.value.hosts == ["a", "b"]
    assert "hostkeys scan" in str(e.value)  # actionable, not "not found"


def test_locate_match_elsewhere_beats_hostkey_failure():
    hvs = _hvs()
    good = resolve_uri(hvs[1])

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        if uri != good:
            return _hostkey_failure(argv)
        sub = argv[argv.index("-c") + 2]
        return _cp(0, "domB\n" if sub == "domname" else "running\n")

    loc = locate(hvs, "u-1", runner=run)
    assert loc.hypervisor.name == "b"


def test_list_domains_hostkey_error_is_actionable():
    hvs = _hvs()
    good = resolve_uri(hvs[1])

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        if uri != good:
            return _hostkey_failure(argv)
        sub = argv[argv.index("-c") + 2]
        if sub == "list":
            return _cp(0, "u-9\n")
        return _cp(0, "vm9\n" if sub == "domname" else "running\n")

    domains, errors = discovery.list_domains(hvs, runner=run)
    assert [d.uuid for d in domains] == ["u-9"]
    assert len(errors) == 1 and errors[0].startswith("a:")
    assert "hostkeys" in errors[0]


def test_fqdn_optional_local_uri():
    # A local hypervisor needs no fqdn; it must validate and resolve without
    # substituting a literal "None" into the URI.
    hv = Hypervisor(name="localhost", uri="qemu:///system")  # fqdn omitted
    assert hv.fqdn is None
    assert resolve_uri(hv) == "qemu:///system"
    # An empty fqdn on an ssh template substitutes to empty, never "None".
    hv2 = Hypervisor(name="h", fqdn="", uri="qemu+ssh://root@{fqdn}/system")
    assert "None" not in resolve_uri(hv2)


def test_locate_survives_domstate_error():
    """A domstate query that times out must not abort discovery — the found
    domain is returned with state 'unknown' instead of raising."""
    hvs = _hvs()

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "domname":
            return _cp(0, "domB\n") if uri == resolve_uri(hvs[1]) else _cp(1)
        if sub == "domstate":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)
        return _cp(1)

    loc = locate(hvs, "u-1", runner=run)
    assert loc.hypervisor.name == "b" and loc.name == "domB"
    assert loc.state == "unknown"


def test_list_domains_survives_domstate_error():
    """One flaky per-domain query degrades that field to 'unknown'; it must not
    fail the whole host listing."""
    hvs = _hvs()

    def run(argv):
        uri = argv[argv.index("-c") + 1]
        sub = argv[argv.index("-c") + 2]
        if sub == "list":
            return _cp(0, "u-1\n") if uri == resolve_uri(hvs[0]) else _cp(0, "")
        if sub == "domname":
            return _cp(0, "domA\n")
        if sub == "domstate":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)
        return _cp(1)

    domains, errors = discovery.list_domains(hvs, runner=run)
    assert [d.uuid for d in domains] == ["u-1"]
    assert domains[0].name == "domA" and domains[0].state == "unknown"
    assert errors == []


# ---- storage pools (restore targets) ----------------------------------------

_POOL_XML = (
    '<pool type="{t}"><name>{n}</name>'
    '<capacity unit="bytes">100</capacity>'
    '<available unit="bytes">40</available>'
    "<target><path>/pools/{n}</path></target></pool>"
)


def _pool_runner(all_names, active_names, xml_by_name):
    def run(argv):
        if "pool-list" in argv:
            names = all_names if "--all" in argv else active_names
            return _cp(0, "".join(f"{n}\n" for n in names))
        if "pool-dumpxml" in argv:
            xml = xml_by_name.get(argv[-1])
            return _cp(0, xml) if xml else _cp(1)
        return _cp(1)

    return run


def test_list_pools_filters_to_filesystem_and_marks_active():
    run = _pool_runner(
        all_names=["default", "ceph", "stopped"],
        active_names=["default"],
        xml_by_name={
            "default": _POOL_XML.format(t="dir", n="default"),
            "ceph": '<pool type="rbd"><name>ceph</name></pool>',  # no path → filtered
            "stopped": _POOL_XML.format(t="netfs", n="stopped"),
        },
    )
    pools = discovery.list_pools(Hypervisor(name="h", fqdn="h"), runner=run)
    assert [p.name for p in pools] == ["default", "stopped"]  # rbd excluded
    by = {p.name: p for p in pools}
    assert by["default"].active is True and by["default"].available_bytes == 40
    assert by["stopped"].active is False and by["stopped"].path == "/pools/stopped"


def test_rbd_pools_are_listed_by_their_ceph_pool():
    rbd_xml = (
        '<pool type="rbd"><name>{n}</name><capacity>100</capacity>'
        "<available>40</available><source><name>{c}</name></source></pool>"
    )
    run = _pool_runner(
        all_names=["default", "ceph", "stopped"],
        active_names=["default", "ceph"],
        xml_by_name={
            "default": _POOL_XML.format(t="dir", n="default"),
            "ceph": rbd_xml.format(n="ceph", c="vms"),
            "stopped": rbd_xml.format(n="stopped", c="old"),
        },
    )
    hv = Hypervisor(name="h", fqdn="h")
    pools = discovery.list_pools(hv, runner=run, kind="rbd")
    assert [(p.name, p.type, p.path, p.active) for p in pools] == [
        ("ceph", "rbd", "vms", True),
        ("stopped", "rbd", "old", False),
    ]
    assert str(discovery.resolve_pool_path(hv, "ceph", runner=run, kind="rbd")) == "vms"
    for bad in ("default", "stopped", "vms"):  # a file pool, inactive, a Ceph name
        with pytest.raises(discovery.PoolNotFound, match="Ceph RBD storage pool"):
            discovery.resolve_pool_path(hv, bad, runner=run, kind="rbd")


def test_resolve_pool_path_requires_active_fs_pool():
    run = _pool_runner(
        all_names=["default", "ceph", "stopped"],
        active_names=["default"],
        xml_by_name={
            "default": _POOL_XML.format(t="dir", n="default"),
            "ceph": '<pool type="rbd"><name>ceph</name></pool>',
            "stopped": _POOL_XML.format(t="dir", n="stopped"),
        },
    )
    hv = Hypervisor(name="h", fqdn="h")
    assert (
        str(discovery.resolve_pool_path(hv, "default", runner=run)) == "/pools/default"
    )
    for bad in ("ceph", "stopped", "nonexistent"):
        with pytest.raises(discovery.PoolNotFound):
            discovery.resolve_pool_path(hv, bad, runner=run)


def test_list_pools_raises_when_hypervisor_unreachable():
    def run(argv):
        return _cp(1, "")  # pool-list fails

    with pytest.raises(discovery.PoolQueryError):
        discovery.list_pools(Hypervisor(name="h", fqdn="h"), runner=run)
