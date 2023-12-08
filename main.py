import concurrent.futures
import datetime
import multiprocessing
import platform
import subprocess
from typing import Any

import requests
import yaml

with open("list.yml", "r", encoding="utf-8") as f:
    input_data = yaml.safe_load(f)

hostname = platform.node()
date: datetime.datetime = datetime.datetime.utcnow()
year: int = date.year
month: int = date.month
port = 20000


def exec_backup(data: dict[str, Any]) -> tuple[str, str, int, str]:
    """
    Starts a command in a subprocess
    """
    command = f"""
docker run --rm \
    -v /run:/run -v /var/tmp:/var/tmp \
    -v /mnt/NFS/Backup:/mnt/NFS/Backup \
    -v /home/nc-admin/.ssh:/root/.ssh \
    --hostname {hostname} \
    docker-virtnbdbackup \
virtnbdbackup --uri qemu+ssh://root@{data['host_ip']}/system \
    --compress -l {data['backup_type']} \
    --nocolor \
    --nbd-ip {data['host_ip']} \
    --nbd-port {data['nbd_port']} \
    --domain {data['name']} \
    --output /mnt/NFS/Backup/{data['host_name']}/{data['name']}/{year}-{month}
"""

    print(f"Starting backup of host '{data['host_name']}' vm/domain '{data['name']}'")
    run = subprocess.run(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=True,
        check=False,
    )

    return data["host_name"], data["name"], run.returncode, run.stdout.decode()


def send_opsgenie_heartbeat():
    """
    Performs a heartbeat API call to OpsGenie
    """
    req = requests.get(
        f"https://api.eu.opsgenie.com/v2/heartbeats/{input_data['heartbeat_name']}/ping",
        headers={"Authorization": f"GenieKey {input_data['heartbeat_key']}"},
        verify=True,
    )
    if not req.ok:
        print("HEARTBEAT FAILED")
        return

    print("HEARTBEAT SUCCEEDED")


vm_list: list[dict[str, Any]] = []

for i in input_data["hosts"]:
    for j in i.get("vms", {}):
        # If a VM cannot be incrementally backed up, back it up twice a month with a copy.
        # if j.get("type") == "copy" and not date.day in [1, 15]:
        #     continue
        port = port + 1
        vm_data = {
            "host_name": i.get("name"),
            "host_ip": i.get("ip_address"),
            "name": j.get("name"),
            "backup_type": j.get("type"),
            "nbd_port": port,
        }

        vm_list.append(vm_data)

# Run as many parallel backups as there are CPU cores availbale
with concurrent.futures.ThreadPoolExecutor(
    max_workers=multiprocessing.cpu_count()
) as executor:
    futures: list[concurrent.futures.Future[Any]] = []
    for vm_data in vm_list:
        futures.append(executor.submit(exec_backup, data=vm_data))
    for future in concurrent.futures.as_completed(futures):
        host, vm, rc, log = future.result()
        print(host, vm, rc)
        print(log)

send_opsgenie_heartbeat()
