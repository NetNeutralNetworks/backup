import concurrent.futures
import datetime
import ipaddress
import multiprocessing
import pathlib
import platform
import random
import subprocess
from typing import Any

import requests
import yaml
from croniter import croniter

hostname = platform.node()
date: datetime.datetime = datetime.datetime.utcnow()
year: int = date.year
month: int = date.month


def clean_backup(base_dir: pathlib.Path, host: str, vm: str):
    backup_dir = pathlib.Path(base_dir)
    vm_dir = backup_dir.joinpath(host, vm)
    subdirs = [x for x in vm_dir.iterdir() if x.is_dir()]
    pass


def exec_backup(
    backup_dir: pathlib.Path, ssh_dir: pathlib.Path, data: dict[str, Any]
) -> tuple[str, str, int, str]:
    """
    Starts a command in a subprocess
    """
    host: str = data["host_fqdn"]
    try:
        ipaddress.IPv6Address(host)
        host = f"[{host}]"
    except ipaddress.AddressValueError:
        pass

    command = f"""
docker run --rm \
    -v /run:/run -v /var/tmp:/var/tmp \
    -v {backup_dir}:{backup_dir} \
    -v {ssh_dir}:/root/.ssh \
    --network host \
    --hostname {hostname} \
    docker-virtnbdbackup \
virtnbdbackup --uri qemu+ssh://root@{host}/system \
    --compress \
    --nocolor \
    --level {data['vm_backup_type']} \
    --nbd-ip {data['host_fqdn']} \
    --nbd-port {data['host_nbd_port']} \
    --domain {data['vm_name']} \
    --output {backup_dir}/{data['host_name']}/{data['vm_name']}/{year}-{month}
"""

    print(
        f"Starting backup of host '{data['host_name']}' vm/domain '{data['vm_name']}'"
    )
    run = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=True,
        check=False,
    )

    return data["host_name"], data["vm_name"], run.returncode, run.stdout.decode()


def send_opsgenie_heartbeat(config: dict[str, Any]):
    """
    Performs a heartbeat API call to OpsGenie
    """
    req = requests.get(
        f"https://api.eu.opsgenie.com/v2/heartbeats/{config['heartbeat_name']}/ping",
        headers={"Authorization": f"GenieKey {config['heartbeat_key']}"},
        verify=True,
        timeout=10,
    )
    if not req.ok:
        print("HEARTBEAT FAILED")
        return

    print("HEARTBEAT SUCCEEDED")


def main():
    """
    Start the backup process
    """
    with open("list.yml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    vm_list: list[dict[str, Any]] = []
    port = 20000
    backup_dir = pathlib.Path(config["backup_dir"])
    ssh_dir = pathlib.Path(config["ssh_dir"])

    for i in config["hosts"]:
        for j in i.get("vms", {}):
            # If a VM cannot be incrementally backed up, back it up twice a month with a copy.
            if not j.get("schedule"):
                print(
                    f"Host {i.get('name')} vm/domain {j.get('name')} skipped: there is no schedule."
                )
                continue
            if (schedule := j.get("schedule")) and not croniter.match(schedule, date):
                print(
                    f"Host {i.get('name')} vm/domain {j.get('name')} skipped: the schedule doesn't match current time."
                )
                continue
            port = port + 1
            vm_data = {
                "host_name": i.get("name"),
                "host_fqdn": i.get("fqdn"),
                "host_nbd_port": port,
                "vm_name": j.get("name"),
                "vm_backup_type": j.get("type"),
            }

            vm_list.append(vm_data)

    random.shuffle(vm_list)

    # Run as many parallel backups as there are CPU cores availbale
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=multiprocessing.cpu_count()
    ) as executor:
        futures: list[concurrent.futures.Future[Any]] = []
        for vm_data in vm_list:
            futures.append(
                executor.submit(
                    exec_backup, backup_dir=backup_dir, ssh_dir=ssh_dir, data=vm_data
                )
            )
        for future in concurrent.futures.as_completed(futures):
            host, vm, rc, log = future.result()
            print(host, vm, rc)
            if rc == 0:
                clean_backup(backup_dir, host, vm)
            else:
                print(log)

    send_opsgenie_heartbeat(config)


if __name__ == "__main__":
    main()
