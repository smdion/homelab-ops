"""Validated restarts (plan B4, LR-S9 / LR-S10).

1. roles/vip/files/keepalived_config_test.sh, the validate: wrapper: keepalived -t exits 5 for warnings too, so exit
   5 passes only for the two known harmless warnings in today's configs; anything else fails.
2. The real tasks (roles/vip/tasks/pve.yaml, roles/base/tasks/ssh.yaml), run with ansible-playbook on
   localhost with stub validators and stub commands: a failing validator leaves the live file unchanged and restarts
   nothing. The keepalived tasks run on three nodes: one restart at a time, stopping at the first node that is not
   healthy, which goes back to its old config.
"""
import os
import shutil
import subprocess
import sys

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
    'vip_flavor': 'pve', 'vip_instance': 'PVE_VIP', 'vip_interface': 'vmbr0', 'vip_router_id': 51, 'vip_priority': 100,
    'vip_state': 'MASTER', 'vip_password': 'testpass', 'vip_address': '192.0.2.10', 'vip_cidr': 24, 'vip_wait_seconds': 10,
}


NODES = ('n1', 'n2', 'n3')
OLD = '# the old live config\n'


def run_keepalived(e, tmp_path, states, validator_rc=0, changed=NODES, ping_rc=0):
    """The real pve.yaml on three nodes. states: what each node's keepalived logs last on the NEW config ('' = nothing,
    'dead' = not running). Only the package, the service and file owners are left out. Returns rc, output, the config
    files and the nodes restarted, in order."""
    role = tmp_path / 'roles' / 'vip'
    shutil.copytree(ROLE, role)
    main = role / 'tasks' / 'pve.yaml'
    tasks = [t for t in yaml.safe_load(main.read_text())
             if not {'ansible.builtin.apt', 'ansible.builtin.service'} & set(t) and 'config test' not in t['name']]
    tasks[0]['ansible.builtin.template'].pop('owner')
    tasks[0]['ansible.builtin.template'].pop('group')
    turn = role / 'tasks' / 'pve_restart_node.yaml'
    turn_tasks = yaml.safe_load(turn.read_text())
    for task in tasks + turn_tasks:                       # sudo would drop the stubs from PATH
        task.pop('become', None)
    turn.write_text(yaml.safe_dump(turn_tasks, sort_keys=False))
    for task in tasks[-1]['block']:                       # no systemd here: the same restart through the stub
        if task.pop('ansible.builtin.systemd', None):
            task['ansible.builtin.command'] = 'systemctl restart keepalived'
    main.write_text(yaml.safe_dump(tasks, sort_keys=False))

    confs, hosts = {}, {}
    for node in NODES:
        confs[node] = tmp_path / node / 'keepalived.conf'
        confs[node].parent.mkdir()
        confs[node].write_text(OLD)
        hosts[node] = {'vip_keepalived_conf_path': str(confs[node]), 'state': states.get(node, 'BACKUP')}
    stub(e.bin / 'sleep', 'exit 0\n')
    stub(e.bin / 'ip', '[ "$STATE" = MASTER ] && echo "2: vmbr0 inet 192.0.2.10/24 scope global"\nexit 0\n')
    stub(e.bin / 'ping', 'exit %d\n' % ping_rc)
    stub(e.bin / 'journalctl', '[ -z "$STATE" ] || printf "(X) Entering BACKUP STATE (init)\\n(X) Entering $STATE STATE\\n"\n')
    stub(e.bin / 'systemctl', 'case "$1" in restart) echo "$NODE" >> "%s";; is-active) [ "$STATE" != dead ];; esac\n' % e.calls)
    inventory = tmp_path / 'nodes.yaml'
    inventory.write_text(yaml.safe_dump({'all': {'hosts': hosts, 'vars': {
        'ansible_connection': 'local', 'ansible_python_interpreter': sys.executable}}}))
    play = tmp_path / 'vip.yaml'
    play.write_text(yaml.safe_dump([{
        'name': 'vip', 'hosts': 'all', 'gather_facts': False,
        'vars': dict(KEEPALIVED_VARS, vip_config_test_bin=str(stub(tmp_path / 'validator', 'exit %d\n' % validator_rc))),
        'environment': {'NODE': '{{ inventory_hostname }}', 'STATE': '{{ state }}'},
        'tasks': [
            {'name': 'Role', 'ansible.builtin.include_role': {'name': 'vip', 'tasks_from': 'pve'},
             'when': 'inventory_hostname in %r' % list(changed)}]}], sort_keys=False))
    p = subprocess.run([PLAYBOOK_BIN, '-i', str(inventory), str(play)], cwd=tmp_path, env=e.env, capture_output=True,
                       text=True, timeout=120, check=False)
    for node in NODES if validator_rc == 0 else ():
        assert [f.name for f in confs[node].parent.iterdir()] == ['keepalived.conf'], 'a copy with the password is left'
    return p.returncode, p.stdout + p.stderr, {n: c.read_text() for n, c in confs.items()}, calls(e)


