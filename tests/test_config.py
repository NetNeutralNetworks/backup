import pytest
from pydantic import ValidationError

from nc_backup.config import (
    ApiServiceConfig,
    AppConfig,
    AuthMode,
    BackupRepository,
    Hypervisor,
    GatewayServiceConfig,
    SystemConfig,
    Vm,
    load_api_config,
    load_gateway_config,
    redacted_dict,
    save_service_config,
)


# ---- hypervisor URI validation ---------------------------------------------


def test_hypervisor_accepts_supported_transports():
    Hypervisor(name="ssh", fqdn="h.example.com")  # default qemu+ssh template
    Hypervisor(name="tls", fqdn="h.example.com", uri="qemu+tls://{fqdn}/system")
    Hypervisor(name="local", uri="qemu:///system")  # no host/user
    Hypervisor(name="v6", fqdn="::1", uri="qemu+ssh://root@[{fqdn}]:2222/system")


@pytest.mark.parametrize(
    "kwargs",
    [
        # qemu+ext runs an arbitrary local command — refused
        {"name": "x", "fqdn": "h", "uri": "qemu+ext:///system"},
        # plaintext/other transports are not allow-listed
        {"name": "x", "fqdn": "h", "uri": "qemu+tcp://{fqdn}/system"},
        # leading-dash host would be parsed by ssh as an option
        {"name": "x", "fqdn": "-oProxyCommand=touch pwned"},
        # leading-dash username, same option-injection risk
        {"name": "x", "fqdn": "h", "uri": "qemu+ssh://-oProxyCommand=x@{fqdn}/system"},
        # whitespace / shell metacharacters in the host
        {"name": "x", "fqdn": "h;touch pwned"},
        # query params are forbidden (server pins known_hosts/keyfile/pkipath)
        {
            "name": "x",
            "fqdn": "h",
            "uri": "qemu+ssh://root@{fqdn}/system?socket=/run/x",
        },
        {"name": "x", "fqdn": "h", "uri": "qemu+tls://{fqdn}/system?no_verify=1"},
        # fragment is forbidden too
        {"name": "x", "fqdn": "h", "uri": "qemu+ssh://root@{fqdn}/system#frag"},
    ],
)
def test_hypervisor_uri_validation_rejects(kwargs):
    with pytest.raises(ValidationError):
        Hypervisor(**kwargs)


# ---- backup repositories ---------------------------------------------------


def test_repositories_survive_roundtrip():
    c = AppConfig(
        repositories={
            "repositories": [
                {"name": "p", "dir": "/mnt/a"},
                {"name": "q", "dir": "/mnt/b", "max_concurrent": 2},
            ],
            "default_repository": "p",
        }
    )
    dumped = c.repositories.model_dump(mode="json")
    assert len(dumped["repositories"]) == 2 and dumped["default_repository"] == "p"
    reloaded = AppConfig(repositories=dumped).repositories
    assert reloaded.repository_by_name("q").max_concurrent == 2
    assert reloaded.default_repo().name == "p"


def test_single_repository_is_default_without_naming_it():
    c = AppConfig(repositories={"repositories": [{"name": "solo", "dir": "/mnt/a"}]})
    assert c.repositories.default_repository is None
    assert c.repositories.default_repo().name == "solo"


@pytest.mark.parametrize(
    "repositories",
    [
        {
            "repositories": [{"name": "p", "dir": "/a"}, {"name": "p", "dir": "/b"}],
            "default_repository": "p",
        },  # dup name
        {
            "repositories": [{"name": "p", "dir": "/a"}, {"name": "q", "dir": "/b"}]
        },  # no default, several
        {
            "repositories": [{"name": "p", "dir": "/a"}],
            "default_repository": "q",
        },  # unknown default
        {
            "repositories": [{"name": "p", "dir": "relative"}],
            "default_repository": "p",
        },  # non-absolute
    ],
)
def test_repository_validators_reject(repositories):
    with pytest.raises(ValidationError):
        AppConfig(repositories=repositories)


def test_old_layout_under_backup_is_rejected():
    # Repositories now live under their own `repositories` section; the old
    # `backup.repositories` location is rejected (extra="forbid"), no migration.
    with pytest.raises(ValidationError):
        AppConfig(backup={"repositories": [{"name": "p", "dir": "/a"}]})


