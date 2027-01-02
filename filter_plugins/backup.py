"""Backup / restore filters.

archive_pick is the newest-archive choice of tasks/restore/discover_archives.yaml (plan PR 2; it replaced
db_archive_map and the discovery blocks copied in dr_rebuild, build_ubuntu, test_backup_restore and restore_app).
backup_prune_candidates is new logic (offline retention, backup_offline.yaml). db_container_deps derives the
restore stop list of each database server (plan Phase 1 PR 6); stack_db_dependents is the same list for the
backup of one stack. db_server_names and db_servers_in_stacks read the list of database servers
(vars/definitions/db_servers.yaml). app_backup_parts lists what a restore of one app needs (tasks/restore/find_run.yaml),
apps_on the same for every app a backup run covered (backup_hosts.yaml),
app_restore_plan what it touches on the app's host (tasks/restore/restore_one_app.yaml),
app_hosts and app_containers_alone where an app runs and what it needs beside it (the restore test of an unRAID app),
config_apps whose config files are written again after it (tasks/restore/write_app_config.yaml).
All have direct unit tests.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ _da_stack_found.results | archive_pick(allow_missing) }}
    {{ _old_files.files | backup_prune_candidates(_all_files.files, 4) }}
    {{ app_definitions | db_container_deps('db_primary_postgres', 'postgres', container_definitions,
                                            stack_roles, host_definitions) }}
    {{ db_servers | db_servers_in_stacks(['databases'], container_definitions) }}
"""

import os
import re

# Date / time stamps in backup file names: 2026-12-01, 20261201, 2026-12-01_031500, 20261201T031500, 20261201_0300,
# epoch seconds or milliseconds, and dotted version numbers (UniFi autobackup_9.0.114_...). Replaced by one marker so
# every copy of the same backup lands in the same retention group.
_STAMP_RE = re.compile(
    r'\d{4}-?\d{2}-?\d{2}(?:[T_-]?\d{2}[:-]?\d{2}(?:[:-]?\d{2})?Z?)?'
    r'|\d{10,}'
    r'|\d+(?:\.\d+){2,}'
)


def archive_pick(results, allow_missing=''):
    """Newest archive per name from a looped `ansible.builtin.find` (tasks/restore/discover_archives.yaml).

    results       -- the registered loop results: [{item: <name>, files: [{path, mtime}, ...]}]; skipped items
                     (no `files`) count as missing.
    allow_missing -- comma-separated names (or a list) that may have no archive.

    Returns {'picked': {name: newest path}, 'missing': [names without an archive, not allowed],
    'allowed': [names without an archive that allow_missing covers]}, names in loop order. Newest = highest mtime,
    then the lexically last path, so the choice is stable when two files share an mtime.
    """
    if isinstance(allow_missing, str):
        allowed_set = {n.strip() for n in allow_missing.split(',') if n.strip()}
    else:
        allowed_set = {str(n).strip() for n in (allow_missing or []) if str(n).strip()}
    picked, missing, allowed = {}, [], []
    for r in results or []:
        name = r.get('item')
        files = r.get('files') or []
        if files:
            best = max(files, key=lambda f: (float(f.get('mtime', 0)), f.get('path', '')))
            picked[name] = best['path']
        elif name in allowed_set:
            allowed.append(name)
        else:
            missing.append(name)
    return {'picked': picked, 'missing': missing, 'allowed': allowed}


def backup_retention_group(path):
    """Retention group of a backup file: its directory plus its name with every date/time/version stamp replaced.

    /backup/core/appdata/core_appdata_auth_2026-12-01_020000.tar.gz -> ('/backup/core/appdata', 'core_appdata_auth_#.tar.gz')
    Different stacks, databases or instances in one directory stay in separate groups.
    """
    return os.path.dirname(path), _STAMP_RE.sub('#', os.path.basename(path))


