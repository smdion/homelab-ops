"""Kometa's config folder: files/kometa/, copied by the media_tools stack deploy (copy_files), with every placeholder of
config.yml filled by an environment variable of the container."""
import os
import re
import shutil
import subprocess
from pathlib import Path

import yaml

from test_backup_restore_tasks import PLAYBOOK_BIN

ROOT = Path(__file__).resolve().parents[2]
KOMETA = yaml.safe_load((ROOT / 'vars/definitions/container_definitions.yaml').read_text())['container_definitions']['kometa']
CONFIG = ROOT / 'files' / 'kometa' / 'config.yml'


def test_every_placeholder_has_its_environment_variable():
    """Kometa sets a value whose <<name>> has no KOMETA_NAME variable to nothing, without failing."""
    body = '\n'.join(line for line in CONFIG.read_text().splitlines() if not line.lstrip().startswith('#'))
    names = set(re.findall(r'<<(\w+)>>', body))
    assert names == {'plexurl', 'plextoken', 'tmdbkey', 'mdblistkey'}
    for name in names:
        var = 'KOMETA_' + name.upper()
        assert var in KOMETA['env'] and KOMETA['compose']['environment'][var] == '${%s}' % var
    assert '{{' not in body                          # copied as it is, not rendered


def test_every_config_path_is_in_the_copied_folder():
    (entry,) = KOMETA['copy_files']
    assert entry == {'src': 'files/kometa/', 'dest': '${APPSDIR}/kometa/', 'restart': False}
    assert '${APPSDIR}/kometa:/config' in KOMETA['compose']['volumes']
    paths = re.findall(r'file: *(?:/)?(config/(?:metadata|overlays)/\S+)', CONFIG.read_text())
    assert paths
    for path in paths:
        assert (CONFIG.parent / path.removeprefix('config/')).is_file(), path


def test_folder_copy_keeps_what_kometa_wrote(tmp_path):
    """The role's own tasks on the real folder: the files land in place, Kometa's own files stay, and a second run from
    a checkout with new file times changes nothing."""
    tasks = yaml.safe_load((ROOT / 'roles/docker_stacks/tasks/deploy_one.yaml').read_text())
    chosen = [t for t in tasks if t.get('name', '').startswith(
        ('Create directories for repo files', 'Copy repo files', 'Sync repo folders'))]
    assert len(chosen) == 3
    for task in chosen:                              # an unprivileged test cannot chown
        task.pop('become')
        for module in ('ansible.builtin.copy', 'ansible.builtin.file'):
            task.get(module, {}).pop('owner', None)
            task.get(module, {}).pop('group', None)
    sync = chosen[2]['ansible.posix.synchronize']
    sync['rsync_opts'] = [o for o in sync['rsync_opts'] if not o.startswith('--chown')]
    sync.update(owner=False, group=False)
    shutil.copytree(CONFIG.parent, tmp_path / 'files' / 'kometa', copy_function=shutil.copyfile)
    target = tmp_path / 'apps' / 'kometa'
    target.mkdir(parents=True)
    (target / 'config.cache').write_text('kometa')
    play = tmp_path / 'play.yaml'
    play.write_text(yaml.safe_dump([{
        'name': 'copy', 'hosts': 'localhost', 'gather_facts': False, 'tasks': chosen,
        'vars': {'docker_appsdir': str(tmp_path / 'apps'), '_current_stack': 'media_tools', 'docker_stacks_stage_only': False,
                 '_docker_stacks_copy_files': KOMETA['copy_files']}}], sort_keys=False))

    def run():
        proc = subprocess.run([PLAYBOOK_BIN, '-i', 'localhost,', '-c', 'local', str(play)], capture_output=True,
                              text=True, cwd=tmp_path, timeout=120, check=False)
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return proc.stdout

    assert 'changed=1 ' in run()
    copied = {p.relative_to(target) for p in target.rglob('*') if p.is_file()}
    source = {p.relative_to(CONFIG.parent) for p in CONFIG.parent.rglob('*') if p.is_file()}
    assert copied == source | {Path('config.cache')}
    for path in (tmp_path / 'files').rglob('*'):
        os.utime(path, (1, 1))
    assert 'changed=0 ' in run()