def test_repository_for_resolves_named_else_default():
    c = AppConfig(
        repositories={
            "repositories": [
                {"name": "primary", "dir": "/mnt/a"},
                {"name": "archive", "dir": "/mnt/b"},
            ],
            "default_repository": "primary",
        },
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {"uuid": "11111111-1111-1111-1111-111111111111"},
                    {
                        "uuid": "22222222-2222-2222-2222-222222222222",
                        "repository": "archive",
                    },
                ],
            }
        ],
    )
    vms = {v.uuid: v for v in c.clusters[0].vms}
    assert (
        c.repository_for(vms["11111111-1111-1111-1111-111111111111"]).name == "primary"
    )  # default
    assert (
        str(c.repository_for(vms["22222222-2222-2222-2222-222222222222"]).dir)
        == "/mnt/b"
    )


def test_unknown_vm_repository_rejected():
    with pytest.raises(ValidationError):
        AppConfig(
            repositories={"repositories": [{"name": "p", "dir": "/a"}]},
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "11111111-1111-1111-1111-111111111111",
                            "repository": "nope",
                        }
                    ],
                }
            ],
        )
    # a repository model can be built for the security test's use
    assert BackupRepository(name="p", dir="/a").max_concurrent == 4


def _load(path):
    """Parse a backup_server (AppConfig) YAML file, or defaults if absent."""
    import pathlib

    import yaml

    path = pathlib.Path(path)
    if path.exists():
        return AppConfig.model_validate(yaml.safe_load(path.read_text()) or {})
    return AppConfig()


def test_missing_file_returns_defaults(tmp_path):
    config = _load(tmp_path / "does-not-exist.yaml")
    assert config.config.api.host == "localhost"
    assert config.config.api.port == 8443
    assert config.clusters == []


def test_parses_clusters_and_vms(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "repositories:\n"
        "  repositories:\n"
        "    - name: default\n"
        "      dir: /data\n"
        "clusters:\n"
        "  - name: c1\n"
        "    hypervisors:\n"
        "      - name: hv1\n"
        "        fqdn: hv1.example.com\n"
        "    vms:\n"
        "      - uuid: a1a1a1a1-1111-1111-1111-111111111111\n"
        "        type: copy\n"
        "        schedule: '0 0 * * *'\n"
    )
    config = _load(path)
    assert str(config.repositories.default_repo().dir) == "/data"
    vm = config.clusters[0].vms[0]
    assert vm.uuid == "a1a1a1a1-1111-1111-1111-111111111111"
    assert vm.type == "copy"
    assert vm.rotation is None  # a copy has no rotation
    assert config.clusters[0].hypervisors[0].uri == "qemu+ssh://root@{fqdn}/system"


def test_copy_vm_rejects_a_rotation():
    # A copy is a standalone full (its own folder per backup) — rotation is
    # meaningless and rejected, while an auto VM gets the monthly default.
    with pytest.raises(ValidationError):
        Vm(
            uuid="00000000-0000-0000-0000-000000000000",
            type="copy",
            rotation="0 0 1 * *",
        )
    assert Vm(uuid="00000000-0000-0000-0000-000000000000", type="copy").rotation is None
    assert (
        Vm(uuid="00000000-0000-0000-0000-000000000000", type="auto").rotation
        == "0 0 1 * *"
    )


def test_compress_level_requires_compress():
    # A level is only meaningful with compression on; range is 1-16.
    assert (
        Vm(
            uuid="00000000-0000-0000-0000-000000000000", compress=True, compress_level=3
        ).compress_level
        == 3
    )
    assert (
        Vm(uuid="00000000-0000-0000-0000-000000000000", compress=True).compress_level
        is None
    )
    with pytest.raises(ValidationError):
        Vm(
            uuid="00000000-0000-0000-0000-000000000000",
            compress=False,
            compress_level=3,
        )
    for bad in (0, 17):
        with pytest.raises(ValidationError):
            Vm(
                uuid="00000000-0000-0000-0000-000000000000",
                compress=True,
                compress_level=bad,
            )


