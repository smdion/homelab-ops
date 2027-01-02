# Stack files

One file per stack, named after it. It holds everything about the stack: what it is, its containers, its databases.

    stack:        what it is and what the whole stack shares
    containers:   the containers, by key
    apps:         what a restore needs to know: databases, data folder

Which machine runs a stack is in `../hosts.yaml` (`docker_stacks.stacks` or `unraid_host.stacks`). That also decides its
kind:

- **Compose stack** (`docker_stacks`): deployed from this file (`roles/docker_stacks`).
- **unRAID stack** (`unraid_host`): a record only. unRAID's Docker page creates and updates these containers; editing the
  file changes nothing that runs. The weekly check compares the two, the values of the settings included (by fingerprint,
  so no password leaves the machine). A password changed on the Docker page is changed in the vault too.

An edit counts from the next run on: every run joins the files again (`filter_plugins/definitions.py`). See the result
with `python3 scripts/show_definitions.py container_definitions <container>`. CI, and the run itself, fail when a container
or app is in two files, or when no machine runs a stack.

`no_stack.yaml` holds images a job runs by itself.

## Adding, moving, removing

- **New stack:** a file here (lower case, `_` and not `-`: the name is also a host group, `stack_<name>`), the name in the
  machine's list in `hosts.yaml`. A folder `stacks/<name>/` at the top of the repo is only needed for an
  override (`docker-compose.override.j2`), a test override (`docker-compose.test.j2`) or `custom-*` init files.
- **How big a stack is:** one app and its helpers. Two apps share a stack only when one does not work without the other.
  Backup, restore, update and rollback stop all of it.
- **Moving a container to another stack:** move its block to the other file and deploy. The new stack takes the container
  over (`roles/docker_stacks/tasks/take_over.yaml`), its folders stay where they are, the data in a named volume is
  copied to the name it has in the new stack, and the next deploy of the whole host clears an old stack that is empty. Then back up the new stack: a restore looks for the archive of the app's stack, and
  the older archives carry the old name.
- **New image version:** change `tag` and deploy the stack. A pinned tag is never updated by a job.

## stack:

| Field | What it is |
|---|---|
| `description` | Shown in the docs |
| `globals` | Shared settings written to `.env` (default all 7): `mem_limit`, `restart`, `tz`, `puid`, `pgid`, `umask`, `appsdir` |
| `env_extra` | Jinja added to the end of `.env`, for what depends on the host |
| `profile_from` | The setting in `hosts.yaml` whose value is the Compose profile a machine runs (`dozzle.role`), for the port check |
| `network` | External network (default `homelab`); `false` for none. On unRAID: the network its containers join |
| `compose_volumes` | Named volumes to declare |
| `default_network` | `{subnet, ip_range, gateway}` of the stack's own network. Needed when `network: false` and a container has a `static_ip`. Docker hands out addresses inside `ip_range` only, so a `static_ip` sits outside it |

## containers:

| Field | What it is |
|---|---|
| `image`, `tag` | The image. No tag is not allowed |
| `env` | Settings and secrets for the stack's `.env`, as values, `{{ variables }}` or `{{ vault_* }}`. The `.env` is one list per stack: a name used twice must have the same value |
| `compose` | The service itself, below |
| `dashboard` | Its tile on Homepage |
| `proxy` | Its web address when the labels below are not enough (several locations, headers, another upstream). `templates/swag/swag_site.conf.j2` reads every key |
| `guacamole` | Its entry in Guacamole: `name`, `group` (`SSH` or `Desktops`, `vars/configs/apps/guacamole.yaml`), `protocol` (`ssh` or `vnc`), `port`, `command`, `user_groups` (none: admins only) |
| `fetch_files` | Files the image lacks: `url` (a fixed release), `dest`, `checksum` (`sha256:<hex>`; a changed file fails the deploy) |

### compose:

Same names as in a Compose file, except:

| Field | What it is |
|---|---|
| `service_name` | Default: the key with `_` as `-` |
| `container_name` | Default: the service name |
| `image_var` | Start of the image's names in `.env` (default: the key in capitals) |
| `base` | Shared block: `base`, `baseenv` or `baseuid` (memory limit, restart, time zone, user) |
| `networks` | Default `[homelab]` |
| `static_ip`, `network_aliases` | Its fixed address and extra names on that network |
| `environment` | Use `${NAME}` for what `env:` puts in the `.env` |

`extra_hosts` belongs on the container that owns the network: one that joins another's (`network_mode: service:x`) shares
its hosts file.

### Labels

CI refuses a label that nothing reads (`scripts/check_container_catalog.py` has the list).

| Label | What it does |
|---|---|
| `homelab.backup.paths` | Folders the backup takes, separated by commas |
| `homelab.backup.exclude` | Compose: what the backup leaves out of them, as `tar` patterns separated by commas |
| `homelab.backup.keep_running` | unRAID, `"true"`: the backup never stops it |
| `homelab.update.exclude` | unRAID, `"true"`: the update skips it |
| `homelab.presence` | unRAID, `"false"`: health does not expect it to run |
| `homelab.restore.app` | The app (below) whose restore stops it |
| `homelab.restore.health_url`, `.health_status` | The address a restore asks afterwards, and the answers it accepts (default `200`) |
| `homelab.health_timeout` | Seconds a deploy or restore waits until it is healthy |
| `homelab.wait_port` | The port a deploy waits for |
| `homelab.deploy_check`, `.deploy_check_timeout` | A command run inside it after a deploy, and for how many seconds it is tried again |
| `homelab.test.skip_health`, `.skip_start` | On a test VM: not checked, or not started |
| `homelab.proxy.subdomain` | Gives it a web address |
| `homelab.proxy.port`, `.proto` | Port (default: the published one) and `http` or `https` (default `http`) |
| `homelab.proxy.auth` | Sign in with Authentik (default `true`) |
| `homelab.proxy.external` | Reachable from outside (default `true`) |
| `homelab.proxy.websocket`, `.buffering`, `.error_pages` | WebSocket headers, `off` for no buffering, own error pages |
| `homelab.proxy.aliases` | More subdomains, separated by commas |
| `homelab.proxy.complex` | `"true"`: `proxy:` has the settings |

What unRAID adds itself is not written down: `latest` for an image without a tag, autostart instead of a restart policy,
`HOST_*` and, on host or own networks, `TCP_PORT_*` / `UDP_PORT_*`. `network_mode: bridge` is Docker's default network.

## apps:

| Field | What it is |
|---|---|
| `db_config` | Its database server, a name in `../db_servers.yaml` |
| `db_names` | Its databases, for backup and restore |
| `db_host` | The server's machine. Needed when that is not the app's own |
| `appdata_dir` | Its data folder when that is not the app's name. `none`: no files, only databases; a restore then stops only `containers` and leaves the rest of the stack alone |
| `containers` | The containers a restore stops, when that is not the whole stack |
| `stack: none` | In a Compose stack: only a database, no app to deploy or restore |
