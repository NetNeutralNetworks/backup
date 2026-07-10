import pytest
from pydantic import ValidationError

from nc_backup.config import AppConfig, load_config, redacted_dict, save_config


def test_missing_file_returns_defaults(tmp_path):
    config = load_config(tmp_path / "does-not-exist.yaml")
    assert config == AppConfig()
    assert config.api.host == "localhost"
    assert config.api.port == 8443
    assert config.api.admin_cn == "nc-backup-admin"
    assert config.api.tls.complete is False
    assert config.clusters == []


def test_parses_clusters_and_vms(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "backup:\n"
        "  dir: /data\n"
        "clusters:\n"
        "  - name: c1\n"
        "    hypervisors:\n"
        "      - name: hv1\n"
        "        fqdn: hv1.example.com\n"
        "    vms:\n"
        "      - uuid: u-1\n"
        "        type: copy\n"
        "        schedule: '0 0 * * *'\n"
    )
    config = load_config(path)
    assert str(config.backup.dir) == "/data"
    vm = config.clusters[0].vms[0]
    assert vm.uuid == "u-1"
    assert vm.type == "copy"
    assert config.clusters[0].hypervisors[0].uri == "qemu+ssh://root@{fqdn}/system"


def test_invalid_unknown_key_raises(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text("nonsense_key: 1\n")
    with pytest.raises(ValidationError):
        load_config(path)


def test_invalid_vm_type_raises(tmp_path):
    path = tmp_path / "c.yaml"
    path.write_text(
        "clusters:\n  - name: c1\n    vms:\n      - uuid: u\n        type: bogus\n"
    )
    with pytest.raises(ValidationError):
        load_config(path)


def test_per_vm_retention_override():
    config = AppConfig(
        backup={"retention": {"count": 6, "unit": "months"}},
        clusters=[
            {
                "name": "c1",
                "vms": [
                    {
                        "uuid": "keeps-longer",
                        "retention": {"count": 12, "unit": "rotations"},
                    },
                    {"uuid": "uses-global"},
                ],
            }
        ],
    )
    vms = {vm.uuid: vm for vm in config.clusters[0].vms}
    override = config.retention_for(vms["keeps-longer"])
    assert (override.count, override.unit) == (12, "rotations")  # per-VM override
    glob = config.retention_for(vms["uses-global"])
    assert (glob.count, glob.unit) == (6, "months")  # falls back to global


def test_retention_none_means_forever():
    config = AppConfig(clusters=[{"name": "c1", "vms": [{"uuid": "u"}]}])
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
                "vms": [{"uuid": "u", "raw": True, "disks": ["vda", "vdb"]}],
            }
        ]
    )
    vm = cfg.clusters[0].vms[0]
    assert vm.raw is True
    assert vm.disks == ["vda", "vdb"]


def test_vm_disk_defaults():
    vm = AppConfig(clusters=[{"name": "c1", "vms": [{"uuid": "u"}]}]).clusters[0].vms[0]
    assert vm.raw is False and vm.disks == []


def test_schedule_valid_dom_only_ok():
    AppConfig(
        clusters=[{"name": "c1", "vms": [{"uuid": "u", "schedule": "* * 2,15 * *"}]}]
    )


def test_schedule_rejects_both_dom_and_dow():
    with pytest.raises(
        ValidationError
    ):  # ambiguous across scheduler (AND) vs rotation (OR)
        AppConfig(
            clusters=[{"name": "c1", "vms": [{"uuid": "u", "schedule": "0 0 1 * 1"}]}]
        )


def test_invalid_cron_rejected():
    with pytest.raises(ValidationError):
        AppConfig(
            clusters=[{"name": "c1", "vms": [{"uuid": "u", "schedule": "not a cron"}]}]
        )


def test_scheduler_config_defaults():
    assert AppConfig().scheduler.misfire_grace_time == 3600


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
                {"name": "c1", "vms": [{"uuid": "u"}]},
                {"name": "c2", "vms": [{"uuid": "u"}]},
            ]
        )


def test_save_load_roundtrip(tmp_path):
    path = tmp_path / "c.yaml"
    config = AppConfig(
        backup={"dir": "/data"},
        notifications={
            "enabled": True,
            "provider": {"type": "jira_service_management", "api_key": "secret"},
        },
        clusters=[{"name": "c1", "vms": [{"uuid": "u-1"}]}],
    )
    save_config(config, path)
    assert load_config(path) == config
    # No leftover temp files from the atomic write.
    assert [p.name for p in tmp_path.iterdir()] == ["c.yaml"]


def test_notifications_default_disabled():
    config = AppConfig()
    assert config.notifications.enabled is False
    assert config.notifications.provider is None


def test_notifications_require_provider_when_enabled():
    with pytest.raises(ValidationError):
        AppConfig(notifications={"enabled": True})


def test_notifications_reject_unknown_provider():
    with pytest.raises(ValidationError):
        AppConfig(
            notifications={
                "enabled": True,
                "provider": {"type": "pagerduty", "api_key": "x"},
            }
        )


def test_redaction_masks_provider_secret():
    config = AppConfig(
        backup={"dir": "/b"},
        notifications={
            "enabled": True,
            "provider": {
                "type": "jira_service_management",
                "api_key": "supersecret",
                "heartbeat_name": "hb",
            },
        },
    )
    data = redacted_dict(config)
    assert data["notifications"]["provider"]["api_key"] == "***"
    assert data["notifications"]["provider"]["heartbeat_name"] == "hb"  # not a secret
    assert data["backup"]["dir"] == "/b"


def test_redaction_without_provider_is_noop():
    data = redacted_dict(AppConfig())
    assert data["notifications"]["provider"] is None
