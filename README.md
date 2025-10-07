# NC-Backup

## Backup runs

For now back ups are run every day at 00:15 from the root account. The most recent backup log is stored in /opt/ncubed/nc-backup/log/output.log

Manual backups of the whole environment can be run by executing the command:

```bash
./main.py backup
```

## Backup prerequisites

1. Make sure the hypervisor is known in DNS by its FQDN
1. Run sudo `./main.py register` to register the hypervisor in the known hosts file
   > The default .ssh/known_hosts doesn't need to be used if using containers. Check the configuration file in `${INSTALLDIR}/config/config.yaml` for its location. If not specified, it defaults to `/root/.ssh/`
1. Make sure that SSH key can log in as the root user on the hypervisor
   > The default .ssh folder isn't used. Check the configuration file `${INSTALLDIR}/config/config.yaml` for the keys' location.
1. Pull the latest version of the container from <https://github.com/abbbi/virtnbdbackup/pkgs/container/virtnbdbackup>:

   ```bash
   docker pull ghcr.io/abbbi/virtnbdbackup
   ```

### Add VM to backup

In the `config.yaml` file add the vm (and if needed the hypervisor) to the list. A more complete example is available in the `config.example.yaml` file in this repository.

```yaml
- name:             # Hypervisor name
  fqdn:             # Hypervisor FQDN
  vms:              # List of VMs
  - name:             # VM name as known by the hypervisor
    type:             # Backup type: copy (for QCOW2 VMs), auto (for auto full and incremental backups)
    schedule:         # CRON backup schedule: '* * 2,15 * *' # on day 2 and 15 of the month
    rotation:         # CRON backup rotation schedule. '0 0 1 * *'' means every month on the first of the month, auto jobs only
```

## Restore a VM

```bash
# Restore VM to custom destination and immediately define (won't automatically start)
# Restores the whole chain up until the most recent backup. Use the --until parameter to limit to a less recent checkpoint.
sudo docker run --rm \
-v /run:/run -v /var/tmp:/var/tmp \
-v /mnt/NFS/Backup:/mnt/NFS/Backup \
-v /opt/ncubed/nc-backup/config/ssh:/root/.ssh \
--hostname nc-backup \
--network host \
ghcr.io/abbbi/virtnbdbackup \
virtnbdrestore -U qemu+ssh://root@${HV_FQDN}/system -cD -i /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH} -o /opt/ncubed/vm-disks/${SOME_DIRECTORY}/
```

## Check backup information

```bash
sudo docker run --rm \
-v /run:/run -v /var/tmp:/var/tmp \
-v /mnt/NFS/Backup:/mnt/NFS/Backup \
-v /opt/ncubed/nc-backup/config/ssh:/root/.ssh \
--hostname nc-backup \
--network host \
ghcr.io/abbbi/virtnbdbackup \
virtnbdrestore -i /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH} -o dump
```

## Verify backup

```bash
# Verify backup information, this is not the same as a test.
sudo docker run --rm \
-v /run:/run -v /var/tmp:/var/tmp \
-v /mnt/NFS/Backup:/mnt/NFS/Backup \
-v /opt/ncubed/nc-backup/config/ssh:/root/.ssh \
--hostname nc-backup \
--network host \
ghcr.io/abbbi/virtnbdbackup \
virtnbdrestore -i /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH} -o verify
```

## Mount a backup to access files

```bash
# Mounts the specified backup file or list of files (comma seperated) as a disk on /dev/nbd0.
sudo modprobe nbd
sudo docker run --rm \
-v /run:/run -v /var/tmp:/var/tmp \
-v /mnt/NFS/Backup:/mnt/NFS/Backup \
-v /opt/ncubed/nc-backup/config/ssh:/root/.ssh \
-v /dev:/dev
--hostname nc-backup \
--network host \
ghcr.io/abbbi/virtnbdbackup \
virtnbdmap -f /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH}/vda.full.data,/mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH}/vda.inc.virtnbdbackup.1.data,/mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH}/vda.inc.virtnbdbackup.2.data
```