def test_nbd_port_range_must_not_be_inverted():
    """An inverted range can never allocate, so reject it at load rather than
    failing every backup at launch."""
    assert (
        SystemConfig(nbd_port_first=21000, nbd_port_last=21000).nbd_port_last == 21000
    )
    with pytest.raises(ValidationError):
        SystemConfig(nbd_port_first=21001, nbd_port_last=21000)
    for bad in (0, 65536):
        with pytest.raises(ValidationError):
            SystemConfig(nbd_port_first=bad)


def test_invalid_unknown_key_raises(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("nonsense_key: 1\n")
    with pytest.raises(ValidationError):
        _load(path)


def test_invalid_vm_type_raises(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "clusters:\n  - name: c1\n    vms:\n      - uuid: u\n        type: bogus\n"
    )
    with pytest.raises(ValidationError):
        _load(path)


def test_per_vm_retention_override():
    config = AppConfig(
        config={"backup": {"retention": {"count": 6, "unit": "months"}}},
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "c0000000-0000-0000-0000-000000000001",
                        "retention": {"count": 12, "unit": "rotations"},
                    },
                    {"uuid": "c0000000-0000-0000-0000-000000000002"},
                ],
            }
        ],
    )
    vms = {vm.uuid: vm for vm in config.clusters[0].vms}
    override = config.retention_for(vms["c0000000-0000-0000-0000-000000000001"])
    assert (override.count, override.unit) == (12, "rotations")  # per-VM override
    glob = config.retention_for(vms["c0000000-0000-0000-0000-000000000002"])
    assert (glob.count, glob.unit) == (6, "months")  # falls back to global


def test_retention_defaults_to_two_months():
    config = AppConfig(
        clusters=[
            {"name": "c1", "vms": [{"uuid": "00000000-0000-0000-0000-000000000000"}]}
        ]
    )
    default = config.retention_for(config.clusters[0].vms[0])
    assert (default.count, default.unit) == (2, "months")


def test_retention_explicit_none_means_forever():
    config = AppConfig(
        config={"backup": {"retention": None}},
        clusters=[
            {"name": "c1", "vms": [{"uuid": "00000000-0000-0000-0000-000000000000"}]}
        ],
    )
    assert config.retention_for(config.clusters[0].vms[0]) is None


def test_retention_rejects_bad_unit_and_count():
    with pytest.raises(ValidationError):
        AppConfig(backup={"retention": {"count": 6, "unit": "fortnights"}})
    with pytest.raises(ValidationError):
        AppConfig(backup={"retention": {"count": 0, "unit": "days"}})
    with pytest.raises(ValidationError):
        AppConfig(backup={"retention": 6})  # bare int rejected; unit must be explicit


def test_vm_disk_selection_fields():
    cfg = AppConfig(
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "00000000-0000-0000-0000-000000000000",
                        "raw": True,
                        "disks": ["vda", "vdb"],
                    }
                ],
            }
        ]
    )
    vm = cfg.clusters[0].vms[0]
    assert vm.raw is True
    assert vm.disks == ["vda", "vdb"]


def test_vm_disk_defaults():
    vm = (
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "vms": [{"uuid": "00000000-0000-0000-0000-000000000000"}],
                }
            ]
        )
        .clusters[0]
        .vms[0]
    )
    assert vm.raw is False and vm.disks == []


def test_schedule_valid_dom_only_ok():
    AppConfig(
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "00000000-0000-0000-0000-000000000000",
                        "schedule": "* * 2,15 * *",
                    }
                ],
            }
        ]
    )


def test_schedule_rejects_both_dom_and_dow():
    with pytest.raises(
        ValidationError
    ):  # ambiguous across scheduler (AND) vs rotation (OR)
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "00000000-0000-0000-0000-000000000000",
                            "schedule": "0 0 1 * 1",
                        }
                    ],
                }
            ]
        )


def test_invalid_cron_rejected():
    with pytest.raises(ValidationError):
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "00000000-0000-0000-0000-000000000000",
                            "schedule": "not a cron",
                        }
                    ],
                }
            ]
        )


