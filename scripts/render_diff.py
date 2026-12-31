#!/usr/bin/env python3
"""Prove that moving a variable changes no value: render every host's variables before and after, and compare.

"Before" is a commit (the merge base with origin/main by default), "after" is the working tree, uncommitted files
included. For both, Ansible loads the real inventory, group_vars and host_vars, and every variable of every host is
rendered. Printed are the variables whose value differs, with the hosts they differ on, and group membership changes.

    python3 scripts/render_diff.py                              everything the inventory gives each host
    python3 scripts/render_diff.py --load vars/configs/apps/pikvm.yaml --limit pikvm
                                                                the same with a file a playbook loads over it; for a
                                                                value that moves from that file into group_vars
    python3 scripts/render_diff.py --only 'backup_*,update_*'   only some variables
    python3 scripts/render_diff.py --base HEAD~1 -e config_file=pikvm

--load may name a file only one side has. A variable that needs a gathered fact or a task result cannot be rendered
here: it compares by its error text and by its own source, so a change of the expression still shows.

Nothing connects to a machine. Vault values are the example's or made up (from the name, so both sides agree), which
is also why a real secret can never be printed.

Exit 0: same values. 1: differences. 2: a side could not be loaded.
"""
import argparse
import difflib
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
from multiprocessing import get_context
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gen_host_steps import ROOT, copy_tree, made_up_vault  # noqa: E402  (after the path insert)

# Ansible's own variables: other per run or per folder, or the whole inventory again under each host
MAGIC = {"ansible_playbook_python", "groups", "hostvars", "inventory_dir", "inventory_file", "omit", "playbook_dir",
         "vars", "ansible_version", "ansible_config_file"}


# ── one side (a child process, started in the folder of that side) ───────────────────────────────────────────────────

def render_host(name):
    from ansible.errors import AnsibleError
    from ansible.template import Templar

    inventory, manager, loader, files, only = STATE
    host = inventory.get_host(name)
    values = manager.get_vars(host=host)
    for data in files:
        values = {**values, **data}
    values.update(manager.extra_vars, playbook_dir=os.getcwd())
    templar = Templar(loader=loader, variables=values)
    rendered = {}
    for key in sorted(values):
        if key in MAGIC or not any(fnmatch.fnmatch(key, pattern) for pattern in only):
            continue
        try:
            rendered[key] = json.loads(json.dumps(templar.template(values[key]), sort_keys=True, default=str))
        except AnsibleError as e:
            rendered[key] = {"cannot be rendered": str(e).splitlines()[0], "source": json.loads(
                json.dumps(values[key], default=str))}
    return name, rendered


def render(argv):
    """Print {"groups": {group: [host]}, "hosts": {host: {variable: value}}} for the tree in the current folder."""
    global STATE
    from ansible.inventory.manager import InventoryManager
    from ansible.parsing.dataloader import DataLoader
    from ansible.plugins.loader import init_plugin_loader
    from ansible.vars.manager import VariableManager

    options = json.loads(argv[0])
    init_plugin_loader()
    loader = DataLoader()
    loader.set_basedir(os.getcwd())
    inventory = InventoryManager(loader=loader, sources=["inventory.yaml"])
    manager = VariableManager(loader=loader, inventory=inventory)
    manager._extra_vars = {**json.loads(Path(options["vault"]).read_text()), **options["extra"]}
    files = [loader.load_from_file(f, trusted_as_template=True) or {} for f in options["load"] if Path(f).exists()]
    if options["limit"]:
        inventory.subset(options["limit"])
    STATE = (inventory, manager, loader, files, options["only"])
    names = sorted(h.name for h in inventory.get_hosts())
    with get_context("fork").Pool(min(4, os.cpu_count() or 1)) as pool:
        hosts = dict(pool.imap_unordered(render_host, names))
    groups = {g: sorted(h.name for h in group.get_hosts()) for g, group in inventory.groups.items()}
    Path(options["out"]).write_text(json.dumps({"groups": groups, "hosts": hosts}, sort_keys=True))
    return 0


# ── both sides ───────────────────────────────────────────────────────────────────────────────────────────────────────

def checkout(repo, ref, target):
    """The files of a commit, with the example instead of the encrypted vault file."""
    target.mkdir()
    archive = subprocess.Popen(["git", "-C", str(repo), "archive", ref], stdout=subprocess.PIPE)
    subprocess.run(["tar", "-xf", "-", "-C", str(target)], stdin=archive.stdout, check=True)
    archive.stdout.close()
    if archive.wait():
        raise SystemExit(2)
    (target / "vars/secrets.yaml").write_bytes((target / "vars/secrets.yaml.example").read_bytes())


