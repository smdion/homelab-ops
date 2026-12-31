"""The choices that delete or set back a machine, or delete Semaphore jobs: nothing happens without the right name typed.

They are fields of a form since 2026-12-31, so a wrong click must not be enough:
  - build_ubuntu.yaml and bootstrap_amp.yaml: vm_state=absent (delete) and revert want the name of the VM in confirm;
  - a vm_state that does not exist is refused, or it would build;
  - a restore test takes only a stack or an app of the machine it tests;
  - vm_index is one of the test slots;
  - dr_rebuild.yaml restores a whole machine, never one app;
  - deploy_semaphore_templates.yaml deletes jobs only with confirm=delete.
"""

from pathlib import Path

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, include, playbook_task

ROOT = Path(__file__).resolve().parents[2]
UBUNTU, AMP = 'build_ubuntu.yaml', 'bootstrap_amp.yaml'

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def _pre_tasks(playbook, play, first, last):
    """The pre_tasks of a play from the one called `first` up to and including `last`."""
    tasks = next(p for p in yaml.safe_load((ROOT / playbook).read_text()) if p['name'] == play)['pre_tasks']
    names = [t['name'] for t in tasks]
    return tasks[names.index(first):names.index(last) + 1]


def _ubuntu(env, **extra):
    guards = _pre_tasks(UBUNTU, 'Manage Ubuntu VM on Proxmox', 'Refuse a choice without a value', 'Refuse a snapshot without a usable name')
    facts = {'vm_definitions': {'core': {}, 'test-vm': {}}, 'stack_roles': {'core': ['authentik', 'proxy'], 'apps': ['mealie']},
             'app_definitions': {'authentik': {'stack': 'authentik'}, 'mealie': {'stack': 'mealie'}, 'sonarr': {}}}
    return env.run(guards, play_vars=facts, extra=extra)


@pytest.mark.parametrize('extra,word', [
    ({'vm_name': 'core'}, None),
    ({'vm_name': 'core', 'vm_state': 'present', 'bootstrap_upgrade': 'yes'}, None),
    ({'vm_name': 'core', 'vm_state': 'absent', 'confirm': 'core'}, None),
    ({'vm_name': 'core', 'vm_state': 'snapshot', 'snapshot_name': 'before-update'}, None),
    ({'vm_name': 'core', 'vm_state': 'revert', 'snapshot_name': 'before-update', 'confirm': 'core'}, None),
    ({'vm_name': 'core', 'vm_state': 'absent'}, 'deletes the VM core'),
    ({'vm_name': 'core', 'vm_state': 'absent', 'confirm': 'yes'}, 'deletes the VM core'),
    ({'vm_name': 'core', 'vm_state': 'absent', 'confirm': 'test-vm'}, 'deletes the VM core'),
    ({'vm_name': 'core', 'vm_state': 'revert', 'snapshot_name': 'before-update'}, 'throws away everything since'),
    ({'vm_name': 'core', 'vm_state': 'revert', 'confirm': 'core'}, 'needs snapshot_name'),
    ({'vm_name': 'core', 'vm_state': 'snapshot', 'snapshot_name': '../x'}, 'needs snapshot_name'),
    ({'vm_name': 'core', 'vm_state': 'delete', 'confirm': 'core'}, 'is not one of absent'),
    ({'vm_name': 'core', 'vm_state': ''}, 'vm_state was given without a value'),
])
def test_ubuntu_deletes_or_reverts_only_the_vm_that_is_typed(env, extra, word):
    rc, out = _ubuntu(env, **extra)
    assert (rc == 0) is (word is None), out
    assert word is None or word in ' '.join(out.split()), out


@pytest.mark.parametrize('extra,word', [
    ({'role': 'core', 'stack': 'proxy'}, None),
    ({'role': 'core', 'restore_app': 'authentik', 'allow_missing': 'proxy'}, None),
    ({'role': 'core', 'restore_app': 'mealie'}, 'the app mealie is not in the Docker stacks of core'),
    ({'role': 'core', 'restore_app': 'sonarr'}, 'the app sonarr is not in'),
    ({'role': 'core', 'stack': 'mealie'}, 'the stack mealie is not in'),
    ({'stack': 'proxy'}, 'this run has none'),
    ({'skip_dbs': 'authentik'}, 'this run has none'),
])
def test_a_restore_test_takes_only_what_the_machine_has(env, extra, word):
    rc, out = _ubuntu(env, vm_name='test-vm', **extra)
    assert (rc == 0) is (word is None), out
    assert word is None or word in ' '.join(out.split()), out