def backup_prune_candidates(old_files, all_files, keep=4):
    """The files of ``old_files`` that may be deleted: everything except the newest ``keep`` of each retention group.

    old_files -- find results ({path, mtime, ...}) already past the age limit
    all_files -- find results for every file under the same root (no age filter), to rank each group by mtime
    keep      -- copies to keep per group whatever their age (owner decision 2026-12-09: keep newest N)

    A backup job that stopped producing new files therefore keeps its last ``keep`` copies instead of losing all of
    them once they age out. Returns the old_files entries (dicts) in their original order.
    """
    keep = int(keep)
    groups = {}
    for f in list(all_files) + list(old_files):          # old_files are a subset; listed again in case they are not
        groups.setdefault(backup_retention_group(f['path']), {})[f['path']] = float(f.get('mtime', 0))
    protected = set()
    for members in groups.values():
        newest = sorted(members.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:max(keep, 0)]
        protected.update(path for path, _ in newest)
    return [f for f in old_files if f['path'] not in protected]


def share_floor_violations(stats, floors, skip=''):
    """Shares whose live size or entry count is below their floor (offsite sync guard, plan B2 / LR-S20c).

    stats  -- {share: {'bytes': int, 'entries': int}} measured on the host just before the sync
    floors -- backup_definitions.floors: {'default': {...}, <share>: {...}} with min_gib (float, GiB) and
              min_entries (int); a share inherits every key it does not set from 'default'
    skip   -- csv of share names to let through anyway (a share that shrank on purpose, for one run)

    A share with no stats (it could not be measured) is a violation too. Returns a sorted list of
    "<share>: <what> (<live> < <floor>)" strings; empty means every share may be synced.
    """
    skipped = {s.strip() for s in str(skip or '').split(',') if s.strip()}
    default = dict((floors or {}).get('default') or {})
    out = []
    for share in sorted(stats or {}):
        if share in skipped:
            continue
        floor = dict(default, **((floors or {}).get(share) or {}))
        live = (stats or {}).get(share) or {}
        if 'bytes' not in live or 'entries' not in live:
            out.append('%s: not measured' % share)
            continue
        min_entries = int(floor.get('min_entries', 0))
        min_bytes = int(float(floor.get('min_gib', 0)) * 1024 ** 3)
        if int(live['entries']) < min_entries:
            out.append('%s: %d entries (< %d)' % (share, int(live['entries']), min_entries))
        if int(live['bytes']) < min_bytes:
            out.append('%s: %.1f GiB (< %s GiB)' % (share, int(live['bytes']) / 1024 ** 3, floor.get('min_gib')))
    return out


def _app_containers(name, app, container_definitions):
    """An app's containers: its `containers` list when it has one, else the containers whose compose labels carry
    homelab.restore.app=<name> (the label restore_app.yaml finds them by)."""
    if isinstance(app.get('containers'), list):
        return list(app['containers'])
    out = []
    for c, d in (container_definitions or {}).items():
        labels = ((d.get('compose') or {}).get('labels') or {}) if isinstance(d, dict) else {}
        if isinstance(labels, dict) and str(labels.get('homelab.restore.app', '')) == name:
            out.append(c)
    return out


def _hosts_of(stack, containers, stack_roles, host_definitions):
    """The host keys a stack or set of unRAID containers runs on: every host whose stacks hold the stack, else every
    host whose unraid_containers name one of the containers."""
    if stack:
        return {h for h, stacks in (stack_roles or {}).items() if stack in (stacks or [])}
    return {h for h, d in (host_definitions or {}).items()
            if isinstance(d, dict) and set(d.get('unraid_containers') or []) & set(containers)}


def db_server_names(app_definitions, db_config):
    """The databases of one database server: the db_names of every app whose db_config is ``db_config``, sorted."""
    return sorted({db for app in (app_definitions or {}).values()
                   if isinstance(app, dict) and app.get('db_config') == db_config
                   for db in app.get('db_names') or []})


def db_servers_in_stacks(db_servers, stacks, container_definitions):
    """The names of the database servers whose container belongs to one of ``stacks``, in db_servers order.

    A server without a container definition (postgres-immich, a hand-made unRAID template) is in no stack.
    """
    return [name for name, server in (db_servers or {}).items()
            if ((container_definitions or {}).get(server['db_container_name']) or {}).get('stack') in (stacks or [])]