def test_keepalived_failing_validator_means_no_restart(env, tmp_path):
    rc, out, confs, restarts = run_keepalived(env, tmp_path, {}, validator_rc=1)
    assert rc != 0 and 'failed to validate' in out, out
    assert set(confs.values()) == {OLD} and restarts == [], restarts


def test_keepalived_healthy_nodes_restart_once_each_in_order(env, tmp_path):
    rc, out, confs, restarts = run_keepalived(env, tmp_path, {'n1': 'MASTER'})
    assert rc == 0, out
    assert restarts == ['n1', 'n2', 'n3']
    assert all('vrrp_instance PVE_VIP' in c for c in confs.values())


@pytest.mark.parametrize('state', ['FAULT', '', 'dead'])
def test_keepalived_first_bad_node_stops_the_rest_and_all_keep_the_old_config(env, tmp_path, state):
    """The VIP answers all the time here (another node holds it): the check must be about the node itself."""
    rc, out, confs, restarts = run_keepalived(env, tmp_path, {'n1': state})
    assert rc != 0 and 'keepalived is not healthy' in out, out
    assert restarts == ['n1', 'n1'], 'once on the new config, once back on the old one'
    assert set(confs.values()) == {OLD}
    assert out.count('"msg": "not restarted, old config kept') == 2, out


def test_keepalived_a_later_bad_node_leaves_the_earlier_ones_on_the_new_config(env, tmp_path):
    rc, out, confs, restarts = run_keepalived(env, tmp_path, {'n1': 'MASTER', 'n2': 'FAULT'})
    assert rc != 0, out
    assert restarts == ['n1', 'n2', 'n2']
    assert 'vrrp_instance' in confs['n1'] and confs['n2'] == confs['n3'] == OLD


def test_keepalived_backup_node_with_no_vip_anywhere_is_not_healthy(env, tmp_path):
    rc, out, _, restarts = run_keepalived(env, tmp_path, {}, ping_rc=1)
    assert rc != 0 and restarts == ['n1', 'n1'], out


def test_keepalived_nodes_outside_the_role_take_no_part(env, tmp_path):
    """maintain_pve.yaml includes the role for some hosts of its play only."""
    rc, out, confs, restarts = run_keepalived(env, tmp_path, {}, changed=('n2', 'n3'))
    assert rc == 0 and restarts == ['n2', 'n3'] and confs['n1'] == OLD, out


SSH_TASKS = 'roles/base/tasks/ssh.yaml'


def sshd_vars(sshd, cfg):
    return {**yaml.safe_load((ROOT / 'roles/base/defaults/main.yaml').read_text()),
            'base_sshd_bin': str(sshd), 'base_sshd_config_path': str(cfg),
            'base_sshd_dropin_path': str(cfg.parent / '10-homelab.conf')}