def test_ubuntu_checks_before_it_asks_proxmox():
    names = [t['name'] for t in yaml.safe_load((ROOT / UBUNTU).read_text())[0]['pre_tasks']]
    assert names.index('Refuse to delete or revert a VM whose name is not confirmed') < \
        names.index('Resolve PVE API endpoint for target node')


@pytest.mark.parametrize('extra,ok', [
    ({'confirm': 'yes'}, True), ({'confirm': 'yes', 'vm_state': 'present'}, True), ({'confirm': 'amp', 'vm_state': 'absent'}, True),
    ({}, False), ({'confirm': 'amp'}, False), ({'confirm': 'yes', 'vm_state': 'absent'}, False), ({'vm_state': 'absent'}, False),
])
def test_amp_is_deleted_only_when_its_name_is_typed(env, extra, ok):
    guards = _pre_tasks(AMP, 'Provision AMP VM on Proxmox', 'Assert safety gate', 'Refuse to delete the VM when its name is not confirmed')
    rc, out = env.run(guards, extra=extra)
    assert (rc == 0) is ok, out


def test_amp_refuses_an_unknown_action_before_anything_else(env):
    first = yaml.safe_load((ROOT / AMP).read_text())[0]['pre_tasks']
    assert [t['name'] for t in first][:2] == ['Refuse a choice without a value', 'Refuse an action that does not exist']
    rc, out = env.run(first[:2], extra={'vm_state': 'delete'})
    assert rc != 0 and 'is not absent' in out


@pytest.mark.parametrize('slot,ok', [('0', True), (9, True), ('10', False), ('-1', False), ('x', False), ('', False)])
def test_a_test_slot_is_one_that_exists(env, slot, ok):
    rc, out = env.run([include('tasks/vm/resolve_test_vm_index.yaml')], extra={'vm_index': slot, 'vm_test_slot_count': 10})
    assert (rc == 0) is ok, out


@pytest.mark.parametrize('vmid,extra,tries', [
    (1300, {}, True), (1309, {}, True), (1299, {}, False), (1310, {}, False), (1300, {'_gi_mismatch': True}, False),
])
def test_only_a_test_vm_is_stopped_after_a_failed_run(env, vmid, extra, tries):
    """No Proxmox answers here, so a try is a failure that the task ignores."""
    pve = {'api_host': '127.0.0.1', 'api_user': 'u', 'api_token_id': 't', 'api_token_secret': 's'}
    rc, out = env.run([include('tasks/vm/free_test_slot.yaml')], extra={
        '_pve': pve, '_vm': {'vm_id': vmid}, '_vm_resolved_node': 'n', 'vm_test_slot_base': 1300, 'vm_test_slot_count': 10, **extra})
    assert rc == 0 and ('...ignoring' in out) is tries, out


def test_a_dr_rebuild_is_never_for_one_app(env):
    task = playbook_task('dr_rebuild.yaml', 'Refuse a rebuild for a single app')
    assert env.run([task])[0] == 0
    rc, out = env.run([task], extra={'restore_app': 'authentik'})
    assert rc != 0 and 'Restore — App [Production]' in ' '.join(out.split())


@pytest.mark.parametrize('extra,check,ok', [
    ({}, False, True), ({'semaphore_prune': 'no'}, False, True), ({'semaphore_prune': 'yes', 'confirm': 'delete'}, False, True),
    ({'semaphore_prune': 'yes'}, True, True), ({'semaphore_prune': 'yes'}, False, False),
    ({'semaphore_prune': 'yes', 'confirm': 'yes'}, False, False),
])
def test_jobs_are_deleted_only_with_the_word_typed(env, extra, check, ok):
    task = playbook_task('deploy_semaphore_templates.yaml', 'Refuse to delete jobs without a confirmation')
    rc, out = env.run([task], extra=dict({'semaphore_apply': 'true'}, **extra), check=check)
    assert (rc == 0) is ok, out
