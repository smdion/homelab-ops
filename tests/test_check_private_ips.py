"""scripts/check_private_ips.py: private IP literals only in their definitions (owner decision D2)."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("check_private_ips", ROOT / "scripts" / "check_private_ips.py")
cpi = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cpi)

ALLOWLIST = """\
allowed:
  - path: "vars/definitions/*.yaml"
    reason: definitions
  - path: "templates/crowdsec/mywhitelists.yaml.j2"
    reason: ranges
    only: ["10.0.0.0/8", "192.168.0.0/16"]
"""


def make_repo(tmp_path, files):
    (tmp_path / "vars").mkdir(exist_ok=True)
    (tmp_path / "vars" / "private_ip_allowlist.yaml").write_text(ALLOWLIST)
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return tmp_path


@pytest.mark.parametrize("text,expected", [
    ("url: http://10.10.10.18:8989/api", [(1, "10.10.10.18")]),
    ("net: 192.168.1.0/24", [(1, "192.168.1.0/24")]),
    ("a: 172.21.0.2\nb: 172.32.0.1", [(1, "172.21.0.2")]),          # 172.32 is not private
    ("placeholder 10.0.0.10 and 10.0.0.0/24", []),                     # the docs placeholder range
    ("range 10.0.0.0/8", [(1, "10.0.0.0/8")]),                         # wider than the placeholder: a real range
    ("public 8.8.8.8, loopback 127.0.0.1, version 1.2.3.4.5", []),
    ("ansible-core 2.20.11 and 10.10.10.1234", []),                     # not addresses
])
def test_private_literals(text, expected):
    assert cpi.private_literals(text) == expected


def test_definitions_allowed_stray_fails(tmp_path):
    root = make_repo(tmp_path, {
        "vars/definitions/host_definitions.yaml": "ip: 10.10.10.18\n",
        "maintain_x.yaml": "url: http://10.10.10.18:8989\n",
    })
    assert cpi.check(root) == ["maintain_x.yaml:1: 10.10.10.18"]


def test_only_limits_the_literals_of_an_entry(tmp_path):
    root = make_repo(tmp_path, {
        "templates/crowdsec/mywhitelists.yaml.j2": '- "10.0.0.0/8"\n- "192.168.0.0/16"\n- "10.10.10.5"\n',
    })
    assert cpi.check(root) == ["templates/crowdsec/mywhitelists.yaml.j2:3: 10.10.10.5"]


def test_symlinks_are_skipped(tmp_path):
    root = make_repo(tmp_path, {"vars/definitions/host_definitions.yaml": "ip: 10.10.10.18\n"})
    (root / "group_vars" / "all").mkdir(parents=True)
    (root / "group_vars" / "all" / "20_host_definitions.yaml").symlink_to(
        root / "vars" / "definitions" / "host_definitions.yaml")
    assert cpi.check(root) == []


def test_entry_without_reason_is_refused(tmp_path):
    root = make_repo(tmp_path, {})
    (root / "vars" / "private_ip_allowlist.yaml").write_text('allowed:\n  - path: "x"\n')
    with pytest.raises(SystemExit):
        cpi.check(root)


def test_repo_is_clean():
    """The live repository passes: every stray literal references its definition."""
    assert cpi.check(ROOT) == []
