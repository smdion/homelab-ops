"""A job that puts an item on Needs Attention also takes it off once a later run fixes it.

Every case runs the real task text: the failing run's writer include and the fixing run's writer (or its
tasks/common/clear_attention.yaml include) are read out of the playbooks, their vars rendered with Ansible's templar,
and turned into the exact positional args tasks/common/log_mariadb.yaml / tasks/restore/log_restore.yaml would send.
Those rows go into SQLite (no MariaDB in CI; nothing real is touched), where:
  - clear_attention.yaml's own "open items" SELECT runs as written (only %s -> ?), and
  - open_items() mirrors templates/attention/attention.sql.j2 (latest row per key, open status; the time windows and
    the estate/holds filters left out), the list the dashboard shows.
A case passes when the item is open after the failing run and gone after the fixing one, i.e. the success row carries
the EXACT key (hostname form, application, type, subtype, operation) the failure row had.
"""

import itertools
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.loader import filter_loader, init_plugin_loader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
init_plugin_loader()
filter_loader.add_directory(str(ROOT / 'filter_plugins'))

import pve  # noqa: E402  (filter_plugins/pve.py, after the path insert)

SCHEMA = """
CREATE TABLE maintenance (id INTEGER PRIMARY KEY, application TEXT, hostname TEXT, type TEXT, subtype TEXT,
                          status TEXT, timestamp INTEGER);
CREATE TABLE updates (id INTEGER PRIMARY KEY, application TEXT, hostname TEXT, version TEXT, timestamp INTEGER,
                      last_seen INTEGER, update_type TEXT, update_subtype TEXT, status TEXT, updated INTEGER);
CREATE TABLE restores (id INTEGER PRIMARY KEY, application TEXT, hostname TEXT, source_file TEXT, restore_type TEXT,
                       restore_subtype TEXT, operation TEXT, status TEXT, detail TEXT, timestamp INTEGER);
CREATE TABLE image_updates (id INTEGER PRIMARY KEY, hostname TEXT, container TEXT, image TEXT, current_version TEXT,
                            latest_version TEXT, update_available INTEGER, last_checked INTEGER,
                            last_notified_version TEXT);
"""

# What the view lists (templates/attention/attention.sql.j2: sources maintenance, failed_update, failed_restore,
# image_update), without the time windows
OPEN = {
    'maintenance': """
        SELECT m.hostname, m.application || ' ' || m.subtype FROM maintenance m
        JOIN (SELECT application, hostname, type, subtype, MAX(timestamp) AS ts FROM maintenance
              GROUP BY application, hostname, type, subtype) lm
          ON lm.application = m.application AND lm.hostname = m.hostname AND lm.type = m.type
         AND lm.subtype = m.subtype AND lm.ts = m.timestamp
        WHERE m.status IN ('warning', 'partial')""",
    'updates': """
        SELECT u.hostname, u.application FROM updates u
        JOIN (SELECT application, hostname, MAX(COALESCE(last_seen, timestamp)) AS ts FROM updates
              GROUP BY application, hostname) lu
          ON lu.application = u.application AND lu.hostname = u.hostname AND lu.ts = COALESCE(u.last_seen, u.timestamp)
        WHERE u.status = 'failed'""",
    'restores': """
        SELECT r.hostname, r.application || ' ' || r.operation FROM restores r
        JOIN (SELECT application, hostname, operation, MAX(timestamp) AS ts FROM restores
              GROUP BY application, hostname, operation) lr
          ON lr.application = r.application AND lr.hostname = r.hostname AND lr.operation = r.operation
         AND lr.ts = r.timestamp
        WHERE r.status <> 'success'""",
    'image_updates': "SELECT hostname, container FROM image_updates WHERE update_available = 1",
}


# ── harness ──────────────────────────────────────────────────────────────────────────────────────────────────────

