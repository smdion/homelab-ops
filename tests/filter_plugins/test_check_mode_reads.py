"""Check mode (--check): the health checks read what they judge, and the sync scripts never write.

`uri`, `command` and `tempfile` are skipped in check mode unless the task says check_mode: false. A skipped read left the
next task without its data (CHECK 28, 32 and 34 failed in every dry run), and a sync script that does run in check mode
must get none of its write flags.
"""

import pytest
import yaml
from conftest import ROOT, render

CODE = sorted([*ROOT.glob('*.yaml'), *ROOT.glob('tasks/**/*.yaml'), *ROOT.glob('roles/*/tasks/*.yaml')])
# Task files that only a real run includes: the caller's `when` says so
REAL_RUNS_ONLY = {
    'tasks/backup/unifi_protect.yaml': 'tasks/backup/host.yaml',
    'tasks/config/grafana_check.yaml': 'tasks/config/deploy.yaml',   # as app_config.after
    'tasks/host/amp_first_start.yaml': 'tasks/restore/amp_new_machine.yaml',
    'tasks/pve/look_inside_vm.yaml':'rehearse_restore.yaml',
}
SYNCS = {
    'tasks/common/semaphore_templates_sync.yaml': {
        'semaphore_apply': '--apply', 'semaphore_prune': '--prune',
        'semaphore_apply_descriptions': '--apply-descriptions-only', 'semaphore_apply_objects': '--apply-objects'},
    'tasks/monitoring/beszel_sync.yaml': {
        'beszel_apply': '--apply', 'beszel_prune': '--prune', 'beszel_prune_up': '--prune-up',
        'beszel_oidc_resync': '--oidc-resync'},
}
VARS = {'playbook_dir': '/repo', 'vault_semaphore_host_url': 'http://semaphore', '_semaphore_file': {'path': '/tmp/s'},
        '_beszel_file': {'path': '/tmp/b'}, 'beszel_hub_url': 'http://beszel', 'vault_domain_ext': 'example.com'}


def _tasks(node):
    if isinstance(node, list):
        for item in node:
            yield from _tasks(item)
    elif isinstance(node, dict):
        yield node
        for key in ('tasks', 'pre_tasks', 'post_tasks', 'block', 'rescue', 'always'):
            yield from _tasks(node.get(key))


def _in_a_dry_run(node, off=False):
    """(task, off) in the order they run. off: a dry run does not get there, by the task's own `when`, a block's around it, or
    an end_play before it in the same play."""
    if isinstance(node, list):
        for item in node:
            for task, task_off in _in_a_dry_run(item, off):
                yield task, task_off
                if task.get('ansible.builtin.meta') == 'end_play' and 'ansible_check_mode' in str(task.get('when')):
                    off = True
    elif 'hosts' in node:
        yield from _in_a_dry_run([t for key in ('pre_tasks', 'tasks', 'post_tasks') for t in node.get(key) or []])
    else:
        off = off or 'not ansible_check_mode' in str(node.get('when'))
        yield node, off
        yield from _in_a_dry_run([t for key in ('block', 'rescue', 'always') for t in node.get(key) or []], off)


def _every_task():
    """(file, task, off) of every playbook, task file and role; each play on its own, a task file as a whole."""
    for path in CODE:
        doc = yaml.safe_load(path.read_text())
        if isinstance(doc, list):   # requirements.yaml is not a playbook
            for part in (doc if any('hosts' in item for item in doc) else [doc]):
                for task, off in _in_a_dry_run(part):
                    yield str(path.relative_to(ROOT)), task, off


def test_every_api_read_runs_in_check_mode():
    skipped, reads = [], 0
    for name, task, off in _every_task():
        call = task.get('ansible.builtin.uri')
        if isinstance(call, dict) and call.get('method', 'GET') == 'GET':
            reads += 1
            if not off and task.get('check_mode') is not False and name not in REAL_RUNS_ONLY:
                skipped.append('%s: %s' % (name, task['name']))
    assert reads > 50 and skipped == []


@pytest.mark.parametrize('name', sorted(REAL_RUNS_ONLY))
def test_a_file_left_out_above_is_only_used_by_real_runs(name):
    callers = {}
    for file, task, off in _every_task():
        call = str(task.get('ansible.builtin.include_tasks'))
        if name in call or (name.startswith('tasks/config/') and 'app_config.after' in call):
            callers.setdefault(file, set()).add(off)
    assert callers == {REAL_RUNS_ONLY[name]: {True}}


@pytest.mark.parametrize('path', sorted(SYNCS))
def test_sync_scripts_report_only_in_check_mode(path):
    tasks = list(_tasks(yaml.safe_load((ROOT / path).read_text())))
    for task in tasks:
        if {'ansible.builtin.tempfile', 'ansible.builtin.copy', 'ansible.builtin.file'} & set(task):
            assert task['check_mode'] is False, task['name']
    script, = [t for t in tasks if 'ansible.builtin.command' in t]
    assert script['check_mode'] is False

    def argv(check, **on):
        return render(script['ansible.builtin.command']['argv'], dict(VARS, ansible_check_mode=check, **on),
                      script['vars'])

    flags = SYNCS[path]
    report = argv(False)
    assert not set(report) & set(flags.values())
    for name, flag in flags.items():
        assert [a for a in argv(False, **{name: True}) if a not in report] == [flag]
    assert argv(True, **dict.fromkeys(flags, True)) == report
