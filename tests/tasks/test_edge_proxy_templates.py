"""templates/edge_proxy render byte-identical to the NPM custom files they replaced (plan PR 19a).

The SHA-256 below are those of the live /opt/npm/nginx/custom files on 2026-12-25, before IaC took them over. A change
to a template or to vars/configs/apps/edge_proxy.yaml must update the hash here on purpose (and go out through
Deploy — App [Config], whose dry run shows the diff first).
"""

import hashlib
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
EXPECTED = {
    'root_top.conf': '1fd6d20431558b2a',
    'http_top.conf': '463feb461cd398b4',
    'server_proxy.conf': 'f70898b00656a89a',
}


@pytest.mark.skipif(shutil.which('ansible-playbook') is None, reason='ansible-playbook not installed')
def test_templates_render_the_live_files(tmp_path):
    play = tmp_path / 'render.yaml'
    play.write_text(
        '- hosts: localhost\n  gather_facts: false\n  vars_files: [%s, %s]\n  tasks:\n'
        '    - ansible.builtin.template: {src: "%s/{{ item }}.j2", dest: "%s/{{ item }}"}\n'
        '      loop: "{{ edge_proxy_files }}"\n'
        % (ROOT / 'vars' / 'configs' / 'apps' / 'edge_proxy.yaml', ROOT / 'vars' / 'definitions' / 'network_definitions.yaml',
           ROOT / 'templates' / 'edge_proxy', tmp_path))
    proc = subprocess.run(['ansible-playbook', '-i', 'localhost,', '-c', 'local', '-e', 'docker_appsdir=/opt',
                           str(play)], capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    got = {name: hashlib.sha256((tmp_path / name).read_bytes()).hexdigest()[:16] for name in EXPECTED}
    assert got == EXPECTED