def _trust(value):
    if isinstance(value, str):
        return trust_as_template(value)
    if isinstance(value, dict):
        return {k: _trust(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trust(v) for v in value]
    return value


def render(expr, variables, templates=None):
    """``expr`` templated as Ansible would; ``templates`` = task vars (lazy templates, like an include's vars:)."""
    v = dict(variables)
    v.update(_trust(templates or {}))
    return Templar(loader=DataLoader(), variables=v).template(trust_as_template(expr))


def value(name, variables, templates):
    return render('{{ %s }}' % name, variables, templates)


def when(task, variables, templates=None):
    conds = task.get('when', [])
    conds = conds if isinstance(conds, list) else [conds]
    return all(render('{{ (%s) | bool }}' % c, variables, dict(templates or {}, **task.get('vars', {})))
               for c in conds)


def task(path, name):
    """The task called ``name`` in ``path`` (a playbook or a task file), searched through every play and block."""
    def walk(tasks):
        for t in tasks or []:
            if t.get('name') == name:
                yield t
            for key in ('block', 'rescue', 'always'):
                yield from walk(t.get(key))
    doc = yaml.safe_load((ROOT / path).read_text())
    found = []
    for item in doc:
        if 'hosts' in item:
            for section in ('pre_tasks', 'tasks', 'post_tasks'):
                found.extend(walk(item.get(section)))
        else:
            found.extend(walk([item]))
    assert len(found) == 1, '%s: %d tasks named %r' % (path, len(found), name)
    return found[0]


LOG_VARS = task('tasks/common/log_mariadb.yaml', 'Log to MariaDB')['vars']
RESTORE_TASK = task('tasks/restore/log_restore.yaml', 'Log restore to MariaDB')
CLEAR = 'tasks/common/clear_attention.yaml'
CLEAR_FIND = task(CLEAR, 'Find the open items of {{ _ca_application }}')
CLEAR_KEEP = task(CLEAR, 'Keep the open items of the hosts this run fixed')
CLEAR_WRITE = {'maintenance': task(CLEAR, 'Log success under each open maintenance key'),
               'updates': task(CLEAR, 'Log success under each open updates key'),
               'restores': task(CLEAR, 'Log success under each open restores key')}


class DB:
    def __init__(self):
        self.con = sqlite3.connect(':memory:')
        self.con.executescript(SCHEMA)
        self.clock = itertools.count(1000)    # every write is later than the one before (UTC_TIMESTAMP())

    def write(self, include, variables, item=None):
        """Write the row the include (a task with include_tasks + vars) sends to log_mariadb / log_restore."""
        tv = dict(include.get('vars', {}))
        v = dict(variables, **(item or {}))
        target = include['ansible.builtin.include_tasks']
        now = next(self.clock)
        if target == 'tasks/restore/log_restore.yaml':
            # the positional args log_restore.yaml sends, in its order (application, hostname, source_file,
            # restore_type, restore_subtype, operation, status, detail)
            args = [str(render(a, v, tv)) for a in RESTORE_TASK['ansible.mariadb.mariadb_query']['positional_args']]
            self.con.execute('INSERT INTO restores (application, hostname, source_file, restore_type, restore_subtype,'
                             ' operation, status, detail, timestamp) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             list(args) + [now])
            return
        assert target == 'tasks/common/log_mariadb.yaml', target
        table = value('log_table', v, tv)
        args = [str(a) for a in render('{{ _%s_args }}' % {'maintenance': 'maintenance', 'updates': 'update',
                                                           'backups': 'backup'}[table],
                                       v, dict(LOG_VARS, **tv))]
        if table == 'maintenance':
            self.con.execute('INSERT INTO maintenance (application, hostname, type, subtype, status, timestamp)'
                             ' VALUES (?, ?, ?, ?, ?, ?)', args + [now])
        elif table == 'updates':
            self.con.execute('INSERT INTO updates (application, hostname, version, update_type, update_subtype,'
                             ' status, updated, timestamp, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
                             args + [now, now])

    def clear(self, include, variables):
        """Run a tasks/common/clear_attention.yaml include: its SELECT, its host filter, its success writes."""
        assert include['ansible.builtin.include_tasks'] == CLEAR
        tv = dict(include.get('vars', {}))
        v = dict(variables)
        table = value('_ca_table', v, tv)
        fv = dict(CLEAR_FIND['vars'], **tv)
        query = render('{{ _ca_queries[_ca_table] }}', v, fv)
        args = render('{{ _ca_args[_ca_table] }}', v, fv)
        cur = self.con.execute(query.replace('%s', '?'), [str(a) for a in args])
        rows = [dict(zip([c[0] for c in cur.description], r)) for r in cur.fetchall()]
        keep_vars = dict(tv, _ca_found={'query_result': [rows]})
        opened = render(CLEAR_KEEP['ansible.builtin.set_fact']['_ca_open'], v, keep_vars)
        writer = CLEAR_WRITE[table]
        for row in opened:
            self.write(writer, dict(v, _ca_row=dict(row), **{k: render('{{ %s }}' % k, v, tv) for k in tv}))
        return opened

    def open(self, table):
        return sorted(self.con.execute(OPEN[table]).fetchall())


@pytest.fixture
def db():
    return DB()


# ── tasks/update/report_{docker,plugins}.yaml: run-level failure (failed_update) ────────────────────────────────────

@pytest.mark.parametrize('scope,fail_task,ok_task,clear_task,results', [
    ('docker', 'Log Docker update failure', 'Log container versions to MariaDB',
     'Clear an earlier Docker update failure (this run updated the host)',
     [{'name': 'web', 'tag': '1.2', 'new_id': 'abc', 'updated': True, 'pull_failed': False}]),
    ('plugin', 'Log plugin update failure', 'Log plugin versions to MariaDB',
     'Clear an earlier plugin update failure (this run updated the host)',
     [{'name': 'plug', 'new_version': '2026.12', 'updated': True}]),
])
def test_update_failure_cleared_by_next_good_run(db, scope, fail_task, ok_task, clear_task, results):
    base = {'update_name': 'Docker' if scope == 'docker' else 'Plugins', 'update_type': 'Servers',
            'update_subtype': 'Container' if scope == 'docker' else 'Plugin',
            'docker_update_results': results, 'plugin_update_results': results}
    report = 'tasks/update/report_%s.yaml' % ('docker' if scope == 'docker' else 'plugins')
    for host in ('core.lan', 'apps.lan'):
        db.write(task(report, fail_task), dict(base, inventory_hostname=host, update_failed=True))
    assert db.open('updates') == [('apps.lan', base['update_name']), ('core.lan', base['update_name'])]

    good = dict(base, inventory_hostname='core.lan', update_failed=False)
    for item in results:                       # what a good run wrote before: one row per container / plugin
        db.write(task(report, ok_task), good, {'item': item})
    assert ('core.lan', base['update_name']) in db.open('updates'), 'the gap: per-item rows never clear it'

    include = task(report, clear_task)
    assert when(include, good)
    assert not when(include, dict(good, update_failed=True))
    assert db.clear(include, good) == [{'hostname': 'core.lan', 'update_type': 'Servers',
                                        'update_subtype': base['update_subtype']}]
    assert db.open('updates') == [('apps.lan', base['update_name'])]    # only the host that ran is cleared
    assert db.clear(include, good) == []                                 # nothing open: nothing written


@pytest.mark.parametrize('chosen', [{'stack': 'web'}, {'unraid_container': 'plex'}])
def test_a_run_for_one_stack_or_container_leaves_the_host_level_result_alone(chosen):
    """It did not look at the rest of the host: a good one must not clear the failure of the last full run."""
    report, verify = 'tasks/update/report_docker.yaml', VERIFY
    run = {'update_name': 'Docker', 'docker_update_results': []}
    fail, clear = (task(report, name) for name in ('Log Docker update failure',
                                                   'Clear an earlier Docker update failure (this run updated the host)'))
    assert when(fail, dict(run, update_failed=True)) and not when(fail, dict(run, update_failed=True, **chosen))
    assert when(clear, dict(run, update_failed=False)) and not when(clear, dict(run, update_failed=False, **chosen))
    if 'stack' in chosen:
        good = _verify_vars(combined_results=[{'db_name': 'web', 'status': 'success'}])
        for name, state in [('Clear an earlier unhandled verify failure (this run got results)', good),
                            ('Log unhandled failure to restores table', _verify_vars())]:
            assert when(task(verify, name), state) and not when(task(verify, name), dict(state, **chosen))


# ── verify_job.yaml / restore_databases.yaml: run-level "unhandled" failure (failed_restore) ───────────────────────

VERIFY = 'tasks/restore/verify_job.yaml'


def _verify_vars(**kw):
    """The state after "Initialize verify state", whose own expression gives the title."""
    out = dict({'inventory_hostname': 'db1.lan', 'backup_name': 'Database', 'backup_type': 'Servers',
                'backup_subtype': 'Database', '_is_db_verify': True, 'verify_failed': True, 'db_container_name': 'postgres',
                'combined_results': [], 'verify_max_age_days': 8, '_verify_aborted': False}, **kw)
    title = task(VERIFY, 'Initialize verify state')['ansible.builtin.set_fact']['_verify_title']
    return dict(out, _verify_title=render(title, dict(out, is_postgres=out['_is_db_verify'])).strip())


def test_verify_one_bad_archive_leaves_the_good_ones_alone(db):
    # 2026-12-27: an empty infra archive marked auth, media and databases of the same host failed too
    results = [{'db_name': 'infra', 'source_file': 'i.tgz', 'table_count': '0', 'status': 'failed',
                'problem': 'the archive is empty'},
               {'db_name': 'auth', 'source_file': 'a.tgz', 'table_count': '1700', 'status': 'success', 'problem': ''}]
    run = _verify_vars(backup_name='Docker', _is_db_verify=False, verify_failed=True, combined_results=results)
    for r in results:
        db.write(task(VERIFY, 'Log verification results to restores table'), run, {'_verify_result': r})
    assert db.open('restores') == [('db1.lan', 'infra verify')]


def test_verify_that_stops_halfway_is_logged_and_not_cleared(db):
    run = _verify_vars(backup_name='Docker', _is_db_verify=False, verify_failed=True, _verify_aborted=True,
                       combined_results=[{'db_name': 'auth', 'source_file': 'a.tgz', 'table_count': '1',
                                          'status': 'success'}])
    unhandled = task(VERIFY, 'Log unhandled failure to restores table')
    assert when(unhandled, run)
    assert not when(unhandled, dict(run, _verify_aborted=False))
    assert not when(task(VERIFY, 'Clear an earlier unhandled verify failure (this run got results)'), run)


def test_verify_unhandled_failure_cleared(db):
    db.write(task(VERIFY, 'Log unhandled failure to restores table'), _verify_vars())
    assert db.open('restores') == [('db1.lan', 'Database (postgres) verify')]

    results = [{'db_name': 'authentik', 'source_file': 'a.sql', 'table_count': 12, 'status': 'ok'},
               {'db_name': 'gitea', 'source_file': 'g.sql', 'table_count': 0, 'status': 'failed'}]
    good = _verify_vars(verify_failed=False, combined_results=results)
    per_item = task(VERIFY, 'Log verification results to restores table')
    for r in results:
        db.write(per_item, good, {'_verify_result': r})
    include = task(VERIFY, 'Clear an earlier unhandled verify failure (this run got results)')
    assert when(include, good)
    db.clear(include, good)
    # the unhandled row is gone; the real per-item failure stays
    assert db.open('restores') == [('db1.lan', 'gitea-db verify')]


def test_verify_monolithic_failure_never_overwritten(db):
    # monolithic verifies log per item under backup_name itself: a failed one must stay
    mono = _verify_vars(backup_name='PiKVM', _is_db_verify=False, verify_failed=True,
                        combined_results=[{'db_name': 'PiKVM', 'source_file': 'p.tgz', 'table_count': 0,
                                           'status': 'failed'}])
    db.write(task(VERIFY, 'Log verification results to restores table'), mono,
             {'_verify_result': mono['combined_results'][0]})
    include = task(VERIFY, 'Clear an earlier unhandled verify failure (this run got results)')
    assert not when(include, mono)
    assert db.open('restores') == [('db1.lan', 'PiKVM verify')]


def test_restore_databases_unhandled_failure_cleared(db):
    base = {'inventory_hostname': 'db1.lan', 'backup_name': 'Database', 'backup_type': 'Servers',
            'backup_subtype': 'Database'}
    db.write(task('restore_databases.yaml', 'Log unhandled failure to MariaDB'),
             dict(base, restore_failed=True, combined_results=[]))
    assert db.open('restores') == [('db1.lan', 'Database restore')]
    results = [{'db_name': 'authentik', 'source_file': 'a.sql', 'table_count': 12}]
    good = dict(base, restore_failed=False, combined_results=results)
    db.write(task('restore_databases.yaml', 'Log restore results to MariaDB'), good, {'_restore_result': results[0]})
    include = task('restore_databases.yaml', 'Clear an earlier unhandled restore failure (this run got results)')
    assert when(include, good)
    db.clear(include, good)
    assert db.open('restores') == []


# ── maintain_hosts_sync.yaml: Guacamole orphans deleted on request; post-build Guacamole and known_hosts steps ───────

CTRL = 'semaphore.lan'


def test_guacamole_orphans_deleted_clears_same_run(db):
    v = {'controller_fqdn': CTRL, '_guac_orphans': [{'id': 7, 'name': 'old-vm', 'group': 'x'}]}
    db.write(task('tasks/guacamole/guacamole_orphans.yaml', 'Log the orphan check (Needs Attention)'), v)
    assert db.open('maintenance') == [(CTRL, 'Guacamole Orphans')]
    include = task('tasks/guacamole/guacamole_unmanaged.yaml', 'Clear the orphan warning (the orphans were deleted)')
    run = dict(v, remove_unmanaged='yes', confirm='yes')
    assert when(include, run)
    assert not when(include, dict(run, confirm=''))          # moved, not deleted: still orphans
    db.clear(include, run)
    assert db.open('maintenance') == []


POST_BUILD_LOG = task('tasks/vm/post_build.yaml', 'Log each post-build step that ran')


def _post_build(db, name, warnings, lan=True, guac=True):
    vm = {'vm_hostname': name + '.lan'}
    if guac:
        vm['guacamole'] = {'protocol': 'ssh'}
    v = {'_pb_vm': vm, '_pb_name': name, '_pb_lan': lan, '_pb_warnings': warnings}
    for step in POST_BUILD_LOG['loop']:
        s = {k: render(x, v) if isinstance(x, str) else x for k, x in step.items()}
        if when(POST_BUILD_LOG, v, {'_pb_step': s}):
            db.write(POST_BUILD_LOG, dict(v, _pb_step=s))


def test_post_build_guacamole_cleared_by_the_hosts_sync(db):
    _post_build(db, 'apps', ['Guacamole sync failed (run Maintain — Hosts [Sync]): boom'])
    _post_build(db, 'core', [])
    assert db.open('maintenance') == [('apps.lan', 'Post-build Guacamole')]
    db.clear(task('tasks/guacamole/guacamole_sync_all.yaml',
                  'Clear post-build Guacamole warnings (every connection converged)'), {})
    assert db.open('maintenance') == []


KH_FIXED = task('maintain_hosts_sync.yaml', 'Work out the targets every synced host now has all keys for')


def _kh_host(targets, failures=(), partial=(), failed=False, unreachable=False):
    return {'_known_hosts_targets': list(targets), 'maintenance_failed': failed, 'ansible_facts': {'user_id': 'ansible'},
            '_keyscan': {'lines': [], 'failed': list(failures), 'partial': list(partial)},
            '_keyscan_results': {'results': [{'item': t, 'unreachable': unreachable} for t in targets]}}


@pytest.mark.parametrize('hosts,fixed', [
    # every host synced: every target it scanned fully is fixed; a partial or failed target is not
    ({'a.lan': _kh_host(['b.lan', 'c.lan', 'vps.ext'], failures=['vps.ext']),
      'b.lan': _kh_host(['a.lan', 'c.lan', 'vps.ext'], failures=['vps.ext'], partial=['c.lan (no ed25519)'])},
     ['a.lan', 'b.lan']),
    # one host failed or was unreachable: its known_hosts is unknown, so nothing is cleared
    ({'a.lan': _kh_host(['b.lan']), 'b.lan': _kh_host(['a.lan'], failed=True)}, []),
    ({'a.lan': _kh_host(['b.lan']), 'b.lan': _kh_host(['a.lan'], unreachable=True)}, []),
])
def test_known_hosts_fixed_targets(hosts, fixed):
    variables = {'groups': {'all': sorted(hosts) + ['parked.lan']}, 'hostvars': dict(hosts, **{'parked.lan': {}})}
    assert sorted(render(KH_FIXED['ansible.builtin.set_fact']['_kh_fixed'], variables)) == fixed


def test_post_build_known_hosts_cleared_by_the_hosts_sync(db):
    _post_build(db, 'apps', ['known_hosts not updated on: core.lan (Maintain — Hosts [Sync] catches up at 06:00)'], guac=False)
    _post_build(db, 'web', ['known_hosts refresh failed: timeout'], guac=False)
    assert db.open('maintenance') == [('apps.lan', 'Post-build Known Hosts'), ('web.lan', 'Post-build Known Hosts')]
    include = task('maintain_hosts_sync.yaml', 'Clear the post-build known_hosts warnings of those targets')
    # the sync fixed apps only (web still came back partial); targets are inventory names, compared on short name
    db.clear(include, {'_kh_fixed': ['apps.lan', 'core.lan']})
    assert db.open('maintenance') == [('web.lan', 'Post-build Known Hosts')]


def test_post_build_old_combined_row_cleared_on_rebuild(db):
    old = {'ansible.builtin.include_tasks': 'tasks/common/log_mariadb.yaml',
           'vars': {'log_table': 'maintenance', 'log_application': 'Post-build', 'log_hostname': 'apps.lan',
                    'log_type': 'Servers', 'log_subtype': 'Build', 'log_status': 'warning'}}
    db.write(old, {})
    include = task('tasks/vm/post_build.yaml',
                   "Clear this VM's old combined post-build warning (replaced by the per-step rows above)")
    db.clear(include, {'_pb_vm': {'vm_hostname': 'apps.lan'}, '_pb_name': 'apps'})
    assert db.open('maintenance') == []


# ── maintain_weekly_check.yaml: a build's UniFi Client Sync warning; scoped runs re-check every record ─────────────

def test_unifi_client_sync_cleared_when_no_drift(db):
    db.write(task('tasks/vm/post_build.yaml', 'Log the UniFi client sync warning (Needs Attention)'),
             {'controller_fqdn': CTRL})
    assert db.open('maintenance') == [(CTRL, 'UniFi Client Sync')]
    include = task('maintain_weekly_check.yaml', "Clear a build's UniFi client sync warning (every record matches)")
    assert not when(include, {'_unifi_sync': {'drift': ['apps']}})
    assert when(include, {'_unifi_sync': {'drift': []}})
    db.clear(include, {'controller_fqdn': CTRL})
    assert db.open('maintenance') == []


def test_unifi_scoped_run_rechecks_every_record():
    recheck = task('maintain_weekly_check.yaml', 'Re-check every UniFi client record after a scoped run (report only)')
    assert when(recheck, {'unifi_vm_names': 'apps', '_unifi_sync': {'drift': []}})
    assert not when(recheck, {'_unifi_sync': {'drift': []}})
    desired = task('tasks/monitoring/unifi_client_sync.yaml',
                   'Render the desired UniFi client records from vm_definitions and host_definitions')
    defs = {'vm_definitions': {k: {'vm_mac': 'AA', 'vm_ip': '10.0.0.%d' % i, 'vm_hostname': k + '.lan'}
                               for i, k in enumerate(['apps', 'core'], 1)}, 'host_definitions': {}}
    expr = desired['ansible.builtin.set_fact']['_unifi_desired']
    keys = [r['key'] for r in yaml.safe_load(render(expr, dict(defs, unifi_vm_names='apps')))]
    assert keys == ['apps']                                          # the scoped apply
    keys = [r['key'] for r in yaml.safe_load(render(expr, dict(defs, unifi_vm_names='')))]
    assert keys == ['apps', 'core']                                  # a form field left empty is no choice
    keys = [r['key'] for r in yaml.safe_load(render(expr, dict(defs, unifi_vm_names='apps'), recheck['vars']))]
    assert keys == ['apps', 'core']                                  # the re-check: every record, despite -e


# ── maintain_vm_hardware.yaml: a scoped apply + restart clears the VM's drift row ────────────────────────────────────

def test_vm_hardware_scoped_restart_clears_drift(db):
    dev = {'name': 'dev', 'vmname': 'dev', 'vmid': 105, 'node': 'pve1', 'status': 'running', 'api': 'cluster',
           'want': {'cores': 8}, 'cur': {'cores': 4}, 'diff': {'cores': 8}, 'hw_diff': {'cores': 8}, 'pending': []}
    other = dict(dev, name='apps', vmname='apps', vmid=106)
    inventory = ['dev.lan', 'apps.lan']
    log = task('maintain_vm_hardware.yaml', "Log each VM's drift state")
    play = {'maintenance_name': 'VM Hardware', 'maintenance_type': 'Appliances'}
    # weekly report-only run: both drift
    for item in pve.vm_hardware_left([dev, other], False, False, [], inventory, pve.DISK_RE, {}):
        db.write(log, dict(play, _hw_item=item))
    assert db.open('maintenance') == [('apps.lan', 'VM Hardware Drift'), ('dev.lan', 'VM Hardware Drift')]
    # -e hw_vm_names=dev -e hw_apply=true -e hw_restart=true: only dev is planned, restarted, nothing left
    for item in pve.vm_hardware_left([dev], True, True, [dev], inventory, pve.DISK_RE, {}):
        db.write(log, dict(play, _hw_item=item))
    assert db.open('maintenance') == [('apps.lan', 'VM Hardware Drift')]


# ── tasks/docker/clear_image_updates.yaml: deploy_stacks / update_systems close what the container now runs ─────────

def test_image_updates_closed_when_running_latest(db):
    rows = [('core.lan', 'grafana', '11.1.0', '11.2.0'), ('core.lan', 'postgres', '16-alpine', '17-alpine'),
            ('core.lan', 'redis', '7.2', '7.4'), ('apps.lan', 'grafana', '11.1.0', '11.2.0')]
    for h, c, cur, latest in rows:
        db.con.execute('INSERT INTO image_updates (hostname, container, current_version, latest_version,'
                       ' update_available, last_notified_version) VALUES (?, ?, ?, ?, 1, ?)', (h, c, cur, latest, latest))
    open_rows = [{'container': c, 'latest_version': latest} for h, c, cur, latest in rows if h == 'core.lan']
    ps = ['grafana|registry.example:5000/grafana/grafana:11.2.0',         # moved to the latest: closed
          'postgres|postgres:16-alpine@sha256:abc',                        # still on the old pin: stays
          'redis|redis']                                                   # rolling tag now: left to the health run
    match = task('tasks/docker/clear_image_updates.yaml', 'Match each open row with the tag its container runs now')
    done = render(match['ansible.builtin.set_fact']['_ciu_done'],
                  {'_ciu_open': {'query_result': [open_rows]}, '_ciu_ps': {'stdout_lines': ps}})
    assert done == [{'container': 'grafana', 'tag': '11.2.0'}]
    close = task('tasks/docker/clear_image_updates.yaml', 'Close the image updates that are done')
    query = close['ansible.mariadb.mariadb_query']['query'].replace('%s', '?')
    for item in done:
        args = [render(a, {'item': item, 'inventory_hostname': 'core.lan'})
                for a in close['ansible.mariadb.mariadb_query']['positional_args']]
        db.con.execute(query, args)
    assert db.open('image_updates') == [('apps.lan', 'grafana'), ('core.lan', 'postgres'), ('core.lan', 'redis')]
    # the dedup memory is untouched, and the row reads as the next health run would write it
    assert db.con.execute("SELECT current_version, latest_version, last_notified_version FROM image_updates "
                          "WHERE hostname = 'core.lan' AND container = 'grafana'").fetchone() == \
        ('11.2.0', '11.2.0', '11.2.0')
