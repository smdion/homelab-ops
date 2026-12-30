"""What an AMP restore leaves behind, and what it says, when a step of it fails.

The real task files against the fake AMP of tests/tasks/test_restore_safety.py.
"""
import pytest

from test_restore_safety import (  # noqa: F401
    Listener, _instances, amp, free_port, instance_archive, pre_restore_dir, started)

NAME = 'Minecraft01'


def data(env, name=NAME):
    path = env.home / '.ampdata' / 'instances' / name / 'data.txt'
    return path.read_text() if path.exists() else None


def broken_mv(env, into):
    """mv fails for a target with `into` in its path."""
    (env.bin / 'mv').write_text('#!/bin/bash\ncase "${@: -1}" in *%s*) echo "mv: no" >&2; exit 1 ;; esac\nexec /bin/mv "$@"\n' % into)
    (env.bin / 'mv').chmod(0o755)


@pytest.mark.parametrize('before', ['original', None], ids=['had-data', 'new-server'])
def test_a_full_disk_is_not_a_restore(amp, tmp_path, before):  # noqa: F811
    amp.instance('ADS01', running=True)
    if before:
        amp.instance(NAME, running=True)
    rc, out, results = amp.restore({NAME: instance_archive(tmp_path / 'a.tar.gz', NAME)}, Listener().port,
                                   {'TAR_DISK_FULL': '1'})
    assert rc == 0 and results[0]['failed'] and 'No space left' in results[0]['reason'], out
    assert data(amp) == before and pre_restore_dir(amp) == []


def test_previous_data_that_cannot_go_back_is_named_and_the_others_start(amp, tmp_path):  # noqa: F811
    amp.instance('Valheim01', running=True)
    amp.instance(NAME, running=True)
    broken_mv(amp, '/instances/')
    rc, out, results = amp.restore({NAME: instance_archive(tmp_path / 'a.tar.gz', NAME)}, Listener().port,
                                   {'TAR_DISK_FULL': '1'})
    assert rc == 0, out
    (kept,) = pre_restore_dir(amp)
    assert results[0]['reason'].startswith('THE PREVIOUS DATA WAS NOT PUT BACK, it is in '), results
    assert kept in results[0]['reason'] and 'Valheim01' in started(amp.calls())


def test_a_failed_amp_upgrade_does_not_cost_the_restore(amp, tmp_path):  # noqa: F811
    """ADS01 is off and listed first, with the name of the other one in it: only the exact name counts."""
    amp.instance('ADS01', running=False)
    rc, out, found = _instances(amp, tmp_path, Listener().port, env={'AMP_FAIL_UPGRADE': '1'}, amp_instance_filter=NAME)
    assert rc == 0 and found == {NAME: '2026-12-27', 'Valheim01': 'original'}, out
    assert 'ampinstmgr upgradeall failed' in out and pre_restore_dir(amp) == []
    assert started(amp.calls()) == [NAME]


@pytest.mark.parametrize('panel', [False, True], ids=['other-server', 'the-panel-itself'])
def test_a_panel_that_was_down_before(amp, tmp_path, panel):  # noqa: F811
    """No reason to undo the restore of another game server, but one to undo that of the panel."""
    amp.instance('ADS01', running=False)
    port = free_port()
    if panel:
        rc, out, results = amp.restore({'ADS01': instance_archive(tmp_path / 'a.tar.gz', 'ADS01')}, port,
                                       facts={'_amp_panel_was_up': False, '_amp_panel': ['ADS01']})
        assert rc == 0 and results[0]['failed'] and data(amp, 'ADS01') == 'original', out
    else:
        rc, out, found = _instances(amp, tmp_path, port, env={'AMP_PORT': str(port)}, amp_instance_filter=NAME)
        assert rc == 0 and found[NAME] == '2026-12-27', out
        assert 'the AMP panel did not answer, before the restore or after it' in out


def test_a_server_that_had_no_data_does_not_get_it_back(amp, tmp_path):  # noqa: F811
    amp.instance('ADS01', running=True)
    rc, out, results = amp.restore({NAME: instance_archive(tmp_path / 'a.tar.gz', NAME)}, Listener().port,
                                   {'AMP_FAIL_START': NAME})
    assert rc == 0 and results[0]['failed'], out
    assert 'it had no data before' in results[0]['reason'] and 'put back' not in results[0]['reason'], results
    assert data(amp) is None


def test_a_way_back_that_stops_is_not_reported_as_restored(amp, tmp_path):  # noqa: F811
    broken_mv(amp, 'failed-restore')
    rc, out, _ = _instances(amp, tmp_path, Listener().port, env={'AMP_FAIL_START': NAME}, amp_instance_filter=NAME)
    assert rc == 0 and 'the check failed and the way back stopped, the previous data is or was in' in out, out
    assert '"failed": true' in out and pre_restore_dir(amp)[0] in out


def test_servers_without_a_backup_of_that_day_are_named(amp, tmp_path):  # noqa: F811
    rc, out, found = _instances(amp, tmp_path, Listener().port, restore_date='2026-12-20')
    assert rc == 0 and found == {NAME: '2026-12-20', 'Valheim01': 'original'}, out
    assert 'no backup from 2026-12-20, so left as they are: Valheim01' in out