def db_container_deps(app_definitions, db_config, db_container_name, container_definitions, stack_roles,
                      host_definitions, db_on=None):
    """{db name: [containers to stop around its restore]} for one database server (restore_databases.yaml).

    Plan Phase 1, PR 6: derived instead of hand-kept. Every db_name of every app whose db_config is `db_config` maps to
    the app's containers when the app runs on the same host as the database container, else to [] (a cross-host app
    is handled by restore_app.yaml). The database container's host comes from its stack
    (container_definitions + stack_roles), or from `db_on` (a host key) for a container with no definition
    (postgres-immich, a hand-made unRAID template).
    """
    if db_on:
        db_hosts = {db_on}
    else:
        stack = ((container_definitions or {}).get(db_container_name) or {}).get('stack')
        db_hosts = _hosts_of(stack, [db_container_name], stack_roles, host_definitions)
    out = {}
    for name, app in (app_definitions or {}).items():
        if not isinstance(app, dict) or app.get('db_config') != db_config:
            continue
        containers = _app_containers(name, app, container_definitions)
        local = bool(containers) and bool(db_hosts & _hosts_of(app.get('stack'), containers, stack_roles,
                                                                host_definitions))
        for db in app.get('db_names') or []:
            out[db] = containers if local else []
    return dict(sorted(out.items()))


def stack_db_dependents(stack, db_servers, app_definitions, container_definitions, stack_roles, host_definitions):
    """The containers to stop while ``stack`` is down for its archive, because their database server is in it.

    db_servers -- vars/definitions/db_servers.yaml

    Same derivation as the restore stop lists (db_container_deps), so only apps on the database's own host. Containers
    of the stack itself are left out: they stop with it. Empty for a stack without a database server.
    """
    own = {c for c, d in (container_definitions or {}).items() if isinstance(d, dict) and d.get('stack') == stack}
    out = []
    for name in db_servers_in_stacks(db_servers, [stack], container_definitions):
        deps = db_container_deps(app_definitions, name, db_servers[name]['db_container_name'], container_definitions,
                                 stack_roles, host_definitions)
        out += [c for containers in deps.values() for c in containers if c not in own]
    return sorted(set(out))


def app_backup_parts(app_name, app_definitions, db_servers, host=''):
    """What a restore of one app needs from one backup run: [{kind, name, host}], for backup_run (backup_names.py).

    The archive of its stack, or of all containers (docker_run) for an app on unRAID, which has no stack; none for an app
    with appdata_dir none. Each of its databases, and the roles file of their server.

    host -- where the app runs. A dump is looked for on any host: its name holds the database server.
    """
    app = (app_definitions or {}).get(app_name)
    if not isinstance(app, dict):
        raise ValueError('app_backup_parts: %r is not in app_definitions' % app_name)
    out = []
    if app.get('appdata_dir') != 'none':
        out.append({'kind': 'appdata', 'name': app.get('stack') or 'docker_run', 'host': host})
    if app.get('db_names'):
        server = db_servers[app['db_config']]
        container = server['db_container_name']
        out += [{'kind': 'database', 'name': '%s.%s' % (container, db), 'host': ''} for db in app['db_names']]
        out.append({'kind': 'dbroles', 'name': container, 'host': ''})
    return out


def apps_on(app_definitions, db_servers, hosts):
    """{app: what a restore of it needs} for the apps whose files are on one of these hosts, for run_gaps (backup_names.py).

    hosts -- {host: {stacks: [...], containers: [...]}}: what one run backed up. An app without files of its own (appdata_dir
             none) and an entry that is only a database (no stack, no containers) are left out: every nightly dump has them.
    """
    out = {}
    for name, app in (app_definitions or {}).items():
        if app.get('appdata_dir') == 'none':
            continue
        for host, has in (hosts or {}).items():
            if (app['stack'] in has['stacks'] if app.get('stack') else set(app.get('containers') or []) & set(has['containers'])):
                out[name] = app_backup_parts(name, app_definitions, db_servers, host)
    return out


def app_hosts(app_name, app_definitions, stack_roles, host_definitions):
    """The host keys an app runs on, sorted. One for nearly every app."""
    app = app_definitions[app_name]
    return sorted(_hosts_of(app.get('stack'), app.get('containers') or [], stack_roles, host_definitions))


def config_apps(app_definitions, stacks=(), containers=()):
    """The apps of these stacks, or with one of these unRAID containers, whose config files the repo writes (config_app in
    their entry). Their files are written again after a restore: tasks/restore/write_app_config.yaml."""
    return sorted(name for name, app in (app_definitions or {}).items()
                  if app.get('config_app')
                  and (app['stack'] in stacks if app.get('stack') else set(app.get('containers') or []) & set(containers)))