def test_schedule_rejects_both_dom_and_dow_six_field():
    # 6-field expr (trailing seconds): day-of-month/day-of-week are still fields
    # 2 and 4, so the ambiguity guard must catch this (not read month/seconds).
    with pytest.raises(ValidationError):
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "vms": [
                        {
                            "uuid": "00000000-0000-0000-0000-000000000000",
                            "schedule": "0 0 1 * MON 30",
                        }
                    ],
                }
            ]
        )


def test_schedule_six_field_month_and_seconds_ok():
    # dom and dow are both '*' → not ambiguous; must not be rejected by reading
    # the month/seconds fields instead.
    AppConfig(
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "00000000-0000-0000-0000-000000000000",
                        "schedule": "0 0 * 6 * 30",
                    }
                ],
            }
        ]
    )


def test_misfire_grace_time_default():
    assert AppConfig().config.backup.misfire_grace_time == 3600


def test_rejects_duplicate_cluster_name():
    with pytest.raises(ValidationError):
        AppConfig(clusters=[{"name": "c1"}, {"name": "c1"}])


def test_rejects_duplicate_hypervisor_name_within_cluster():
    with pytest.raises(ValidationError):
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "hypervisors": [
                        {"name": "hv1", "fqdn": "a"},
                        {"name": "hv1", "fqdn": "b"},
                    ],
                }
            ]
        )


def test_rejects_duplicate_vm_uuid_across_clusters():
    with pytest.raises(ValidationError):
        AppConfig(
            clusters=[
                {
                    "name": "c1",
                    "vms": [{"uuid": "00000000-0000-0000-0000-000000000000"}],
                },
                {
                    "name": "c2",
                    "vms": [{"uuid": "00000000-0000-0000-0000-000000000000"}],
                },
            ]
        )


def test_save_load_roundtrip(tmp_path):
    path = tmp_path / "c.yaml"
    service = ApiServiceConfig(
        backup_server={
            "repositories": {"repositories": [{"name": "default", "dir": "/data"}]},
            "config": {
                "notifications": {
                    "enabled": True,
                    "provider": {
                        "type": "jira_service_management",
                        "api_key": "secret",
                    },
                },
            },
            "clusters": [
                {
                    "name": "c1",
                    "vms": [{"uuid": "a1a1a1a1-1111-1111-1111-111111111111"}],
                }
            ],
        }
    )
    save_service_config(service, path)
    assert load_api_config(path) == service
    # No leftover temp files from the atomic write.
    assert [p.name for p in tmp_path.iterdir()] == ["c.yaml"]


def test_notifications_default_disabled():
    config = AppConfig()
    assert config.config.notifications.enabled is False
    assert config.config.notifications.provider is None


def test_notifications_require_provider_when_enabled():
    with pytest.raises(ValidationError):
        AppConfig(config={"notifications": {"enabled": True}})


def test_notifications_default_thresholds():
    config = AppConfig()
    n = config.config.notifications
    # Warn on the 2nd successive failure (one transient failure self-heals),
    # escalate on the 5th.
    assert n.warning_threshold == 2
    assert n.critical_threshold == 5
    assert (n.warning_priority, n.critical_priority) == ("P3", "P2")


def test_notifications_reject_critical_below_warning():
    with pytest.raises(ValidationError):
        AppConfig(
            config={"notifications": {"warning_threshold": 3, "critical_threshold": 2}}
        )


def test_notifications_reject_invalid_priority():
    with pytest.raises(ValidationError):
        AppConfig(config={"notifications": {"warning_priority": "P9"}})


def test_notifications_reject_unknown_provider():
    with pytest.raises(ValidationError):
        AppConfig(
            config={
                "notifications": {
                    "enabled": True,
                    "provider": {"type": "pagerduty", "api_key": "x"},
                }
            }
        )


def test_redaction_masks_provider_secret():
    config = AppConfig(
        repositories={"repositories": [{"name": "default", "dir": "/b"}]},
        config={
            "notifications": {
                "enabled": True,
                "provider": {
                    "type": "jira_service_management",
                    "api_key": "supersecret",
                },
            },
        },
    )
    data = redacted_dict(config)
    assert data["config"]["notifications"]["provider"]["api_key"] == "***"
    # a non-secret field survives redaction
    assert (
        data["config"]["notifications"]["provider"]["type"] == "jira_service_management"
    )
    assert data["repositories"]["repositories"][0]["dir"] == "/b"


