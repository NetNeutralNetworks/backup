#!/usr/bin/python3
import argparse
import concurrent.futures
import datetime
import ipaddress
import multiprocessing
import os
import pathlib
import platform
import random
import subprocess
import sys
from typing import Any

import requests
import yaml
from croniter import croniter

hostname = platform.node()
date: datetime.datetime = datetime.datetime.now(datetime.UTC)
year: int = date.year
month: int = date.month
day: int = date.day


def get_vms_to_backup(hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Find all VMs that should be backed up and return their relevant information.
    """
    vm_list: list[dict[str, Any]] = []
    nbd_port = 20000
    for i in hosts:
        for j in i.get("vms", {}):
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
            nbd_port = nbd_port + 1
            nbd_ip = i.get("nbd_ip")
            if not nbd_ip:
                nbd_ip = i.get("fqdn")
            vm_data: dict[str, Any] = {
                "host_name": i.get("name"),
                "host_fqdn": i.get("fqdn"),
                "host_nbd_ip": nbd_ip,
                "host_nbd_port": nbd_port,
                "vm_name": j.get("name"),
                "vm_backup_type": j.get("type"),
            }

            vm_list.append(vm_data)

    return vm_list


def _exec_backup(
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

    if data["vm_backup_type"] == "auto":
        dir_date = f"{year}-{month}"
    else:
        dir_date = f"{year}-{month}-{day}"

    command = f"""
docker run --rm \
    -v /run:/run -v /var/tmp:/var/tmp \
    -v {backup_dir}:{backup_dir} \
    -v {ssh_dir}:/root/.ssh \
    --network host \
    --hostname {hostname} \
    ghcr.io/abbbi/virtnbdbackup \
virtnbdbackup --uri qemu+ssh://root@{host}/system \
    --nocolor \
    --start-domain \
    --level {data['vm_backup_type']} \
    --nbd-ip {data['host_nbd_ip']} \
    --nbd-port {data['host_nbd_port']} \
    --domain {data['vm_name']} \
    --output {backup_dir}/{data['host_name']}/{data['vm_name']}/{dir_date} \
    --checkpointdir {backup_dir}/checkpoints/{data['vm_name']}/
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


def start_backups(
    backup_dir: pathlib.Path,
    ssh_dir: pathlib.Path,
    vm_list: list[dict[str, Any]],
    max_workers: int = multiprocessing.cpu_count(),
) -> list[tuple[str, str, int]]:
    """
    Executes the backups concurrently.
    """

    failed_backups: list[tuple[str, str, int]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures: list[concurrent.futures.Future[Any]] = []
        for vm_data in vm_list:
            futures.append(
                executor.submit(
                    _exec_backup, backup_dir=backup_dir, ssh_dir=ssh_dir, data=vm_data
                )
            )
        for future in concurrent.futures.as_completed(futures):
            host, vm, rc, log = future.result()
            print(host, vm, rc)
            if rc != 0:
                failed_backups.append((host, vm, rc))
                print(log)

    return failed_backups


def send_opsgenie_failed_backups(config: dict[str, Any], failed_backups: list[tuple[str,str,int]]):
    """
    Sends alerts to OpsGenie on failed backups
    """
    failed_backups_str = '\n'.join([f'{x[0]} {x[1]}' for x in failed_backups])

    url = "https://api.opsgenie.com/v2/alerts"
    headers = {"Authorization": f"GenieKey {config['alert_key']}"}
    data = {
        "message": "C0000: Backups failed for specific VM(s)",
        "description": f"Backups failed for the following VM(s):\n{failed_backups_str}",
        "priority": "P3"
    }

    req = requests.post(url= url, headers=headers,json=data, verify=True, timeout=10)

    if not req.ok:
        print("ALERT FAILED")
        return

    print("ALERT SUCCEEDED")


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


def clean_backup(args: argparse.Namespace):
    """
    Removes backups older than the configured retention time.
    """
    backup_dir = args.backup_dir
    hosts = [x['name'] for x in args.config["hosts"]]

    for host in hosts:
        command = rf"""
# Delete virtnbd backup files
MONTHS_AGO=$(date -d "$(date +%Y-%m-01) -{args.config["retention"]} months" +%Y-%m-%d)

find {backup_dir}/{host}/*/ \
    ! -newermt $MONTHS_AGO -print -delete
"""
        run = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=True,
            check=False,
        )

        print(run.stdout.decode())


def backup(args: argparse.Namespace):
    """
    Starts the backup process.
    """

    vm_list = get_vms_to_backup(args.config["hosts"])

    random.shuffle(vm_list)

    # Run as many parallel backups as there are CPU cores availbale
    failed_backups = start_backups(args.backup_dir, args.ssh_dir, vm_list)

    if failed_backups:
        send_opsgenie_failed_backups(args.config, failed_backups)

    send_opsgenie_heartbeat(args.config)


def register(args: argparse.Namespace):
    """ "
    Adds the host keys of hypervisors to the known hosts file.
    """

    known_hosts: pathlib.Path = args.ssh_dir.joinpath("known_hosts")
    if not os.access(known_hosts, os.W_OK):
        print("Cannot write to file containing hosts, sudo required?")
        sys.exit(1)

    for i in args.config["hosts"]:
        fqdn = i.get("fqdn", "")
        command = rf"""
# Collect the host keys from the server
HOST_KEYS=$(ssh-keyscan {fqdn} 2>/dev/null)

# If not, add each key individually
echo "$HOST_KEYS" | while read -r KEY
do
    if ! grep -qF "$KEY" "{known_hosts}"; then
        echo "$KEY" >> "{known_hosts}"
        echo "Host key "$KEY" added to {known_hosts} for {fqdn}"
    else
        echo "Host key "$KEY" already exists for {fqdn}"
    fi
done
"""
        run = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            shell=True,
            check=False,
        )

        print(run.stdout.decode())


def main():
    """
    Start the backup process
    """
    with open("/opt/ncubed/nc-backup/config/config.yaml", "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    parser = argparse.ArgumentParser(
        prog="nc-backup", description="Manages and schedules virtnbdbackups."
    )
    subparsers = parser.add_subparsers()

    # Backup commands
    parser_backup = subparsers.add_parser(name="backup", help="Runs backups.")
    parser_backup.set_defaults(func=backup)
    # Register host ssh keys commands
    parser_register = subparsers.add_parser(name="register", help="Runs registers.")
    parser_register.set_defaults(func=register)
    # Clean backups
    parser_cleanup = subparsers.add_parser(name="cleanup", help="Runs cleanups.")
    parser_cleanup.set_defaults(func=clean_backup)

    args = parser.parse_args()
    args.backup_dir = pathlib.Path(config.pop("backup_dir"))
    args.ssh_dir = pathlib.Path(config.pop("ssh_dir"))
    args.config = config
    args.func(args)


if __name__ == "__main__":
    main()
