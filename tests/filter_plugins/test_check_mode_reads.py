"""Check mode (--check): the health checks read what they judge, and the sync scripts never write.

`uri`, `command` and `tempfile` are skipped in check mode unless the task says check_mode: false. A skipped read left the
next task without its data (CHECK 28, 32 and 34 failed in every dry run), and a sync script that does run in check mode
must get none of its write flags.
"""

import pytest
import yaml
from conftest import ROOT, render

HEALTH = sorted((ROOT / 'tasks' / 'health').glob('*.yaml')) + [ROOT / 'maintain_ansible.yaml']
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


@pytest.mark.parametrize('path', HEALTH, ids=lambda p: p.name)
def test_health_reads_run_in_check_mode(path):
    skipped = [t['name'] for t in _tasks(yaml.safe_load(path.read_text()))
               if t.get('ansible.builtin.uri', {}).get('method') == 'GET' and t.get('check_mode') is not False]
    assert skipped == []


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
