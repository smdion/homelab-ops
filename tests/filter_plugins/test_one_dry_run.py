"""There is one dry run: check mode (Dry Run in Semaphore, --check, --dry-run of semaphore_cli.py).

A second one, `-e dry_run=true`, worked in a few playbooks and was ignored by the others, which then did the work for real.
Now `dry_run=yes`, the "Dry run" field of every form, switches check mode on for the whole run (the inventory plugin), and no
playbook reads it: tests/tasks/test_dry_run_field.py.
"""

import re

import pytest
import yaml
from conftest import ROOT, render

CODE = [p for pattern in ('*.yaml', 'tasks/**/*.yaml', 'roles/**/*.yaml', 'roles/**/*.j2', 'templates/**/*.j2', 'group_vars/**/*.yaml',
                          'vars/configs/**/*.yaml', 'vars/definitions/*.yaml')
        for p in sorted(ROOT.glob(pattern))]
# Where the option is defined, and where a run that used it is recognised afterwards
DEFINED = [ROOT / 'vars/configs/semaphore_templates.yaml', ROOT / 'group_vars/all/42_semaphore.yaml']
# "dry_run": a field of Semaphore's own task table; {dry_run: a setting of an app
OPTION = re.compile(r'(?<!["{\w])dry_run\b(?!")')


def _tasks(node):
    if isinstance(node, list):
        for item in node:
            yield from _tasks(item)
    elif isinstance(node, dict):
        yield node
        for key in ('tasks', 'pre_tasks', 'post_tasks', 'block', 'rescue', 'always'):
            yield from _tasks(node.get(key))


def test_nothing_reads_a_dry_run_option():
    found = ['%s:%d' % (p.relative_to(ROOT), n) for p in CODE if p not in DEFINED
             for n, line in enumerate(p.read_text().splitlines(), 1) if OPTION.search(line)]
    assert len(CODE) > 300 and found == []


# ── Docker Stacks: a dry run stages, validates and compares in a private folder ──
DEPLOY_ONE = yaml.safe_load((ROOT / 'roles/docker_stacks/tasks/deploy_one.yaml').read_text())


@pytest.mark.parametrize('check, stage_only, simulated', [
    (True, True, False),     # dry run of a deploy: written for real, in the temp folder
    (True, False, True),     # dry run of a restore: the target would be the live folder
    (False, True, False),
    (False, False, False),
])
def test_staging_files_are_only_written_in_a_dry_run_when_they_go_to_the_private_folder(check, stage_only, simulated):
    staged = [t for t in _tasks(DEPLOY_ONE) if t.get('ansible.builtin.template', {}).get('dest', '').endswith('.new')]
    assert len(staged) == 4
    for task in staged:
        assert '_docker_stacks_stage_dir' in task['ansible.builtin.template']['dest']
        assert render(task['check_mode'], {'ansible_check_mode': check, 'docker_stacks_stage_only': stage_only}) is simulated


def test_every_live_step_of_a_deploy_is_off_when_staging():
    marker = next(i for i, t in enumerate(DEPLOY_ONE) if 'always' in t)
    live = [t for t in DEPLOY_ONE[marker + 1:] if 'ansible.builtin.set_fact' not in t]
    assert len(live) > 10
    for task in live:
        when = task['when'] if isinstance(task['when'], list) else [task['when']]
        assert 'not (docker_stacks_stage_only | bool)' in when, task['name']


def test_both_ways_to_deploy_stage_in_a_dry_run():
    play = yaml.safe_load((ROOT / 'deploy_stacks.yaml').read_text())[0]
    assert render(play['vars']['_deploy_stage_only'], {'ansible_check_mode': True}) is True
    assert render(play['vars']['_deploy_stage_only'], {'ansible_check_mode': False}) is False
    for name, value in (('deploy_stacks.yaml', '{{ _deploy_stage_only }}'), ('apply_role.yaml', '{{ ansible_check_mode }}')):
        role, = [t for t in _tasks(yaml.safe_load((ROOT / name).read_text()))
                 if t.get('ansible.builtin.include_role') == {'name': 'docker_stacks'}]
        assert role['vars']['docker_stacks_stage_only'] == value


# ── Clean-ups count with the statements they delete with ──
@pytest.mark.parametrize('name', ['maintain_run_history.yaml', 'tasks/db/clean_semaphore_history.yaml'])
def test_a_dry_run_of_a_cleanup_only_counts(name):
    tasks = [t for t in _tasks(yaml.safe_load((ROOT / name).read_text())) if 'ansible.mariadb.mariadb_query' in t]
    count, = [t for t in tasks if t['name'] == 'Count what a real run would delete']
    if name == 'maintain_run_history.yaml':
        statements = [s for key in ('_every_table', '_superseded', '_past_retention') for s in count['vars'][key]]
    else:
        statements = count['loop']
    assert len(statements) >= 2
    for item in statements:
        query = render(count['ansible.mariadb.mariadb_query']['query'], {'item': item})
        assert query.startswith('SELECT COUNT(*) AS n FROM ') and not re.search(r'\b(DELETE|TRUNCATE)\b', query), query
    for task in tasks:
        text = str(task['ansible.mariadb.mariadb_query']['query']) + str(task.get('loop', ''))
        if task is not count and re.search(r'\b(DELETE|TRUNCATE)\b|item', text):
            when = task['when'] if isinstance(task['when'], list) else [task['when']]
            assert 'not ansible_check_mode' in when and 'check_mode' not in task, task['name']


# ── Playbooks that stop a dry run where the next step needs something only a real run makes ──
STOPS = [p.name for p in sorted(ROOT.glob('*.yaml'))
         if re.search(r'meta: end_play\n +when: [^\n]*ansible_check_mode', p.read_text())]


def test_the_playbooks_that_stop_early_are_found():
    assert {'backup_offline.yaml', 'bootstrap_amp.yaml', 'build_pve.yaml', 'retire_vm.yaml'} <= set(STOPS)


@pytest.mark.parametrize('name', STOPS)
def test_a_dry_run_that_stops_early_says_so_first(name):
    for play in yaml.safe_load((ROOT / name).read_text()):
        flat = [t for t in _tasks(play.get('tasks', [])) if 'block' not in t]
        for before, task in zip([{}, *flat], flat):
            if task.get('ansible.builtin.meta') == 'end_play' and 'ansible_check_mode' in str(task.get('when')):
                # A play that a dry run skips whole has the reason in the name of its first step
                assert 'ansible.builtin.debug' in before or (not before and 'in a dry run (' in task['name']), (name, task['name'])
