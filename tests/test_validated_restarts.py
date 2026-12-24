"""Validated restarts (plan B4, LR-S9 / LR-S10).

1. roles/vip/files/keepalived_config_test.sh, the validate: wrapper: keepalived -t exits 5 for warnings too, so exit
   5 passes only for the two known harmless warnings in today's configs; anything else fails.
2. The real tasks (roles/vip/tasks/pve.yaml, tasks/host/ssh_hardening.yaml), run with ansible-playbook on
   localhost with stub validators and a stub systemctl/ping: a failing validator leaves the live file unchanged and
   restarts nothing; a passing one replaces the file and restarts once, then waits for the VIP.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test_backup_restore_tasks import Env, PLAYBOOK_BIN, ROOT  # noqa: F401  (PLAYBOOK_BIN drives the skip marker)

ROLE = ROOT / 'roles' / 'vip'
WRAPPER = ROLE / 'files' / 'keepalived_config_test.sh'
TRUNC = '(/etc/keepalived/keepalived.conf: Line 23) Truncating auth_pass to 8 characters'
PREEMPT = '(DOCKER_CORE) Warning - preempt delay will not work with initial state MASTER - clearing'


def stub(path, body):
    path.write_text('#!/bin/sh\n' + body)
    path.chmod(0o755)
    return path


def run_wrapper(tmp_path, rc, output):
    fake = stub(tmp_path / 'keepalived', "printf '%s\\n' \"$KA_OUT\"\nexit $KA_RC\n")
    conf = tmp_path / 'keepalived.conf'
    conf.write_text('vrrp_instance X {}\n')
    env = dict(os.environ, KEEPALIVED_BIN=str(fake), KA_OUT=output, KA_RC=str(rc))
    return subprocess.run(['sh', str(WRAPPER), str(conf)], env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize('rc,output,ok', [
    (0, '', True),
    (5, TRUNC, True),
    (5, TRUNC + '\n' + PREEMPT, True),
    (5, TRUNC + "\n(/etc/keepalived/keepalived.conf: Line 3) Unknown keyword 'bogus'", False),
    (1, 'Configuration file not found', False),
    (4, '', False),
])
def test_wrapper(tmp_path, rc, output, ok):
    p = run_wrapper(tmp_path, rc, output)
    assert (p.returncode == 0) is ok, (p.returncode, p.stdout, p.stderr)
    if not ok:
        assert 'keepalived config test' in p.stderr, p.stderr


# ── the real tasks, run for real ─────────────────────────────────────────────────────────────────────────────────

def file_tasks(path, *names):
    """The named tasks of a task file (top level), in file order, ready to drop into a test play."""
    tasks = [t for t in yaml.safe_load((ROOT / path).read_text()) if t.get('name', '').split(' — ')[0] in names
             or any(t.get('name', '').startswith(n) for n in names)]
    assert len(tasks) == len(names), [t.get('name') for t in tasks]
    for t in tasks:
        t.pop('become', None)
        for module in ('ansible.builtin.template', 'ansible.builtin.copy'):
            if module in t:                     # an unprivileged test cannot chown to root
                t[module].pop('owner', None)
                t[module].pop('group', None)
    return tasks


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    (e.dir / 'templates').symlink_to(ROOT / 'templates')
    (e.dir / 'files').symlink_to(ROOT / 'files')
    e.calls = tmp_path / 'calls.log'
    stub(e.bin / 'systemctl', 'echo "systemctl $*" >> "%s"\n' % e.calls)
    stub(e.bin / 'ping', 'echo "ping $*" >> "%s"\nexit 0\n' % e.calls)
    return e


def calls(e):
    return e.calls.read_text().splitlines() if e.calls.exists() else []


KEEPALIVED_VARS = {
    'pve_vrrp_instance': 'PVE_VIP', 'pve_vrrp_interface': 'vmbr0', 'pve_vrrp_router_id': 51,
    'vault_pve_vrrp_priorities': {'localhost': 150}, 'vault_pve_vrrp_password': 'testpass',
    'vault_pve_vip': '192.0.2.10', 'pve_vip_cidr': 24, 'keepalived_vip_wait_seconds': 4,
}


def run_keepalived(e, tmp_path, validator_rc):
    conf = tmp_path / 'live-keepalived.conf'
    conf.write_text('# the old live config\n')
    validator = stub(tmp_path / 'validator', 'exit %d\n' % validator_rc)
    tasks = file_tasks('roles/vip/tasks/pve.yaml', 'Template keepalived config',
                       'Restart keepalived (one node at a time) and wait for the VIP')
    # Outside the role, a bare src would not resolve to the role's templates/: point it there.
    tasks[0]['ansible.builtin.template']['src'] = str(ROLE / 'templates' / 'keepalived.conf.j2')
    rc, out = e.run(tasks, play_vars=dict(KEEPALIVED_VARS, keepalived_conf_path=str(conf),
                                          keepalived_config_test_bin=str(validator)))
    return rc, out, conf


def test_keepalived_failing_validator_means_no_restart(env, tmp_path):
    rc, out, conf = run_keepalived(env, tmp_path, validator_rc=1)
    assert rc != 0, out
    assert 'failed to validate' in out, out
    assert conf.read_text() == '# the old live config\n'
    assert calls(env) == [], calls(env)


def test_keepalived_passing_validator_restarts_once_and_waits_for_the_vip(env, tmp_path):
    rc, out, conf = run_keepalived(env, tmp_path, validator_rc=0)
    assert rc == 0, out
    assert 'vrrp_instance PVE_VIP' in conf.read_text()
    log = calls(env)
    assert log[0] == 'systemctl restart keepalived', log
    assert any(c.startswith('ping') and '192.0.2.10' in c for c in log), log
    assert sum(c == 'systemctl restart keepalived' for c in log) == 1, log


def test_keepalived_vip_not_back_fails_the_node(env, tmp_path):
    stub(env.bin / 'ping', 'echo "ping $*" >> "%s"\nexit 1\n' % env.calls)
    rc, out, _ = run_keepalived(env, tmp_path, validator_rc=0)
    assert rc != 0, out
    assert 'did not answer within 4 s' in out, out


def test_sshd_failing_validator_means_no_restart(env, tmp_path):
    cfg = tmp_path / 'sshd_config'
    cfg.write_text('PermitRootLogin yes\nPasswordAuthentication yes\n')
    sshd = stub(tmp_path / 'sshd', 'exit 255\n')
    tasks = file_tasks('tasks/host/ssh_hardening.yaml', 'Harden SSH configuration',
                       'Restart SSH, one host at a time', 'Wait for SSH after the restart')
    rc, out = env.run(tasks, play_vars={'sshd_bin': str(sshd), 'sshd_config_path': str(cfg)})
    assert rc != 0, out
    assert 'failed to validate' in out, out
    assert cfg.read_text() == 'PermitRootLogin yes\nPasswordAuthentication yes\n'
    assert 'TASK [Restart SSH' not in out, out       # the play stops at the failed validation: no restart task runs
    assert calls(env) == [], calls(env)


def test_sshd_passing_validator_edits_the_file(env, tmp_path):
    cfg = tmp_path / 'sshd_config'
    cfg.write_text('PermitRootLogin yes\n')
    sshd = stub(tmp_path / 'sshd', 'grep -q "PermitRootLogin" "$3" && exit 0 || exit 1\n')
    tasks = file_tasks('tasks/host/ssh_hardening.yaml', 'Harden SSH configuration')
    rc, out = env.run(tasks, play_vars={'sshd_bin': str(sshd), 'sshd_config_path': str(cfg)})
    assert rc == 0, out
    text = cfg.read_text()
    assert 'PermitRootLogin prohibit-password' in text and 'PasswordAuthentication no' in text, text
    assert Path(cfg).exists()
