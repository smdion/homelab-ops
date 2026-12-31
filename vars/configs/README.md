# Settings files

What exists (machines, stacks, networks) is in `../definitions/`. Here is how things are set.

| To change | Open |
|---|---|
| An app's own config files or settings (Grafana, Homepage, SWAG, Guacamole, ...) | `apps/<app>.yaml` |
| How a job works: what it takes along, how long it keeps things, what it skips | `jobs/<job>.yaml` |
| What the weekly check expects of something that is changed by hand in its own web page | `records/<system>.yaml` |
| Which jobs Semaphore has, their forms and their schedules | `semaphore_templates.yaml` |

- **`apps/`**: a file with `app_config` is written to its machine by `deploy_app_config.yaml` with `app=<file name>`. The
  others (`dozzle_alerts`, `guacamole`) are read by the sync of that app.
- **`jobs/`**: a playbook loads its own file, or the one named by `config_file=<file name>`.
- **`records/`**: report only. Editing one changes nothing that runs; it changes what counts as a difference.
- The backup and update of one kind of machine is not here but in `group_vars/<group>.yaml`, next to what else is special
  about that group. [`../example.yaml`](../example.yaml) shows both ways.
- Settings that every playbook reads are in `group_vars/all/`.

A file here is loaded only by the playbooks that name it, and it wins over `group_vars`.
