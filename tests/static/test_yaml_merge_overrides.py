"""No YAML file sets a key again that it already gets from a `<<:` merge. The value is right (the own key wins), but
Ansible warns "Found duplicate mapping key" for each one on every run that loads the file, and the weekly Ansible
health report lists it. Keep only the shared keys in the merged block."""
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MERGE = 'tag:yaml.org,2002:merge'


def overrides(text):
    """[(line, key)] of the keys that override a merged one."""
    found, seen = [], set()

    def walk(node):
        if id(node) in seen:
            return
        seen.add(id(node))
        if isinstance(node, yaml.SequenceNode):
            for item in node.value:
                walk(item)
        elif isinstance(node, yaml.MappingNode):
            sources = [m for key, value in node.value if key.tag == MERGE
                       for m in ([value] if isinstance(value, yaml.MappingNode) else value.value)]
            merged = {key.value for m in sources for key, _ in m.value}
            for key, value in node.value:
                if key.tag != MERGE and key.value in merged:
                    found.append((key.start_mark.line + 1, key.value))
                walk(value)

    for document in yaml.compose_all(text, yaml.SafeLoader):
        walk(document)
    return found


def test_an_override_is_found():
    assert overrides('a: &a {x: 1, y: 2}\nb:\n  <<: *a\n  y: 3\n') == [(4, 'y')]
    assert overrides('b:\n  <<: &a {x: 1}\n  y: 2\nc: {<<: *a, y: 3}\n') == []


def test_no_file_overrides_a_merged_key():
    files = subprocess.run(['git', 'grep', '-lE', '<<: *[*&[]', '--', '*.yaml', '*.yml'], cwd=ROOT, check=True,
                           capture_output=True, text=True).stdout.split()
    assert 'vars/configs/records/media_apps.yaml' in files
    assert {f: o for f in files if (o := overrides((ROOT / f).read_text()))} == {}
