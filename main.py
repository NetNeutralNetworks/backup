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
import shutil
import subprocess
import sys
from typing import Any

import requests
import yaml
from croniter import croniter

hostname = platform.node()
try:
    date: datetime.datetime = datetime.datetime.now(datetime.UTC)
except Exception:
    # This is deprecated.
    date = datetime.datetime.now(datetime.timezone.utc)
year: int = date.year
month: int = date.month
day: int = date.day


def get_vm_backup_rotation(cron_expression: str) -> str:
    """
    Return the first date of the current rotation. This is used to create the folder.
    The format equates to 20011231_220403
    """
    # inclusive=True allows returning the current datetime if it matches the cron.
    # Sadly this isn't available in Ubuntu 24.04's version of python3-croniter
    iter: croniter[datetime.datetime] = croniter(
        cron_expression, date, ret_type=datetime.datetime
    )
    prev_run: datetime.datetime = iter.get_prev()

    safe_prev_run: str = prev_run.strftime("%Y%m%d_%H%M%S")

    return safe_prev_run


def get_vm_backup_list(hosts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Find all VMs that should be backed up and return their relevant information.
    """
    vm_list: list[dict[str, Any]] = []
    for host in hosts:
        # For each host, start at nbd port 20000
        nbd_port = 20000
        for vm in host.get("vms", []):
            if not vm.get("schedule"):
                print(
                    f"Host {host.get('name')} vm/domain {vm.get('name')} skipped: there is no schedule."
                )
                continue
            if (schedule := vm.get("schedule")) and not croniter.match(schedule, date):
                print(
                    f"Host {host.get('name')} vm/domain {vm.get('name')} skipped: the schedule doesn't match current time."
                )
                continue

            nbd_port = nbd_port + 1
            nbd_ip = host.get("nbd_ip")
            if not nbd_ip:
                nbd_ip = host.get("fqdn")

            rotation = vm.get("rotation")
            if not rotation:
                rotation = "0 0 1 * *"

            vm_data: dict[str, Any] = {
                "host_name": host.get("name"),
                "host_fqdn": host.get("fqdn"),
                "host_nbd_ip": nbd_ip,
                "host_nbd_port": nbd_port,
                "vm_name": vm.get("name"),
                "vm_backup_type": vm.get("type"),
                "compression": vm.get("compression", False),
                "rotation": rotation,
            }

            vm_list.append(vm_data)

    return vm_list


def execute_vm_backup(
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
        rotation_date: str = get_vm_backup_rotation(data["rotation"])
    else:
        rotation_date = f"{year}{month}{day}"

    command: str = ""
    local_install = shutil.which("virtnbdbackup")

    # not installed locally, switching to docker
    if local_install is None:
        command = f"""\
docker run --rm \
    -v /run:/run -v /var/tmp:/var/tmp \
    -v {backup_dir}:{backup_dir} \
    -v {ssh_dir}:/root/.ssh \
    --network host \
    --hostname {hostname} \
    ghcr.io/abbbi/virtnbdbackup \
"""

    command += f"""\
virtnbdbackup --uri qemu+ssh://root@{host}/system \
    --nocolor \
    --level {data["vm_backup_type"]} \
    --nbd-ip {data["host_nbd_ip"]} \
    --nbd-port {data["host_nbd_port"]} \
    --domain {data["vm_name"]} \
    --output {backup_dir}/{data["host_name"]}/{data["vm_name"]}/{rotation_date} \
    --checkpointdir {backup_dir}/checkpoints/{data["vm_name"]}/ \
"""

    if data["compression"]:
        command += "    --compress=8"
    if not local_install:
        command += "    --start-domain"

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


def dispatch_vm_backups(
    backup_dir: pathlib.Path,
    ssh_dir: pathlib.Path,
    vm_list: list[dict[str, Any]],
    max_workers: int = multiprocessing.cpu_count(),
) -> list[tuple[str, str, int]]:
    """
    Dispatch the VM backups to execute concurrently.
    """

    print(f"Running backup on {max_workers} cores")

    failed_backups: list[tuple[str, str, int]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures: list[concurrent.futures.Future[Any]] = []
        for vm_data in vm_list:
            futures.append(
                executor.submit(
                    execute_vm_backup,
                    backup_dir=backup_dir,
                    ssh_dir=ssh_dir,
                    data=vm_data,
                )
            )
        for future in concurrent.futures.as_completed(futures):
            host, vm, rc, log = future.result()
            print(host, vm, rc)
            if rc != 0:
                failed_backups.append((host, vm, rc))
                print(log)

    return failed_backups


def send_opsgenie_failed_backups(
    config: dict[str, Any], failed_backups: list[tuple[str, str, int]]
):
    """
    Sends alerts to OpsGenie on failed backups
    """
    if not config.get("alert_key"):
        print("ALERT NOT CONFIGURED")
        return

    failed_backups_str = "\n".join([f"{x[0]} {x[1]}" for x in failed_backups])

    url = "https://api.opsgenie.com/v2/alerts"
    headers = {"Authorization": f"GenieKey {config['alert_key']}"}
    data = {
        "message": "C0000: Backups failed for specific VM(s)",
        "description": f"Backups failed for the following VM(s):\n{failed_backups_str}",
        "priority": "P3",
    }

    req = requests.post(url=url, headers=headers, json=data, verify=True, timeout=10)

    if not req.ok:
        print("ALERT FAILED")
        return

    print("ALERT SUCCEEDED")


def send_opsgenie_heartbeat(config: dict[str, Any]) -> None:
    """
    Performs a heartbeat API call to OpsGenie
    """
    if not config.get("heartbeat_name") or not config.get("heartbeat_key"):
        print("HEARTBEAT NOT CONFIGURED")
        return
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


def cleanup(args: argparse.Namespace) -> None:
    """
    Removes backups older than the configured retention time.
    """
    backup_dir: pathlib.Path = args.config["backup_dir"]
    hosts = [x["name"] for x in args.config["hosts"]]

    if not args.config.get("retention"):
        print("No retention set, aborting cleanup.")
        return

    cleanup_date: datetime.datetime = date - datetime.timedelta(
        days=args.config["retention"] * 31
    )

    for host in hosts:
        host_backup_dir = backup_dir.joinpath(host)
        vm_backup_dirs = [i for i in host_backup_dir.glob("*/*") if i.is_dir()]
        for vm_backup_dir in vm_backup_dirs:
            modified_time = vm_backup_dir.stat().st_mtime
            modified_date = datetime.datetime.fromtimestamp(modified_time)
            modified_date = modified_date.replace(tzinfo=datetime.timezone.utc)
            if modified_date < cleanup_date:
                if args.delete:
                    print(f"Removing: {vm_backup_dir}, {modified_date}")
                    shutil.rmtree(vm_backup_dir)
                else:
                    print(f"List: {vm_backup_dir}, {modified_date}")


def backup(args: argparse.Namespace) -> None:
    """
    Starts the backup process.
    """

    vm_list = get_vm_backup_list(args.config["hosts"])

    random.shuffle(vm_list)

    # Run as many parallel backups as there are CPU cores availbale
    backup_params: dict[str, Any] = {
        "backup_dir": args.config["backup_dir"],
        "ssh_dir": args.config["ssh_dir"],
        "vm_list": vm_list,
    }
    if args.config.get("max_workers"):
        backup_params["max_workers"] = args.config["max_workers"]

    failed_backups = dispatch_vm_backups(**backup_params)

    if failed_backups:
        send_opsgenie_failed_backups(args.config, failed_backups)

    send_opsgenie_heartbeat(args.config)


def register(args: argparse.Namespace) -> None:
    """
    Adds the host keys of hypervisors to the known hosts file.
    """

    ssh_dir: pathlib.Path = args.config["ssh_dir"]

    known_hosts: pathlib.Path = ssh_dir / "known_hosts"
    known_hosts.touch(600, exist_ok=True)

    if not os.access(known_hosts, os.W_OK):
        print("Cannot write to file containing hosts, sudo required?")
        sys.exit(1)

    for host in args.config["hosts"]:
        fqdn = host.get("fqdn", "")
        if not fqdn:
            continue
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


def main() -> None:
    """
    Start the backup process
    """
    # Define a parent parser with shared arguments
    shared_parser = argparse.ArgumentParser(add_help=False)
    shared_parser.add_argument(
        "--config-file",
        action="store",
        type=pathlib.Path,
        default=pathlib.Path("/etc/ncubed/backup/config.yaml"),
        help="Configuration file path",
    )

    parser = argparse.ArgumentParser(
        prog="nc-backup", description="Manages and schedules virtnbdbackups."
    )
    subparsers = parser.add_subparsers()

    # Backup commands
    parser_backup = subparsers.add_parser(
        name="backup", help="Runs backups.", parents=[shared_parser]
    )
    parser_backup.set_defaults(func=backup)

    # Register host ssh keys commands
    parser_register = subparsers.add_parser(
        name="register", help="Runs registers.", parents=[shared_parser]
    )
    parser_register.set_defaults(func=register)

    # Clean backups
    parser_cleanup = subparsers.add_parser(
        name="cleanup",
        help="Shows old backups passed retention period.",
        parents=[shared_parser],
    )
    parser_cleanup.add_argument(
        "--delete",
        action="store_true",
        help="Delete old files instead of just listing them.",
    )
    parser_cleanup.set_defaults(func=cleanup)

    args: argparse.Namespace = parser.parse_args()

    config_file: pathlib.Path = args.config_file
    if not config_file.exists():
        print(f"Configuration file not found at '{config_file}'. Exiting.")
        sys.exit(1)

    with open(config_file, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)

    if not config.get("backup_dir"):
        print("Back-up directory is not configured. Exiting.")
        sys.exit(1)

    backup_dir = config["backup_dir"] = pathlib.Path(config["backup_dir"])
    if not backup_dir.exists():
        print(f"Back-up directory '{backup_dir}' doesn't exist. Exiting.")
        sys.exit(1)

    if not config.get("ssh_dir"):
        config["ssh_dir"] = pathlib.Path("/root/.ssh/")
    else:
        config["ssh_dir"] = pathlib.Path(config.get("ssh_dir"))

    args.config = config
    args.func(args)


if __name__ == "__main__":
    main()
