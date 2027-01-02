# Ansible Home Lab Automation

Ansible playbooks for home lab backup, verification, restore, health monitoring, updates,
maintenance, deployment, and provisioning — orchestrated via
[Semaphore](https://semaphoreui.com/), logged to MariaDB, alerted via Discord, and visualized in Grafana.

> **Note:** This project was built for my own home lab. I've made it as portable as possible —
> deployment-specific values live in vault-encrypted vars files, and playbooks are
> platform-conditional — but it reflects the needs and topology of one particular setup. Use it
> as a working reference, adapt what fits, and skip what doesn't.

## What it does

| Category | What it does |
|---|---|
| **Backup** | Config/appdata archives and database dumps, with offline rsync to NAS and offsite sync to B2 |
| **Verify** | Restores each database to a temp instance and validates config archives |
| **Restore** | Safety-gated database and appdata restore with pre-restore snapshots |
| **Rollback** | Revert Docker containers to previous image versions |
| **Health** | 45 scheduled checks — disk, memory, CPU, Docker, SSL, ZFS, BTRFS, SMART, NTP, DNS, plus platform-specific |
| **Updates** | OS package and Docker container updates with version tracking |
| **Maintenance** | Docker pruning, cache clearing, Semaphore cleanup, service restarts |
| **Deploy** | Docker stacks from Git — `.env` templating, compose validation, dependency-ordered start |
| **Build** | Provision Ubuntu VMs on Proxmox — cloud-init, Docker, SSH hardening, UFW |
| **DR** | Full disaster recovery rebuild + end-to-end restore testing on disposable VMs |

Every run logs a structured record to MariaDB. The included Grafana dashboard shows backup
history, version status, stale detection, health trends, and maintenance logs.

## Quick start

```bash
# 1. Clone and install dependencies
git clone <this-repo> && cd homelab-ops
pip install -r requirements.txt
ansible-galaxy collection install -r galaxy-requirements.yaml -p ~/.ansible/collections   # exact pins, as Semaphore and CI

# 2. Set up vault
cp vars/secrets.yaml.example vars/secrets.yaml
ansible-vault encrypt vars/secrets.yaml    # set a password, then edit with your values

# 3. Create the database
mysql -u root -p < sql/init.sql

# 4. Set up inventory
# inventory.yaml builds it from vars/definitions/hosts.yaml: replace the hosts there with yours, and set the domains
# vault_vm_search_domain and vault_domain_ext in the vault
ansible-inventory -i inventory.yaml --graph --vault-password-file ~/.vault_pass

# 5. Run a backup
ansible-playbook backup_hosts.yaml \
  -i inventory.yaml \
  -e hosts_variable=docker_stacks \
  --vault-password-file ~/.vault_pass
```

Once that works, add more platforms: [Adding a New Platform](CONTRIBUTING.md#adding-a-new-platform).

## Stack

| Component | Required? | Purpose |
|---|---|---|
| **ansible-core** 2.20 (>= 2.19 required) | Yes | Automation engine. Production (Semaphore v2.20.26) and CI run 2.20.12; the playbooks rely on 2.19+ templating |
| **Python** >= 3.12 | Yes | Controller (PyMySQL, proxmoxer, jmespath). Production and CI run 3.14 |
| **MariaDB** >= 10.5 | Yes | Logging database (`ansible_logging`) |
| **Semaphore** | No | Scheduling UI — [CLI works too](#running-playbooks). Pin an exact tag (here `v2.20.26`). Its collections (`galaxy-requirements.yaml`) and Python packages (`requirements.txt`) are pinned in this repo and installed once by `maintain_ansible.yaml` into its config dir; health CHECK 39 flags drift |
| **Grafana** | No | Dashboard (data is in MariaDB regardless) |
| **Discord** | No | Notifications (silently skipped if not configured) |

## Health checks

`maintain_health.yaml` runs checks conditionally based on inventory group membership. Checks
for platforms you don't have are automatically skipped.

<!-- BEGIN AUTO-GENERATED: readme-health-checks -->
| Check | Runs on | What it checks |
|---|---|---|
| `disk_space` | All SSH hosts | Filesystem usage (warning/critical thresholds) |
| `memory` | All SSH hosts | RAM usage percentage |
| `cpu_load` | All SSH hosts | 5-minute load average vs. vCPU count |
| `journal_errors` | All SSH hosts | Systemd journal errors since last check (as root; `not applicable` on unRAID) |
| `oom_kills` | All SSH hosts | Kernel OOM kills since last check, system and memory-cgroup (journal, as root; `not applicable` on unRAID) |
| `docker_health` | All SSH hosts | Containers that should run but don't (missing, exited, created, restarting, paused, dead), worked out from what the host was deployed with, plus unhealthy ones; skipped during a docker maintenance window. See [Container alerts](../infrastructure/monitoring.md#container-alerts) |
| `smart_health` | All SSH hosts | SMART health per disk, judged on smartctl's exit bitmask (auto-installs `smartmontools`) |
| `ssl_cert` | All SSH hosts | Let's Encrypt certificate expiry |
| `zfs_pool` | All SSH hosts | ZFS health per pool plus `zpool status -x` (skips if no ZFS) |
| `btrfs_health` | All SSH hosts | BTRFS device error counters per mount (skips if no BTRFS) |
| `ups` | All SSH hosts | The UPS service answers, the UPS is on mains power and its battery is good (unRAID only) |
| `ntp_sync` | All SSH hosts | Time synchronization status |
| `dns_resolution` | All SSH hosts | DNS resolver working |
| `opt_orphan_entries` | `[docker_stacks]` only | Unexpected files/directories in `/opt` |
| `reboot_required` | All SSH hosts | A reboot is pending (Ubuntu and Proxmox hosts only); on a cluster node also when Ceph still runs the version from before its update |
| `hardware_resilience` | Bare-metal hosts | Bare-metal hosts only (detected): hardware watchdog active and crash capture (pstore, lockup panics) in place; `not applicable` on VMs, `report only` on unRAID. See [Hardware resilience](#hardware_resilience-crash_records) |
| `crash_records` | Bare-metal hosts | Bare-metal hosts only: a saved kernel crash record (pstore), a watchdog reset, or an unclean boot (journal ends without a shutdown: a hard freeze or power loss) that is not yet acknowledged |
| `db_backup_coverage` | All SSH hosts | Docker hosts only: every live MariaDB/Postgres database is listed in a backup config. Warns `<container>: <db> (no backup)` or `<container>: no backup config` (see [db_backup_coverage](#db_backup_coverage)) |
| `known_hosts` | All SSH hosts | Every other same-domain SSH host (short name and FQDN) is in the ansible user's known_hosts (CHECK 30, read-only; `maintain_hosts_sync.yaml` fixes it). See [known_hosts](#known_hosts) |
| `crowdsec_bouncer_sync` | All SSH hosts | `core` only: SWAG CrowdSec bouncer LAPI stream errors since the last health run (CHECK 31), the leading sign of a bouncer whose decision cache is out of sync |
| `pia_vpn_tunnel` | All SSH hosts | Trailing `ERROR` lines in `pia_port_forward.py`'s log (CHECK 22b). Runs on every host; `not applicable` where the log is absent, so in practice liberty |
| Docker image updates | All SSH hosts | A version-pinned container has a newer release upstream (see below) |
| `pve_cluster` | `[pve]` only | Proxmox cluster quorum |
| `ceph_health` | `[pve]` only | Ceph cluster status |
| `apt_repo_health` | `[pve]` only | `pve` and `pve_standalone`: enterprise repos still active, the no-subscription repo missing, malformed or duplicate `.sources` entries (CHECK 18) |
| `unraid_array` | `[unraid]` only | Array state + disabled/missing disks |
| `pbs_datastore` | `[pbs]` only | PBS datastore accessibility |
| `semaphore_tasks` | localhost | Failed Semaphore tasks since last check. A failure whose template has succeeded since stays in the record but no longer alerts (homelab-ops #297, 2026-12-27) |
| `stale_backup` | localhost | Inventory hosts with no backup in 10+ days |
| `backup_size_anomaly` | localhost | Backups significantly smaller than 30-day average (offline NAS syncs excluded) |
| `failed_maintenance` | localhost | Failed maintenance runs since last check. Alerts only for those still open, like `semaphore_tasks` |
| `stale_maintenance` | localhost | Inventory hosts with no maintenance in 8+ days |
| `mariadb_health` | localhost | Connection count + crashed tables |
| `schedule_coverage` | localhost | Templates missing active Semaphore schedules |
| `unifi_device_health` | localhost | UniFi device status (disconnected/upgradable) via API |
| `beszel_monitoring` | localhost | Beszel hub vs the definitions: missing / orphaned / renamed systems, alerts, long-down systems, far-behind agents |
| `dozzle_agents` | localhost | Dozzle log-viewer hub vs the definitions: agents missing from / extra on the hub, agents not answering from the hub |
| `semaphore_templates` | localhost | Live Semaphore templates vs the git registry: created outside IaC, missing, or drifted |
| `runner_dependencies` | localhost | Semaphore runner collections and Python packages vs the pins in `galaxy-requirements.yaml` / `requirements.txt` (Maintain — Ansible [Health] installs them) |
| `pbs_backup_age` | localhost | Every guest a Proxmox backup job to PBS covers has a snapshot newer than its schedule allows (36 h daily, 7.5 d weekly), via the PVE API |
| `host_reachable` | Aggregated | Detects hosts unreachable during SSH checks |
<!-- END AUTO-GENERATED: readme-health-checks -->

## How the repo is built

The rules for new code. The full version, with the reasons, is on the docs site under *How the Repo Is Built*.

| Code | Goes in |
|---|---|
| How a machine should always be: packages, config files, services | a **role** in `roles/<name>/` |
| An action, a step that a second playbook needs too, or something large enough to test by itself | a **task file** in `tasks/<area>/` |
| Which hosts, the order of the steps, the alert and the log at the end | the **playbook**. With more than ten steps of its own, they move, or its header says why they stay |
| Reshaping data | a tested **Python filter** in `filter_plugins/` |
| What exists, and settings | `vars/definitions/`, `vars/configs/`, `group_vars/`; secrets in the vault |

- **Written once.** Copying a block to a second playbook means it moves to a shared file first.
- **Jobs.** Started by hand: one Semaphore job that asks for its target. On a schedule: its own job, because a good run of one
  target would hide a failed run of another. A check of a result runs at the end of the job that made it.
- **Names.** `Verb — Target [Detail]`, saying what the job really does.
- **Every run** checks its input first, can be tried in check mode, undoes a config change that fails its test, asks for the
  name of what it overwrites, and says exactly what happened.
- **A rule a script can check** gets a `scripts/check_*.py` in CI.

Not all existing code follows these rules yet; it is being brought in line.

## Running playbooks

Every playbook can be run directly with `ansible-playbook` or through Semaphore. Pass
`hosts_variable` as an extra var — this routes the playbook to the right inventory group.

```bash
ansible-playbook <playbook>.yaml \
  -i inventory.yaml \
  -e hosts_variable=<group> \
  --vault-password-file ~/.vault_pass
```

For yes/no extra vars `=yes` always works; some also take `=true`. Destructive operations require `confirm=yes`. Restores, rollbacks and DR rebuilds go further: they
name what they overwrite and repeat that name in `confirm` (`stack=proxy confirm=proxy`); a bare `confirm=yes` is refused.

### Common examples

```bash
# Instead of -i on every command (a run without an inventory fails)
export ANSIBLE_INVENTORY=inventory.yaml ANSIBLE_VAULT_PASSWORD_FILE=~/.vault_pass

# Backup Docker hosts
ansible-playbook backup_hosts.yaml -e hosts_variable=docker_stacks

# Backup databases
ansible-playbook backup_databases.yaml

# Update all Ubuntu hosts
ansible-playbook update_systems.yaml -e hosts_variable=ubuntu -e config_file=ubuntu_os

# Run health checks
ansible-playbook maintain_health.yaml

# Deploy stacks to a single role
ansible-playbook deploy_stacks.yaml -e hosts_variable=docker_stacks -e role=core

# Restore a database (safety-gated)
ansible-playbook restore_databases.yaml -e hosts_variable=db_primary_postgres -e restore_db=authentik -e confirm=authentik

# Verify backups
ansible-playbook verify_backups.yaml -e hosts_variable=databases
```

### Playbooks by category

| Category | Playbooks | Key extra vars |
|---|---|---|
| **Backup** | `backup_hosts`, `backup_databases`, `backup_offline`, `backup_offsite`, `backup_home_assistant` | `hosts_variable` |
| **Verify** | `verify_backups` | `hosts_variable` |
| **Restore** | `restore_hosts`, `restore_databases`, `restore_app`, `restore_vm` | `confirm=<name>`, `restore_app=`, `stack=`, `amp_instance_filter=`, `restore_db=`, `vm_name=`, `swap_to=` |
| **Rollback** | `rollback_docker` | `confirm=<name>`, `stack=`, `with_backup=yes` |
| **Update** | `update_systems` | `hosts_variable`, `config_file` |
| **Health** | `maintain_health` | — |
| **Maintenance** | `maintain_cleanup`, `maintain_run_history`, `maintain_pve`, `maintain_restart`, `maintain_hosts_sync` | `hosts_variable` |
| **Deploy** | `deploy_stacks`, `deploy_app_config`, `deploy_docs` | `role=`, `stack=` (`deploy_stacks`), `app=` (`deploy_app_config`) |
| **Build** | `build_ubuntu` | `vm_name=`, `vm_state=`, `amp_restore=` |
| **DR/Test** | `dr_rebuild`, `rehearse_restore`, `test_backup_restore`, `build_ubuntu` (`role=` runs its restore test) | `role=`, `vm_name=`, `confirm=<vm_name>` |
| **Setup** | `setup_ansible_user`, `setup_test_network` | One-time, platform-specific |
| **Utility** | `review_pve`, `cleanup_test_vms`, `reip_vmid` | `confirm=yes` |

See the [extra vars reference](https://homelab-docs/playbooks/extra-vars/) for the full list
and the [playbook docs](https://homelab-docs/playbooks/) for detailed per-playbook documentation.

## unRAID VM and config backup

The weekly unRAID config backup (`backup_hosts.yaml -e hosts_variable=unraid -e config_file=unraid_os`)
writes one archive per host, `backup_<host>_config_<date>.tar.gz`, holding:

- `boot/` — the whole flash drive: `config/` (super.dat, disk/network/share/docker/domain/vfio-pci
  configs, `go`, plugins incl. `dockerMan/templates-user/`, license key) and `syslinux/syslinux.cfg`
- `unraid-system/` — collected read-only by [`files/unraid/collect_unraid_system.sh`](files/unraid/collect_unraid_system.sh)
  and verified before archiving (non-empty files, XML parses, nvram/TPM file counts match the source):
  - `vms/<name>.xml` — `virsh dumpxml --inactive` per VM
  - `libvirt/etc-libvirt-qemu.tar` — raw VM XML, OVMF nvram (`nvram/*.fd`) and TPM state
    (`swtpm/tpm-states/<uuid>/`), owners and modes kept
  - `libvirt/libvirt.img` — crash-consistent fallback copy of the libvirt image
  - `hardware/` — SMBIOS UUID, `dmidecode`, `lscpu -e`, `lspci -nnk`, IOMMU groups, `virsh list --all`,
    unRAID version, disk assignments
  - `manifest.json` — each VM's UUID and whether it was running (its nvram/TPM may be seconds stale),
    plus nvram/TPM state that matches no defined VM

The archive is **not encrypted** on the Backup share or the offline NAS copy, the same as every other
archive here. Only the offsite B2 copy is encrypted (restic).

**Restoring a VM.** Define it from `vms/<name>.xml` *after* putting back its nvram file and its
`tpm-states/<uuid>/` folder (`cp -a`, keeping owners). Both are found by the VM's UUID, so the XML's
`<uuid>` must not change. Windows activation and BitLocker also depend on the TPM state and on the host
SMBIOS UUID (`hardware/system-uuid.txt`). Full steps: `unraid-system/RESTORE.txt` and the
[backup & restore runbook](https://homelab-docs/runbooks/backup-restore/).

## Configuration reference

| File | Purpose |
|---|---|
| `vars/secrets.yaml.example` | All vault keys with descriptions |
| `vars/example.yaml` | The settings of a backup and an update job, explained |
| `vars/configs/` | Settings: `apps/` (an app's own config), `jobs/` (how a job works), `records/` (what the weekly check expects) and Semaphore's job list ([which file to open](vars/configs/README.md)) |
| `group_vars/all/40_health.yaml` | Health check thresholds (all tunable, also per group/host in `group_vars/<group>.yaml` or inventory vars) |
| `group_vars/all/41_needs_attention.yaml` | What stays off the Needs Attention list on purpose, and how far back it looks |
| `group_vars/all/42_semaphore.yaml` | Semaphore's address, what its container needs, and which warnings in its runs are harmless |
| `vars/definitions/hosts.yaml` | **Every machine, defined once** (host model v2: identity, roles, settings, registrations), and which stacks run on it |
| `vars/definitions/stacks/` | **Every stack, one file each**: its settings, its containers, and what a restore of its apps needs. The same format for Compose and unRAID ([how to write one](vars/definitions/stacks/README.md)) |
| `filter_plugins/definitions.py` | Makes the lists the playbooks read (`vm_definitions`, `container_definitions` and so on) from the two rows above, at the start of every run: an edit counts by itself. See one with `python3 scripts/show_definitions.py vm_definitions core` |
| `vars/definitions/definition_views.yaml` | Derived views over the definitions (`stack_roles`, `host_roles`, `all_definitions`, Dozzle agents) and the Ledgr Node/pnpm pins, as `group_vars/all/25_views.yaml` |
| `vars/definitions/pve_cluster.yaml` | The PVE cluster outside guests and nodes (storage, vzdump jobs, datacenter options, metric servers, HA rules, firewall, SDN, Ceph pools, access by name, notification targets, the standalone node): **report only**, `maintain_pve.yaml` Play 10 lists drift |
| `group_vars/all/30_pve_platform.yaml` | Proxmox platform settings (API, template, pools, disk flags) |
| `group_vars/all/70_hardware_resilience.yaml` | Hardware watchdog drivers, crash-capture sysctls and pstore settings for bare-metal hosts (`roles/pve_node`, health CHECK 38) |
| `group_vars/all/` | Loaded for every play: the shared settings (`00_main.yaml`, `40_health.yaml`, `45_docker.yaml` and so on) plus symlinks to the secrets and the other `vars/definitions` files (numbered so a later file wins) |
| `filter_plugins/` | Data transforms as tested Python filters (`tests/filter_plugins/`), instead of long inline Jinja |
| `tasks/<area>/` | Shared task files by area (common, host, pve, vm, docker, db, backup, restore, monitoring, guacamole, health); include them by full path |
| `roles/` | Host roles |
| `inventory.yaml`, `inventory_plugins/` | The inventory and the definitions, built from `vars/definitions/hosts.yaml` and the stack files on every run: a host's `groups`, a `role_<name>` group per role, and `host_model.inventory` for groups of groups and host order |

## Documentation

Full documentation — architecture, patterns, playbook details, database schema, runbooks, and
design decisions — lives on the [docs site](https://homelab-docs/).

- [Quick Reference](docs/quick-reference.md) — all templates at a glance with their extra variables *(auto-generated)*

Key pages:

- [Playbook patterns](https://homelab-docs/architecture/playbook-patterns/) — block/rescue/always, variable loading, error handling
- [File structure](https://homelab-docs/architecture/file-structure/) — repo layout and conventions
- [Database schema](https://homelab-docs/database/schema/) — `ansible_logging` tables
- [Extra vars](https://homelab-docs/playbooks/extra-vars/) — full reference for all `-e` variables
- [Backup & restore](https://homelab-docs/runbooks/backup-restore/) — operational procedures
- [Notifications](https://homelab-docs/architecture/notifications/) — alert paths: Discord, Grafana, Beszel

## License

MIT — see [LICENSE](LICENSE)
