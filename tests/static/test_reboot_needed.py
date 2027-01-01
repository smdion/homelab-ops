"""tasks/host/reboot_needed.yaml: Ceph services that still run the files from before an update need the reboot.

Installing Ceph's packages restarts no service. The check's own script runs here against real processes that carry the
name of a Ceph service.
"""
import shutil
import subprocess
from pathlib import Path

import jinja2
import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TASKS = {t['name']: t for t in yaml.safe_load((ROOT / 'tasks/host/reboot_needed.yaml').read_text())}
SCRIPT = TASKS['Check whether Ceph still runs the version from before an update']['ansible.builtin.shell']
FACTS = TASKS['Set reboot-needed flag and reason']['ansible.builtin.set_fact']


@pytest.fixture
def service(tmp_path):
    """A process called ceph-osd, started from a file of its own."""
    program = tmp_path / 'ceph-osd'
    shutil.copy(shutil.which('sleep'), program)
    process = subprocess.Popen([program, '60'])
    yield program
    process.kill()
    process.wait()


def _stale():
    done = subprocess.run(['sh', '-c', SCRIPT], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    return done.stdout.split()


def test_a_service_on_its_installed_file_is_fine(service):
    assert 'ceph-osd' not in _stale()


def test_a_service_whose_file_was_replaced_is_named(service):
    new = service.with_name('new')
    shutil.copy(shutil.which('sleep'), new)
    new.rename(service)   # what a package update does
    assert 'ceph-osd' in _stale()


@pytest.mark.parametrize('kernel, ceph, marker, needed, reason', [
    ('', [], False, False, ''),
    ('', ['ceph-mon', 'ceph-osd'], False, True,
     'Ceph still runs the version from before its update (ceph-mon, ceph-osd)'),
    ('7.0.14-36-pve -> 7.0.14-37-pve', ['ceph-osd'], False, True, '7.0.14-36-pve -> 7.0.14-37-pve'),
    ('', [], True, True, 'required by package updates'),
    ('', None, True, True, 'required by package updates'),   # not a cluster node: the check is skipped
])
def test_the_reason(kernel, ceph, marker, needed, reason):
    values = {'_kernel_stale': {'stdout': kernel}, '_reboot_required_file': {'stat': {'exists': marker}},
              '_ceph_stale': {'skipped': True} if ceph is None else {'stdout': '\n'.join(ceph), 'stdout_lines': ceph}}
    env = jinja2.Environment()
    assert env.from_string(FACTS['_reboot_needed']).render(values).strip() == str(needed)
    assert env.from_string(FACTS['_reboot_reason']).render(values).strip() == reason