def test_redaction_without_provider_is_noop():
    data = redacted_dict(AppConfig())
    assert data["config"]["notifications"]["provider"] is None


def test_secret_field_paths_walks_declared_tree():
    from nc_backup.config import CoreConfig, secret_field_paths

    # Declared paths, irrespective of values: an unset provider still counts,
    # so a reveal of a declared-but-unset field can 404 instead of 400.
    assert secret_field_paths(CoreConfig) == ["notifications.provider.api_key"]
    assert secret_field_paths(CoreConfig()) == ["notifications.provider.api_key"]


def test_schema_secret_marks_match_secret_field_paths():
    from nc_backup.config import CoreConfig, secret_field_paths

    # The UI learns secret-ness from `secret: true` in the JSON schema; the
    # backend from `secret_fields`. Pin the two declarations together.
    schema = CoreConfig.model_json_schema()

    def marked(node, prefix="", defs=None):
        defs = defs if defs is not None else schema.get("$defs", {})
        if "$ref" in node:
            node = defs[node["$ref"].split("/")[-1]]
        found = set()
        for key, sub in (node.get("properties") or {}).items():
            path = f"{prefix}{key}"
            candidates = [sub, *sub.get("anyOf", [])]
            for c in candidates:
                if c.get("secret") is True:
                    found.add(path)
                if "$ref" in c or c.get("properties"):
                    found |= marked(c, f"{path}.", defs)
        return found

    assert marked(schema) == set(secret_field_paths(CoreConfig))


def test_byte_fields_carry_the_bytes_unit_hint():
    """The SPA renders {"unit": "bytes"} fields as a size input ("2GB") instead
    of a ten-digit number spinner, so the hint has to reach the schema."""
    from nc_backup.config import CoreConfig

    node = CoreConfig.model_json_schema()["$defs"]["SystemConfig"]["properties"][
        "metrics_max_bytes"
    ]
    assert node["unit"] == "bytes"
    assert node["type"] == "integer" and node["minimum"] == 0


# ---- service config files (api + gateway) -----------------------------------


def test_api_config_roundtrip(tmp_path):
    import yaml

    p = tmp_path / "api.yaml"
    service = ApiServiceConfig.model_validate(
        {
            "tls": {"server_names": ["s.example"]},
            "backup_server": {
                "repositories": {"repositories": [{"name": "default", "dir": "/b"}]},
                "config": {"api": {"port": 9443}},
            },
        }
    )
    p.write_text(yaml.safe_dump(service.model_dump(mode="json")))
    got = load_api_config(p)
    assert got.backup_server.config.api.port == 9443
    assert got.tls.server_names == ["s.example"]


def test_gateway_config_roundtrip(tmp_path):
    import yaml

    p = tmp_path / "gateway.yaml"
    service = GatewayServiceConfig.model_validate(
        {
            "tls": {"server_names": ["s.example"]},
            "gateway": {
                "auth": {
                    "mode": "local",
                    "local": {"users": [{"username": "a", "password": "p"}]},
                },
                "servers": [{"id": "local", "label": "L", "url": "https://x"}],
            },
        }
    )
    p.write_text(yaml.safe_dump(service.model_dump(mode="json")))
    got = load_gateway_config(p)
    assert got.tls.server_names == ["s.example"]
    assert got.gateway.servers[0].id == "local"


def test_api_config_rejects_gateway_section(tmp_path):
    # Each file holds only its own service section (extra="forbid").
    import yaml

    p = tmp_path / "api.yaml"
    p.write_text(yaml.safe_dump({"gateway": {}}))
    with pytest.raises(ValidationError):
        load_api_config(p)


