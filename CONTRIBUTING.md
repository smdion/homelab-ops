# Contributing

Guidelines for modifying or extending this project.

## Code Style

- **File extension:** `.yaml` everywhere (playbooks, vars, tasks, group_vars, requirements)
- **Shared tasks:** Reusable logic goes in `tasks/<area>/` (ansible, backup, common, config, db, docker, guacamole, health, host, media, monitoring, network, pve, restore, update, vm) — not duplicated across playbooks. Include them by their full `tasks/<area>/<name>.yaml` path. `scripts/check_task_includes.py` (CI) fails on a file left directly in `tasks/`, a bare sibling include, or a path that does not exist
- **Playbooks stay short:** more than ten steps of its own move to a role or a task file, or one header line says why they
  stay: `# More than ten steps, kept here: <reason>` (`scripts/check_playbook_steps.py`, CI)
- **One job per action:** two Semaphore jobs for the same playbook and login need a reason in `OWN_JOB`
  (`scripts/check_semaphore_templates.py`, CI); otherwise it is one job with a form
- **Roles and inventory plugins:** `roles/<name>/` for host roles with handlers, templates and
  `meta/argument_specs.yaml`; `inventory_plugins/` for the inventory built from `vars/definitions/hosts.yaml`.
  Both are in the CI rails (ruff, ansible-lint, the include check, and the task-parse check below). Shared task files
  that are not a role stay in `tasks/<area>/`. A role sets `become` on its own tasks and never counts on the play that
  includes it (`tests/static/test_role_become.py`)