def _container_name(key, entry):
    """The name a container runs under, as roles/docker_stacks/templates/compose.j2 gives it."""
    compose = (entry or {}).get('compose') or {}
    return str(compose.get('container_name') or compose.get('service_name') or key.replace('_', '-'))


def app_containers_alone(app_name, app_definitions, container_definitions):
    """{key: definition} of the containers one unRAID app needs to run with nothing else of its stack beside it: its own,
    and what those name in depends_on. For a restore test, which starts only these (tasks/restore/restore_app_step.yaml).
    """
    defs = container_definitions or {}
    wanted = list(((app_definitions or {}).get(app_name) or {}).get('containers') or [])
    out = {}
    while wanted:
        name = wanted.pop(0)
        # containers: lists the live names, depends_on the names of the services
        key = next((k for k, d in defs.items() if name in (_container_name(k, d), k.replace('_', '-'))), None)
        if key is None:
            raise ValueError('app_containers_alone: %s needs the container %r, which has no definition' % (app_name, name))
        if key not in out:
            out[key] = defs[key]
            wanted += list((defs[key].get('compose') or {}).get('depends_on') or [])
    return out


def app_restore_plan(app_name, app_definitions, container_definitions, stack_root, unraid_root):
    """What a restore of one app touches on its host, from the definitions: no container has to exist or run.

    container_definitions -- with unraid_container_definitions in it, for the labels of an app on unRAID
    stack_root  -- the folder that holds the app folders of a compose stack (docker_appsdir)
    unraid_root -- the same on unRAID, for an app without a stack

    Returns {stack, containers, paths, health_url, health_status, health_timeout}:
      stack      -- its compose stack, stopped as a whole; '' = stop only ``containers`` (unRAID, and an app that keeps
                    everything in its database: appdata_dir none)
      containers -- the names of its own containers, which must run after the restore
      paths      -- its folders: the homelab.backup.paths labels, else the root and appdata_dir (or the app's name).
                    Empty with appdata_dir none. Never a folder inside another one of them
      health_*   -- its homelab.restore.health_* labels, and the longest homelab.health_timeout (0 = none)
    """
    app = (app_definitions or {}).get(app_name)
    if not isinstance(app, dict):
        raise ValueError('app_restore_plan: %r is not in app_definitions' % app_name)
    defs = container_definitions or {}
    live = {_container_name(k, d): k for k, d in defs.items() if isinstance(d, dict)}
    names, labels = [], []
    for own in _app_containers(app_name, app, defs):
        key = own if own in defs else live.get(own)    # an app on unRAID lists the names its containers run under
        compose = (defs.get(key) or {}).get('compose') or {}
        names.append(_container_name(key, defs[key]) if compose else own)
        labels.append(compose.get('labels') or {})

    def label(name):
        return next((str(found[name]) for found in labels if found.get(name)), '')

    paths = []
    if app.get('appdata_dir') != 'none':
        paths = sorted({p.strip() for found in labels
                        for p in str(found.get('homelab.backup.paths') or '').split(',') if p.strip()})
        paths = [p for p in paths if not any(p.startswith(other.rstrip('/') + '/') for other in paths)]
        root = stack_root if app.get('stack') else unraid_root
        paths = paths or ['%s/%s' % (str(root).rstrip('/'), app.get('appdata_dir') or app_name)]
    return {'stack': app.get('stack', '') if paths else '', 'containers': names, 'paths': paths,
            'health_url': label('homelab.restore.health_url'),
            'health_status': label('homelab.restore.health_status') or '200',
            'health_timeout': max([int(found.get('homelab.health_timeout') or 0) for found in labels] or [0])}


class FilterModule(object):
    def filters(self):
        return {
            'app_backup_parts': app_backup_parts,
            'app_containers_alone': app_containers_alone,
            'app_hosts': app_hosts,
            'apps_on': apps_on,
            'app_restore_plan': app_restore_plan,
            'config_apps': config_apps,
            'archive_pick': archive_pick,
            'backup_prune_candidates': backup_prune_candidates,
            'share_floor_violations': share_floor_violations,
            'db_server_names': db_server_names,
            'db_servers_in_stacks': db_servers_in_stacks,
            'db_container_deps': db_container_deps,
            'stack_db_dependents': stack_db_dependents,
        }