def test_save_service_section_preserves_tls(tmp_path):
    from nc_backup.config import BackupServerConfig, save_service_section
    import yaml

    p = tmp_path / "api.yaml"
    p.write_text(
        yaml.safe_dump(
            ApiServiceConfig.model_validate(
                {
                    "tls": {"server_names": ["s.example"]},
                    "backup_server": {
                        "repositories": {
                            "repositories": [{"name": "default", "dir": "/old"}]
                        }
                    },
                }
            ).model_dump(mode="json")
        )
    )
    # A backup-API edit must not clobber the co-resident tls section.
    save_service_section(
        p,
        "backup_server",
        BackupServerConfig(
            repositories={"repositories": [{"name": "default", "dir": "/new"}]}
        ).model_dump(mode="json"),
    )
    got = load_api_config(p)
    assert str(got.backup_server.repositories.default_repo().dir) == "/new"
    assert got.tls.server_names == ["s.example"]


def test_load_api_config_initialize_writes_default(tmp_path):
    p = tmp_path / "api.yaml"
    # No file, plain read → defaults, no file created.
    assert not p.exists()
    load_api_config(p)
    assert not p.exists()

    # initialize=True → a default config file is written.
    svc = load_api_config(p, initialize=True)
    assert p.exists()
    assert svc.backup_server.config.api.port == 8443  # defaults populated


_OIDC = {
    "issuer": "https://idp.example",
    "client_id": "c",
    "client_secret": "x",
    "redirect_base": "https://ui.example",
}


@pytest.mark.parametrize("mode", ["local", "oauth"])  # oauth: break-glass users
def test_load_gateway_config_initialize_hardens_gateway(tmp_path, mode):
    import yaml
    from nc_backup.auth import passwords

    p = tmp_path / "gateway.yaml"
    p.write_text(
        yaml.safe_dump(
            GatewayServiceConfig.model_validate(
                {
                    "gateway": {
                        "auth": {
                            "mode": mode,
                            "local": {
                                "users": [{"username": "a", "password": "changeme"}]
                            },
                            "oauth": _OIDC if mode == "oauth" else None,
                        }
                    },
                }
            ).model_dump(mode="json")
        )
    )
    svc = load_gateway_config(
        p, initialize=True
    )  # hashes pw + generates secret, persists
    assert passwords.is_hashed(svc.gateway.auth.local.users[0].password)
    assert svc.gateway.session_secret
    # persisted to disk (a plain reload sees the hashed password)
    assert passwords.is_hashed(
        load_gateway_config(p).gateway.auth.local.users[0].password
    )


def test_redaction_covers_gateway_secrets():
    # Generic: every model's secret_fields is honored, wherever it nests.
    service = GatewayServiceConfig(
        gateway={
            "session_secret": "top-secret",
            "auth": {
                "mode": "local",
                "local": {"users": [{"username": "admin", "password": "pw"}]},
            },
        }
    )
    data = redacted_dict(service)
    assert data["gateway"]["session_secret"] == "***"
    user = data["gateway"]["auth"]["local"]["users"][0]
    assert user["password"] == "***"
    assert user["username"] == "admin"


def test_local_auth_requires_at_least_one_user():
    with pytest.raises(ValidationError, match="at least one user"):
        GatewayServiceConfig(
            gateway={"auth": {"mode": "local", "local": {"users": []}}}
        )


def test_local_auth_rejects_duplicate_usernames():
    with pytest.raises(ValidationError, match="duplicate username"):
        GatewayServiceConfig(
            gateway={
                "auth": {
                    "mode": "local",
                    "local": {
                        "users": [
                            {"username": "a", "password": "x"},
                            {"username": "a", "password": "y"},
                        ]
                    },
                }
            }
        )


def test_local_user_role_defaults_to_viewer():
    svc = GatewayServiceConfig(
        gateway={
            "auth": {
                "mode": "local",
                "local": {"users": [{"username": "a", "password": "x"}]},
            }
        }
    )
    assert svc.gateway.auth.local.users[0].role == "viewer"


def test_auth_mode_defaults_to_local():
    # An absent auth block must not fall back to no-auth (fail closed).
    svc = GatewayServiceConfig(gateway={})
    assert svc.gateway.auth.mode is AuthMode.LOCAL
    assert svc.gateway.auth.local is None  # no users → every login rejected


# ---- fixed paths: removed keys fail loudly, NC_BACKUP_ROOT moves the tree ---