- **Data transforms:** Anything beyond a short expression (loops, `namespace()`, nested `map`/`selectattr`/`combine`) goes in a Python filter in `filter_plugins/`, with pytest in `tests/filter_plugins/` (render the call site with Ansible's templar where it replaced Jinja)
- **Shell:** `/bin/sh` is dash on Debian/Ubuntu/PVE: keep `shell:` blocks POSIX, or set `executable: /bin/bash`; pipes whose failure matters need bash with `set -o pipefail`. A probe that produced nothing parseable records `check_error`, never ok
- **Dashboard state:** A job that can put an item on Needs Attention must clear it when a later run fixes it — finish maintain runs and config deploys with `tasks/common/maintenance_finish.yaml`, and clear superseded items with `tasks/common/clear_attention.yaml` (same key as the failure, so the view's "latest row per key" drops it)
- **Schedules:** Every Semaphore template needs a schedule in the registry or an exemption in its playbook header: `# Schedule: none` for the whole playbook, or `# Schedule-exempt: <part of the template name>` per template (health CHECK 28; `scripts/check_semaphore_templates.py` enforces it in CI). To pause a schedule on
  purpose, keep it in the registry with `active: false` and a `paused_reason` (CI requires the reason): the deploy keeps
  it off, CHECK 28/34 report it as paused rather than drift, and any live mismatch either way is still drift
- **Vars separation:** Deployment-specific values (URLs, paths, containers, thresholds) go in
  `vars/configs/` (`apps/`, `jobs/` or `records/`, see its [README](vars/configs/README.md)), or in `group_vars/<group>.yaml` when they belong to one kind of host; what exists (hosts, stacks, containers, apps, networks) in `vars/definitions/`. Operation metadata (names, types, descriptions) stays in play-level `vars:`
- **No hardcoded values:** Anything that would change between deployments belongs in a vars file
  or the vault
- **Hostname source:** Always `inventory_hostname`, never `ansible_fqdn` (avoids unRAID
  capitalization issues)
- **Timestamps:** Always `UTC_TIMESTAMP()` in SQL, never `NOW()`
- **DB queries:** Use `ansible.mariadb.mariadb_query` with `%s` parameterized queries, not shell
  `mariadb -e`

## Testing

### CI (every PR and push to main)

`.github/workflows/checks.yml` runs, with the tool versions pinned in `.github/requirements-ci.txt` (ansible-core and
Python match the production Semaphore image; bump them when Semaphore's change, not when Dependabot offers newer). The
tests run in three parts next to the other checks, and the final job `checks` passes only when all of them did:

1. **ruff** on the Python in `scripts/`, `files/`, `filter_plugins/`, `callback_plugins/`, `inventory_plugins/`,
   `roles/` and `tests/`
2. **pytest** `tests/`: filter plugins checked against the Jinja they replaced, task files run on localhost
   against stubs (probes, notify, backup/restore, VM lifecycle, attention feed), and the Python helpers in
   `files/` and `scripts/` with their registry, API, socket and subprocess calls faked (`check_image_updates`,
   `fast_check`, `validate_port_conflicts` on the real definitions, `beszel_sync`, `pve_cli`, ...). Never against
   live systems. A test goes in the folder for what it does: `tests/unit/` runs our Python, `tests/filter_plugins/`
   the filters, `tests/tasks/` runs task files with ansible-playbook, `tests/static/` reads the repo's own YAML and
   templates, `tests/snapshots/` compares with a recorded result
3. **shellcheck** on the shell scripts in `scripts/`, `files/` and the dev init scripts
4. every **`scripts/check_*.py`**: definitions (`check_definitions.py`: `vars/definitions/hosts.yaml` against its
   schema, the stack files in `vars/definitions/stacks/`, and everything in `vars/definitions/generated/` up to
   date: edit `hosts.yaml` or a stack file, then run
   `python3 scripts/gen_definitions.py`), monitoring hooks, the Semaphore registry and schedule exemptions,
   task include paths, VM identity rules, private IP literals, and that every `${VAR}` a stack's compose uses is defined in
   that stack's `.env` (`check_stack_env_refs.py`: put the value in the container's `env:`), and that **every task
   file parses** (`check_task_parse.py`: a generated stub statically imports each `tasks/**` and role task/handler
   file and syntax-checks it, so a file reached only through `include_tasks` can't hide a parse error)
5. **`ansible-playbook --syntax-check`** on every top-level playbook
6. **ansible-lint** (production profile). `.ansible-lint-ignore` is empty: new code lints clean, and a deliberate
   exception is a targeted `# noqa: <rule> <reason>`

### The same checks before pushing

```bash
make venv          # once: a .venv with CI's tool versions (needs uv)
make check         # every step above, side by side
make lint tests    # or only some: ruff tests shell inventory repo syntax lint
make generate      # rewrite the generated definitions and host step lists, and show what changed in the lists
```

CI and `make check` both run `scripts/ci.sh`, so a new check goes there. Locally it works in a scratch copy of the
working tree (uncommitted files included) with the example vault file, so the encrypted `vars/secrets.yaml` is never
touched. `main` is protected: the `checks` job must pass before merging.

`tests/snapshots/host_steps/` holds what the setup does on each machine. When a role, template or definition changes, run
`make generate` and commit the lists. A list names a file's content by a hash; the text behind it is in
`tests/snapshots/host_steps/content/<path on the machine>.txt`, so the PR shows the lines that change on the machine.

### Dependency pins

The collections (`galaxy-requirements.yaml`) and the module Python packages (`requirements.txt`) are pinned exactly,
and the same pins run on the Semaphore runner, in CI and on dev. Never add a `requirements.yml` (Semaphore would
download it from Galaxy per template at run time again). A bump is a PR (Dependabot opens the pip ones; collections
by hand, read the changelog for a major); after the merge run **Maintain — Ansible [Health]**, which installs the new
pins on the runner. Health CHECK 39 (`runner_dependencies`) warns until it has.

### Dry-run (check mode)

Every operational playbook supports `--check`. This validates syntax, evaluates conditions, and
runs state-gathering shell tasks without making changes:

```bash
ansible-playbook maintain_health.yaml -i inventory.yaml --vault-password-file ~/.vault_pass --check
```

In Semaphore every job's form has the field **Dry run**; `yes` (the extra var `dry_run=yes`) switches the same check
mode on for the whole run, and so does Semaphore's own Dry Run box. The field is defined once, in
`semaphore_template_defaults`, and no playbook reads it: `ansible_check_mode` is what a task asks for. A run that would
ignore `dry_run=yes` stops before its first play (`callback_plugins/dry_run.py`).

Check mode skips notifications, DB writes, and destructive operations. Shell tasks that
gather state (not change it) use `check_mode: false` to run even in check mode.

### Moving a variable

`python3 scripts/render_diff.py` renders every variable of every host as it was at the merge base with `main` and as it
is in the working tree, and prints what differs. For a value that moves out of a file a playbook loads, add
`--load vars/configs/<folder>/<file>.yaml`. Put the result in the PR: "same" is the proof that a move changes nothing.

### Live testing

Run against a single host to limit blast radius:

```bash
ansible-playbook backup_hosts.yaml -i inventory.yaml \
  -e hosts_variable=docker_stacks -e config_file=docker_stacks \
  --vault-password-file ~/.vault_pass --limit myhost.example.local
```

## Adding a New Platform

1. A platform with one backup and one update job: put its settings in `group_vars/<platform>.yaml`, with
   `platform_config: <platform>` (see `group_vars/pikvm.yaml`). One with several jobs on the same hosts: a
   `platform_jobs` list there, one entry per job, which `config_file` picks from (see `group_vars/unraid.yaml`).
   `vars/example.yaml` explains the settings
2. Add the hosts to `vars/definitions/hosts.yaml` with the new group in `groups`, then run
   `python3 scripts/gen_definitions.py`
3. Add its Semaphore variable group (`hosts_variable` and `config_file`) and templates to
   `vars/configs/semaphore_templates.yaml`; never create them by hand in the Semaphore UI
4. If `update_systems.yaml` updates its OS, set `update_engine` (`apt` or `pikvm`, or a new file in `tasks/update/`) and
   `update_version_cmd` in `group_vars/<platform>.yaml`, and add the group to `tests/tasks/test_group_vars.py`. If its backup needs more than one
   archive of its folders, give it a `backup_kind` there and handle that kind in `backup_hosts.yaml`
5. Platform-specific health checks need `when: "'<platform>' in group_names"` on the check's block in its
   `tasks/health/<name>.yaml` file

## Adding a New Health Check

1. Create `tasks/health/<name>.yaml`, named after what it checks. Start it with `---` and a header comment that begins
   `# CHECK <n> — <title>.`, where `<n>` is the next free number (existing numbers stay as they are: docs and comments
   refer to them), and says which facts it reads and what it sets.
2. Put the check in one top-level block with its own `when`/`become`/`rescue`, following the existing
   pattern: record the result to `play1_health_results` (Play 1, localhost DB/API checks) or
   `host_health_issues` (Play 2, SSH host checks), and record a `check_error` row in the rescue
3. Add an `ansible.builtin.include_tasks: tasks/health/<name>.yaml` line to `maintain_health.yaml`
   at the right point in its play (the order of the includes is the run order). Put nothing else on the
   include: no `when`, tags or vars, so the block decides everything
4. Add any new thresholds to `group_vars/all/40_health.yaml`. Every play has it, and a group or host can override a
   threshold in `group_vars/<group>.yaml` or inventory vars. Never list it in a play's `vars_files`: vars_files
   outrank those overrides

## Restore / Verify Playbooks

Restore and verify playbooks follow the same `block`/`rescue`/`always` error handling,
notification, and MariaDB logging patterns as backup playbooks. Additional conventions:

- **Safety gate:** Every playbook that overwrites live data from a backup or snapshot (`restore_*`,
  `rollback_docker.yaml`, `dr_rebuild.yaml`) includes `tasks/restore/confirm_target.yaml` before its
  first change: the run names its target, and `confirm` repeats that name. No name never means
  "everything", and no Semaphore template pre-fills `confirm` (CI checks). Never remove this gate.
- **Test slots only:** a playbook that restores as a test passes `_require_test_slot: true` to
  `tasks/vm/pre_test_assertions.yaml`, so it cannot run on a production VM.
- **One job, one form:** a job started by hand has one Semaphore template that asks for its target (`survey` in the
  registry), not one template per target. A scheduled job keeps a template per target: a schedule fills in no form.
- **Shared environments:** Verify templates share the same Semaphore environment as backup templates for the same
  target — do not create separate environments. An environment no template uses is deleted (CI checks).
- **`gunzip -cf`:** Always use `-cf` (not `-c`) when piping backup files to restore commands. The
  `-f` flag handles both gzipped and plain SQL files transparently.
- **Logging:** Verify operations log with `operation: verify`, restore operations log with
  `operation: restore` to the `restores` table via `tasks/restore/log_restore.yaml`.

## One-off Playbooks

A one-off is a playbook run by hand for a single event (create the test VLAN, renumber a VM, clear the test-slot
VMs after a restore test), never as part of a routine. Today: `setup_test_network.yaml`, `reip_vmid.yaml`,
`cleanup_test_vms.yaml`. Mark one with:

- `# Schedule: none` (CHECK 28 and the docs' schedule page read this exact line), and
- a `# One-off: <when to run it>` line placed **after** the one-line summary. Template descriptions and the docs use the
  first header line that is not `Category:`/`Schedule`, so a marker above the summary would replace it.
- In `vars/configs/semaphore_templates.yaml`, a one-line comment above its template entry.

One-offs stay in the repo root, like every other playbook. A playbook in a subfolder gets a different `playbook_dir`,
so its relative `tasks/`, `vars/`, `files/` and `templates/` paths and every `{{ playbook_dir }}` use would break, and CI's
syntax-check, `scripts/check_semaphore_templates.py`, `scripts/extract_extra_vars.py` (template descriptions) and the docs
generator only look at root `*.yaml` files. A subfolder would leave it unchecked and undocumented.

## Public Repository — Security

This is a **public GitHub repository** and the production source that Semaphore pulls from.
Never commit:

- **Secrets or credentials** — passwords, API keys, tokens, webhook URLs, SSH keys
- **Private IP addresses outside their definition** — an address is written once, in `vars/definitions/`, and
  referenced everywhere else. `scripts/check_private_ips.py` (CI) fails on any other literal; the few exceptions are
  in `vars/private_ip_allowlist.yaml`
- **Domain names** — the local search domain and the public domain, in files, commit messages and PR text.
  Short hostnames and subdomains alone are fine
- **Personally identifiable information** — real names, email addresses, physical locations

### What goes where

| Value type | Where it belongs |
|---|---|
| Passwords, tokens, API keys | `vars/secrets.yaml` (vault) |
| Domain names | `vars/secrets.yaml` (vault): `vault_vm_search_domain`, `vault_domain_ext` |
| Private IPs of hosts | `vars/definitions/hosts.yaml`, then `python3 scripts/gen_definitions.py` |
| Gateways, subnets, VLANs | `vars/definitions/network_definitions.yaml` |
| Non-sensitive deployment config | `vars/configs/<folder>/*.yaml` (plain, use `vault_*` references) |

### Comment examples

When writing inline documentation or examples in `.yaml`/`.j2` files, use
**TEST-NET addresses** (`192.0.2.x`, `198.51.100.x`) for IP examples and
`myhost.example.local` for hostname examples. Never use real internal IPs even in comments.

```yaml
# Good — TEST-NET example
nfs_mounts:
  - src: "192.0.2.10:/mnt/share"

# Bad — internal subnet even in a comment
nfs_mounts:
  - src: "10.0.0.10:/mnt/share"   # 10.0.0.0/24 is the docs placeholder range; real IPs never appear here
```

### Accidentally committed sensitive data

Deleting in a follow-up commit is **not enough** — the value remains in git history.
Use `git filter-repo --replace-text` (or `git filter-branch --tree-filter` + `--msg-filter`
if Python is unavailable) to rewrite history, then force-push. Coordinate with anyone who
has cloned the repo — their local clones will diverge and need to be re-cloned.

When in doubt, add the value to the vault first, reference it via `{{ vault_... }}` in the
tracked file, and never include the raw value in any committed file or commit message. Write vault keys with
`scripts/set_vault_key.py`.

## Pull Request Expectations

- Run `--check` on any modified playbook before submitting
- Update the docs site if the change affects file structure, patterns, or architecture
- Keep commits focused — one logical change per commit