def both_sides(repo, base, load=(), extra=None, only=("*",), limit=None):
    """(before, after) as render() gives them."""
    with tempfile.TemporaryDirectory(prefix="render-diff-") as tmp:
        tmp = Path(tmp)
        checkout(repo, base, tmp / "before")
        copy_tree(Path(repo), tmp / "after")
        for name in load:
            if not any((tmp / side / name).exists() for side in ("before", "after")):
                raise SystemExit(f"--load {name}: neither side has this file")
        runs = {}
        env = {k: v for k, v in os.environ.items() if k not in ("ANSIBLE_CONFIG", "ANSIBLE_INVENTORY")}
        env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_DEPRECATION_WARNINGS="0")
        for side in ("before", "after"):
            (tmp / f"{side}.vault").write_text(json.dumps(made_up_vault(tmp / side)))
            options = {"vault": str(tmp / f"{side}.vault"), "out": str(tmp / f"{side}.json"), "load": list(load),
                       "extra": extra or {}, "only": list(only), "limit": limit}
            runs[side] = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--render",
                                           json.dumps(options)], cwd=tmp / side, env=env, text=True,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        outputs = {side: run.communicate()[0] for side, run in runs.items()}
        for side, run in runs.items():
            if run.returncode:
                print(f"The {side} side cannot be loaded:", *outputs[side].splitlines()[-15:], sep="\n")
                raise SystemExit(2)
        return tuple(json.loads((tmp / f"{side}.json").read_text().replace(str(tmp / side), "REPO"))
                     for side in ("before", "after"))


def compare(before, after):
    """The differences as printable lines; the same change on several hosts is one entry."""
    lines = []
    for group in sorted(set(before["groups"]) | set(after["groups"])):
        old, new = before["groups"].get(group), after["groups"].get(group)
        if old != new:
            what = "new group" if old is None else "group gone" if new is None else "group"
            lines += [f"== {what} {group}", *(f"  - {h}" for h in sorted(set(old or []) - set(new or []))),
                      *(f"  + {h}" for h in sorted(set(new or []) - set(old or [])))]
    changes = {}
    for host in sorted(set(before["hosts"]) | set(after["hosts"])):
        if host not in before["hosts"] or host not in after["hosts"]:
            lines.append(f"== host {'gone' if host in before['hosts'] else 'new'}: {host}")
            continue
        old, new = before["hosts"][host], after["hosts"][host]
        for key in sorted(set(old) | set(new)):
            texts = tuple(json.dumps(side[key], indent=1, sort_keys=True, ensure_ascii=False) if key in side else None
                          for side in (old, new))
            if texts[0] != texts[1]:
                changes.setdefault((key, *texts), []).append(host)
    for (key, old, new), hosts in sorted(changes.items(), key=lambda c: (c[0][0], c[1])):
        what = " (new)" if old is None else " (gone)" if new is None else ""
        diff = difflib.unified_diff((old or "").splitlines(), (new or "").splitlines(), lineterm="", n=2)
        lines += [f"== {key}{what} on {', '.join(hosts)}",
                  *(f"  {line}" for line in diff if not line.startswith(("---", "+++", "@@")))]
    return lines


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base", help="the commit to compare with (default: the merge base with origin/main)")
    parser.add_argument("--load", action="append", default=[], metavar="FILE", help="a vars file loaded over the inventory")
    parser.add_argument("-e", "--extra", action="append", default=[], metavar="KEY=VALUE")
    parser.add_argument("--only", default="*", help="variable names to compare, comma separated, * allowed")
    parser.add_argument("--limit", help="hosts or groups, as in ansible-playbook --limit")
    args = parser.parse_args()
    base = args.base or subprocess.run(["git", "-C", str(ROOT), "merge-base", "HEAD", "origin/main"], check=True,
                                       capture_output=True, text=True).stdout.strip()
    before, after = both_sides(ROOT, base, args.load, dict(e.split("=", 1) for e in args.extra), args.only.split(","),
                               args.limit)
    lines = compare(before, after)
    print(*lines, sep="\n", end="\n" if lines else "")
    count = sum(map(len, after["hosts"].values()))
    failed = sum(isinstance(v, dict) and "cannot be rendered" in v for h in after["hosts"].values() for v in h.values())
    print(f"{'DIFFERENT' if lines else 'same'}: {len(after['hosts'])} hosts, {count} values"
          f" ({failed} need facts or task results and compare by their source), against {base[:12]}")
    return 1 if lines else 0


if __name__ == "__main__":
    sys.exit(render(sys.argv[2:]) if sys.argv[1:2] == ["--render"] else main())