@pytest.mark.parametrize(
    "data, key",
    [
        ({"tls": {"cert": "/x"}}, "tls.cert"),
        ({"tls": {"key": "/x"}}, "tls.key"),
        ({"tls": {"cacert": "/x"}}, "tls.cacert"),
        (
            {"backup_server": {"config": {"system": {"pki": "/x"}}}},
            "system.pki",
        ),
        (
            {"backup_server": {"config": {"system": {"qemu_ssh": "/x"}}}},
            "system.qemu_ssh",
        ),
        (
            {"backup_server": {"config": {"system": {"qemu_tls": "/x"}}}},
            "system.qemu_tls",
        ),
        (
            {"backup_server": {"config": {"system": {"state_dir": "/x"}}}},
            "system.state_dir",
        ),
    ],
)
def test_api_config_with_a_removed_path_key_names_it(data, key):
    with pytest.raises(ValidationError, match=key.replace(".", r"\.")):
        ApiServiceConfig.model_validate(data)


@pytest.mark.parametrize(
    "data, key",
    [
        ({"gateway": {"state_dir": "/x"}}, "gateway.state_dir"),
        ({"gateway": {"mtls_dir": "/x"}}, "gateway.mtls_dir"),
        (
            {
                "gateway": {
                    "servers": [
                        {"id": "a", "label": "A", "url": "https://x", "cert": "/c"}
                    ]
                }
            },
            r"servers\[\].cert",
        ),
    ],
)
def test_gateway_config_with_a_removed_path_key_names_it(data, key):
    with pytest.raises(ValidationError, match=key.replace(".", r"\.")):
        GatewayServiceConfig.model_validate(data)


def test_nc_backup_root_moves_the_whole_tree(tmp_path, monkeypatch):
    """One env var relocates every service-owned path, read at call time."""
    from nc_backup import config

    monkeypatch.setenv("NC_BACKUP_ROOT", str(tmp_path / "moved"))
    root = tmp_path / "moved"
    assert config.root() == root
    assert config.api_config_path() == root / "api" / "config.yaml"
    assert config.gateway_config_path() == root / "gateway" / "config.yaml"
    assert config.server_cert() == root / "tls" / "server.pem"
    assert config.server_key() == root / "tls" / "server.key"
    assert config.ca_cert() == root / "tls" / "cacert.pem"
    assert config.pki_dir() == root / "api" / "pki"
    assert config.client_ca_cert() == root / "api" / "pki" / "cacert.pem"
    assert config.qemu_ssh_dir() == root / "api" / "qemu-ssh"
    assert config.qemu_tls_dir() == root / "api" / "qemu-tls"
    assert config.gateway_mtls_dir() == root / "gateway" / "mtls"
    b = config.server_bundle("hv01")
    assert b.cert == root / "gateway" / "mtls" / "hv01" / "client.pem"
    assert b.key == root / "gateway" / "mtls" / "hv01" / "client.key"
    assert b.cacert == root / "gateway" / "mtls" / "hv01" / "cacert.pem"


def test_pki_init_and_enrollment_land_under_the_root(tmp_path, monkeypatch):
    """tls init + pki init → export → enroll: everything stays inside NC_BACKUP_ROOT."""
    from nc_backup import config
    from nc_backup.cli import enroll
    from nc_backup.cli.pki import bootstrap, bootstrap_tls

    host_root = tmp_path / "host"
    monkeypatch.setenv("NC_BACKUP_ROOT", str(host_root))
    bootstrap_tls(hostname="hv01.example.com", server_names=["hv01.example.com"])
    bootstrap()
    payload = enroll.build(port=8443)

    gw_root = tmp_path / "gw"
    monkeypatch.setenv("NC_BACKUP_ROOT", str(gw_root))
    cfg = config.gateway_config_path()
    cfg.parent.mkdir(parents=True)
    entry = enroll.install(payload, cfg)

    bundle = config.server_bundle(entry.id)
    assert bundle.cert.is_relative_to(gw_root)
    assert bundle.cert.is_file() and bundle.key.is_file() and bundle.cacert.is_file()
    # nothing about the host escaped its own root; the bundled CA is the host's
    # server CA (what the gateway verifies the backend against)
    assert (host_root / "api" / "pki" / "cacert.pem").is_file()
    assert bundle.cacert.read_text() == (host_root / "tls" / "cacert.pem").read_text()