@pytest.mark.parametrize('live_done', [False, True])
def test_unraid_hardens_both_files_and_reloads_only_for_the_live_one(env, tmp_path, live_done):
    """The real tasks of the base role (unraid_access): the boot copy is created here, so it changes in both cases."""
    boot, live = tmp_path / 'boot_sshd_config', tmp_path / 'live_sshd_config'
    want = ['PermitRootLogin prohibit-password', 'PasswordAuthentication no', 'PubkeyAcceptedAlgorithms +ssh-rsa',
            'AllowUsers root ansible']
    live.write_text('\n'.join(want if live_done else ['#PermitRootLogin yes', 'AllowUsers root']) + '\n')
    sshd = stub(tmp_path / 'sshd', 'exit 0\n')
    role = env.dir / 'roles' / 'base'
    shutil.copytree(ROOT / 'roles' / 'base', role)
    for name in ('sshd_config.yaml', 'unraid_access.yaml'):
        text = (role / 'tasks' / name).read_text().replace('  become: true\n', '')
        (role / 'tasks' / name).write_text(text.replace('kill -HUP $(cat /var/run/sshd.pid)', 'systemctl reload sshd'))
    tasks = yaml.safe_load((role / 'tasks' / 'unraid_access.yaml').read_text())
    names = [t['name'] for t in tasks]
    (role / 'tasks' / 'unraid_access.yaml').write_text(yaml.safe_dump(
        tasks[names.index('Harden SSH in the boot sshd_config'):names.index('Wait for SSH after the sshd reload')]))
    rc, out = env.run([{'name': 'Role', 'ansible.builtin.include_role': {'name': 'base', 'tasks_from': 'unraid_access'}}],
                      play_vars={'base_sshd_bin': str(sshd), 'base_sshd_config_path': str(live),
                                 'base_unraid_boot_sshd_config_path': str(boot)})
    assert rc == 0, out
    assert sorted(boot.read_text().splitlines()) == sorted(live.read_text().splitlines()) == sorted(want)
    assert calls(env) == ([] if live_done else ['systemctl reload sshd'])


def test_sshd_failing_validator_means_no_restart(env, tmp_path):
    cfg = tmp_path / 'sshd_config'
    dropin = tmp_path / '10-homelab.conf'
    dropin.write_text('# the old file\n')
    sshd = stub(tmp_path / 'sshd', 'exit 255\n')
    tasks = file_tasks(SSH_TASKS, 'Write the SSH hardening', 'Restart SSH, one host at a time',
                       'Wait for SSH after the restart')
    rc, out = env.run(tasks, play_vars=sshd_vars(sshd, cfg))
    assert rc != 0, out
    assert 'failed to validate' in out, out
    assert dropin.read_text() == '# the old file\n'
    assert 'TASK [Restart SSH' not in out, out       # the play stops at the failed validation: no restart task runs
    assert calls(env) == [], calls(env)


def test_sshd_hardening_is_one_file_and_the_main_one_stays(env, tmp_path):
    cfg = tmp_path / 'sshd_config'
    cfg.write_text('PermitRootLogin yes\n')
    sshd = stub(tmp_path / 'sshd', 'grep -q "PermitRootLogin" "$3" && exit 0 || exit 1\n')
    rc, out = env.run(file_tasks(SSH_TASKS, 'Write the SSH hardening'), play_vars=sshd_vars(sshd, cfg))
    assert rc == 0, out
    lines = [line for line in (tmp_path / '10-homelab.conf').read_text().splitlines() if not line.startswith('#')]
    assert lines == ['PermitRootLogin prohibit-password', 'PasswordAuthentication no', 'PubkeyAcceptedAlgorithms +ssh-rsa']
    assert cfg.read_text() == 'PermitRootLogin yes\n'


@pytest.mark.parametrize('passwords,root,ok', [
    ('no', 'without-password', True),
    ('no', 'prohibit-password', True),
    ('no', 'no', True),
    ('yes', 'without-password', False),
    ('no', 'yes', False),
])
def test_sshd_check_reads_what_is_in_force(env, tmp_path, passwords, root, ok):
    """Another file can override ours, so the check asks sshd, not the file."""
    cfg = tmp_path / 'sshd_config'
    cfg.write_text('PermitRootLogin prohibit-password\nPasswordAuthentication no\n')
    sshd = stub(tmp_path / 'sshd', f'[ "$1" = -T ] || exit 9\n'
                f'echo "port 22"\necho "permitrootlogin {root}"\necho "passwordauthentication {passwords}"\n')
    tasks = file_tasks(SSH_TASKS, 'Check that sshd accepts no passwords and root only by key')
    rc, out = env.run(tasks, play_vars=sshd_vars(sshd, cfg))
    assert (rc == 0) is ok, out
    if not ok:
        assert 'another file overrides' in out, out
