"""tasks/backup/amp.yaml: after the backup only the game servers that were running are started again (roadmap G10, WT 19).

The real task files run against the fake AMP of tests/tasks/test_restore_safety.py.
"""

import getpass
import json

import pytest

from test_restore_safety import AMP, AmpEnv, free_port, include, started


@pytest.fixture
def amp(tmp_path):
    env = AmpEnv(tmp_path)
    env.instance('ADS01', running=True)
    env.instance('Minecraft01', running=True)
    env.instance('Valheim01', running=False)          # stopped on purpose
    return env


def backup(amp, extra=None, env=None):
    tmp, base = amp.home.parent / 'tmp', amp.home.parent / 'backup'
    tmp.mkdir()
    base.mkdir()
    tasks = [include('tasks/backup/amp.yaml'),
             {'ansible.builtin.debug': {'msg': "OUT:{{ {'results': _amp_backup_results, 'failed': backup_failed,"
                                               " 'cleanup': _backup_cleanup_failed | default('')} | to_json }}"}}]
    play_vars = {'amp_home': str(amp.home), 'amp_user': getpass.getuser(), 'amp_web_port': free_port(),
                 '_amp_backup_results': [], 'backup_tmp_dir': str(tmp), 'backup_base_dir': str(base),
                 'backup_name': 'AMP', 'backup_url': '', 'discord_color_failure': 1, 'discord_icon_default': '',
                 'discord_thumbnail_default': '', 'amp_backup_port_timeout': 1, 'amp_backup_start_retries': 1,
                 'amp_backup_start_delay': 0}
    rc, out = amp.run(tasks, play_vars=play_vars, extra=extra, env=env, gather=True)
    found = [json.loads(json.loads(line.split('"msg": ', 1)[1])[len('OUT:'):])
             for line in out.splitlines() if '"msg": "OUT:' in line]
    return rc, out, (found or [None])[0], sorted(p.name for p in base.rglob('*.tar.gz'))


def test_a_stopped_server_is_backed_up_and_stays_stopped(amp):
    rc, out, result, archives = backup(amp)
    assert rc == 0, out
    assert (result['failed'], result['cleanup']) == (False, ''), out
    assert len(archives) == 3, archives
    assert started(amp.calls()) == ['ADS01', 'Minecraft01']
    assert ['ampinstmgr', 'startall'] not in amp.calls()
    assert json.loads(amp.state.read_text()) == {'ADS01': True, 'Minecraft01': True, 'Valheim01': False}


def test_a_filtered_backup_leaves_the_other_servers_alone(amp):
    rc, out, result, archives = backup(amp, extra={'amp_instance_filter': 'Minecraft01'})
    assert rc == 0, out
    assert len(archives) == 1, archives
    assert started(amp.calls()) == ['Minecraft01']
    assert not [c for c in amp.calls() if c[0] == 'tmux'], 'it would kill the servers that are still running'
    assert json.loads(amp.state.read_text()) == {'ADS01': True, 'Minecraft01': True, 'Valheim01': False}


def test_a_server_that_does_not_come_back_fails_the_run_but_not_its_backup(amp):
    rc, out, result, archives = backup(amp, env={'AMP_FAIL_START': 'Minecraft01'})
    assert rc == 0, out
    assert result['failed'] is False
    assert result['cleanup'] == 'start Minecraft01 again'
    assert len(archives) == 3, archives


def test_an_unreadable_status_list_stops_before_anything_is_stopped(amp):
    broken = AMP.replace("elif cmd == 'list':", "elif cmd == 'list' and not sys.exit(1):")
    (amp.bin / 'ampinstmgr').write_text((amp.bin / 'ampinstmgr').read_text().replace(AMP, broken))
    rc, out, result, archives = backup(amp)
    assert rc != 0
    assert 'cannot tell which ones run' in out
    assert not [c for c in amp.calls() if c[1] == 'StopInstance']
    assert archives == []
