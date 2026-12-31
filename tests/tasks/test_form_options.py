"""Options a Semaphore form passes on: what a field can send (a choice, an empty text, a typing mistake) does what it says."""

import sys

import pytest
import yaml
from test_backup_restore_tasks import Env, PLAYBOOK_BIN, ROOT, playbook_task

pytestmark = pytest.mark.skipif(not PLAYBOOK_BIN, reason='ansible-playbook not installed')


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


SCRIPTS = {'alpha': {'flags': {'src': 'a'}, 'both': {'src': 'b'}}, 'beta': {'check': {'job': 'c'}, 'both': {'src': 'b'}}}


@pytest.mark.parametrize('extra,expected', [
    ({}, {'alpha': ['both', 'flags'], 'beta': ['both', 'check']}),
    ({'user_script': 'check'}, {'alpha': [], 'beta': ['check']}),       # on one server: the other has nothing to do
    ({'user_script': 'both'}, {'alpha': ['both'], 'beta': ['both']}),
    ({'user_script': 'gone'}, None),
    ({'user_script': ''}, None),
])
def test_one_user_script_is_deployed_where_it_is(env, extra, expected):
    env.inventory.write_text(''.join('%s.test ansible_connection=local ansible_python_interpreter=%s\n' % (h, sys.executable)
                                     for h in SCRIPTS))
    play = yaml.safe_load((ROOT / 'deploy_unraid_user_scripts.yaml').read_text())[0]
    show = {'name': 'show', 'ansible.builtin.debug': {
        'msg': 'GOT {{ inventory_hostname_short }}={{ _user_scripts | map(attribute="key") | sort | join(",") }};'}}
    rc, out = env.run([playbook_task('deploy_unraid_user_scripts.yaml', 'Check that the entry exists'), show],
                      play_vars=dict(play['vars'], unraid_host_user_scripts=SCRIPTS), extra=extra, hosts='all')
    if expected is None:
        assert rc != 0 and 'Nothing was changed' in out and 'GOT' not in out, out
    else:
        assert rc == 0, out
        assert all('GOT %s=%s;' % (h, ','.join(names)) in out for h, names in expected.items()), out


@pytest.mark.parametrize('playbook,task,var,good,bad', [
    ('backup_offsite.yaml', 'Refuse a speed limit that rclone does not understand', 'bwlimit',
     ['', '10M', '1.5G', '512'], ['10 M', '10M --delete', 'fast']),
    ('verify_offsite.yaml', 'Refuse a part of the data that is not a fraction', 'verify_offsite_subset',
     ['', '1/100'], ['1', '1/0', '1/100 --no-lock']),
    ('tasks/guacamole/guacamole_sync_all.yaml', 'Refuse a confirm that is not yes', 'confirm', ['', 'yes'], ['Yes', 'delete']),
])
def test_a_typed_value_is_checked_before_anything_happens(env, playbook, task, var, good, bad):
    guard = playbook_task(playbook, task)
    # Every value in one run: the task goes over them in a loop
    guard['loop'], guard['register'], guard['ignore_errors'] = good + bad, 'seen', True
    guard['vars'] = {var: '{{ item }}', '_subset': '{{ item }}', 'remove_unmanaged': 'yes'}
    show = {'name': 'show', 'ansible.builtin.debug': {
        'msg': 'REFUSED={{ seen.results | selectattr("failed") | map(attribute="item") | join("|") }};'}}
    rc, out = env.run([guard, show])
    assert rc == 0 and 'REFUSED=%s;' % '|'.join(bad) in out, out


def test_moving_unknown_connections_needs_no_confirm_and_deleting_does():
    """remove_unmanaged alone moves them; a check meant for deleting used to refuse that."""
    def conditions(name):
        return playbook_task('tasks/guacamole/guacamole_unmanaged.yaml', name)['when']
    assert "confirm | default('') != 'yes'" in conditions('Move the orphans to the Unmanaged group')
    assert "confirm | default('') == 'yes'" in conditions('Delete orphaned connections')
