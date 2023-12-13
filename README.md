# NC-Backup

## Backup runs
For now back ups are run every day at 00:15 from the root account. The most recent backup log is stored in /opt/ncubed/nc-backup/log/output.log

Manual backups of the whole environment can be run by executing the command:
```bash
/home/nc-admin/backup/.venv/bin/python main.py backup
```

## Backup prerequisites
1. Make sure the hypervisor is known in DNS by its FQDN
2. Run sudo `/home/nc-admin/backup/.venv/bin/python main.py register` to register the hypervisor in the known hosts file
   > The default .ssh/known_hosts file isn't used. Check the configuration file in `/opt/ncubed/nc-backup/config/config.yaml` for its location.
3. Make sure that SSH key can log in as the root user on the hypervisor
   > The default .ssh folder isn't used. Check the configuration file in `/opt/ncubed/nc-backup/config/config.yaml` for the keys location.

### Add VM to backup
In the `config.yaml` file add the vm (and if needed the hypervisor) to the list. A more complete example is available in the `config.example.yaml` file in this repository.
```yaml
- name:             # Hypervisor name
  fqdn:             # Hypervisor FQDN
  vms:              # List of VMs
  - name:             # VM name as known by the hypervisor
    type:             # Backup type: copy (for QCOW2 VMs), auto (for auto full and incremental backups)
    schedule:         # CRON backup schedule: '* * 2,15 * *' # on day 2 and 15 of the month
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
docker-virtnbdbackup \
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
docker-virtnbdbackup \
virtnbdrestore -i /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH} -o dump
```

## Verify backup
```bash
# Verify backup information, this is not the same as a test.
sudo docker run --rm \
-v /run:/run -v /var/tmp:/var/tmp \
-v /mnt/NFS/Backup:/mnt/NFS/Backup \
-v /opt/ncubed/nc-backup/config/ssh::/root/.ssh \
--hostname nc-backup \
--network host \
docker-virtnbdbackup \
virtnbdrestore -i /mnt/NFS/Backup/${HV_NAME}/${VM_NAME}/${YEAR}-${MONTH} -o verify
```
