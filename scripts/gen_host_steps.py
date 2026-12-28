#!/usr/bin/env python3
"""List what the setup does on each machine, from its definition, without touching any machine.

Runs the real tasks/vm/bootstrap_vm.yaml (VMs) and tasks/host/bootstrap_host.yaml (other hosts) for every definition.
Ansible does everything up to the point where a module would run on the host; there the call is written down and
answered with a made-up result. The list of a brand-new machine goes to tests/host_steps/<host>.txt, one line per step.

It stands in for a test VM until there is one:
  * a definition a role cannot take (a missing key, a value its argument spec refuses) fails here, not during a build;
  * a change to a role, a template or a definition shows in the PR as changed lines, for exactly the machines it touches.

A list names a file's content or a long script by a hash. The text behind each hash is in tests/host_steps/content/, one
file per target path (scripts/<step> for scripts), so a template change reads as the lines that change on the machine.

Vault values are made up, and private addresses are left out (they belong in the definitions only).

    python3 scripts/gen_host_steps.py            write the lists (commit them with the change)
    python3 scripts/gen_host_steps.py --check    fail when a machine cannot be set up or a list is out of date
"""
import argparse
import base64
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
LISTS = Path("tests/host_steps")
# result of every call: (changed, the files asked for exist). The first is a new machine and gives the list; the second
# is a run over a finished one, which takes other branches and must only not fail.
CASES = {"new": (True, False), "rerun": (False, True)}
PRIVATE = re.compile(r"(?<![\d.])(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)(?:\.\d{1,3}){2,3}(?![\d.]*\d)")
LONG = 160
# arguments that say nothing about the step (the content of a file is shown as a hash of its text)
NOISE = {"_original_basename", "_uses_shell", "checksum", "follow", "src_is_temporary", "get_checksum", "get_size",
         "checksum_algorithm"}

FACTS = {"pkg_mgr": "apt", "architecture": "x86_64", "distribution": "Ubuntu", "distribution_release": "noble",
         "distribution_version": "24.04", "os_family": "Debian", "date_time": {"iso8601": "x"},
         "default_ipv4": {"interface": "eth0"}, "hostname": "h"}
PLAY = [{
    "name": "Set up every machine (recorded, nothing runs)",
    "hosts": "all",
    "gather_facts": False,
    "become": True,
    "vars": {
        "_short": "{{ inventory_hostname.split('.')[0] }}",
        "_vms": "{{ vm_definitions.values() | selectattr('vm_name', 'defined') | selectattr('vm_name', 'equalto', _short)"
                " | list }}",
        "_hosts": "{{ host_definitions | dict2items | selectattr('key', 'equalto', _short) | map(attribute='value')"
                  " | list }}",
        "vm_user": "tester",
        "deploy_ssh_key": True,
        "ansible_architecture": "x86_64",
        "ansible_distribution_release": "noble",
        "ansible_pkg_mgr": "apt",
        "ansible_facts": FACTS,
    },
    "tasks": [
        {"name": "VM", "ansible.builtin.include_tasks": "tasks/vm/bootstrap_vm.yaml",
         "vars": {"_vm": "{{ _vms[0] }}",
                  "_install_docker": "{{ _vms[0].install_docker | default(true) | bool }}"}, "when": "_vms | length > 0"},
        {"name": "Host", "ansible.builtin.include_tasks": "tasks/host/bootstrap_host.yaml",
         "vars": {"_host": "{{ _hosts[0] }}"}, "when": "_vms | length == 0 and _hosts | length > 0"},
    ],
}]


# ── the recording run (a child process: it replaces parts of Ansible) ────────────────────────────────────────────────

def record(argv):
    """ansible-playbook with every module call written to $STEPS_OUT/<host> instead of run."""
    from ansible.cli.playbook import PlaybookCLI
    from ansible.plugins.action import ActionBase
    from ansible.plugins.connection import local  # noqa: F401 - loaded before the workers fork

    out = Path(os.environ["STEPS_OUT"])
    changed, exists = (os.environ[k] == "1" for k in ("STEPS_CHANGED", "STEPS_EXISTS"))

    def log(host, **entry):
        with open(out / host, "a") as f:   # one worker per host at a time, so no lock
            f.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    def execute_module(self, module_name=None, module_args=None, tmp=None, task_vars=None, **_):
        name = (module_name or self._task.action).replace("ansible.legacy.", "ansible.builtin.")
        args = dict(self._task.args if module_args is None else module_args)
        log(self._steps_host, module=name, args=args, become=self._connection.become is not None)
        done = {"changed": changed, "failed": False, "rc": 0, "stdout": "status: done", "stderr": "",
                "stdout_lines": ["status: done"], "stderr_lines": []}
        is_dir = args.get("path") == "/opt/beszel-agent"   # the copy action asks this about its target folder
        return {
            "stat": {"changed": False, "stat": {"exists": exists or is_dir, "isdir": is_dir, "islnk": False, "size": 1,
                                                "checksum": "x"}},
            "ping": {"changed": False, "ping": "pong"},
            "slurp": {"changed": False, "encoding": "base64", "content": base64.b64encode(b"{}").decode()},
            "find": {"changed": False, "files": [], "matched": 0},
        }.get(name.rsplit(".", 1)[-1], done)

    def transfer_file(self, local_path, remote_path):
        data = Path(local_path).read_bytes()
        log(self._steps_host, sends=digest(data), text=data.decode(errors="replace"))
        return remote_path

    def low_level(self, cmd, **_):
        log(self._steps_host, module="raw", args={"_raw_params": str(cmd)}, become=self._connection.become is not None)
        return {"rc": 0, "stdout": "", "stdout_lines": [], "stderr": "", "stderr_lines": []}

    def make_tmp_path(self, remote_user=None):
        self._connection._shell.tmpdir = "/nowhere"
        return "/nowhere"

    original_run = ActionBase.run

    def run(self, tmp=None, task_vars=None):
        self._steps_host = (task_vars or {}).get("inventory_hostname", "unknown")
        return original_run(self, tmp, task_vars)

    ActionBase.run = run
    ActionBase._execute_module = execute_module
    ActionBase._transfer_file = transfer_file
    ActionBase._transfer_data = lambda self, remote_path, data: remote_path
    ActionBase._make_tmp_path = make_tmp_path
    ActionBase._remove_tmp_path = lambda self, tmp_path, force=False: None
    ActionBase._fixup_perms2 = lambda self, remote_paths, remote_user=None, execute=True: remote_paths
    ActionBase._remote_expand_user = lambda self, path, sudoable=True, pathsep=None: path
    ActionBase._low_level_execute_command = low_level
    return PlaybookCLI(["ansible-playbook", *argv]).run()


# ── the tree it runs in, and the made-up vault ───────────────────────────────────────────────────────────────────────

def copy_tree(source, target):
    """The files of the working tree git knows or would add; the encrypted vault file is replaced by the example."""
    names = subprocess.run(["git", "-C", str(source), "ls-files", "-co", "--exclude-standard", "-z"], check=True,
                           capture_output=True, text=True).stdout.split("\0")
    for name in filter(None, names):
        if name == "vars/secrets.yaml" or not os.path.lexists(source / name):
            continue
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source / name, target / name, follow_symlinks=False)
    shutil.copy2(source / "vars/secrets.yaml.example", target / "vars/secrets.yaml")


def made_up_vault(tree):
    """A value for every vault_ name the tree uses and the example vault file does not define. It depends on the name
    only, so a new name changes no other machine's list."""
    known = set(yaml.safe_load((tree / "vars/secrets.yaml").read_text()) or {})
    names = set()
    for pattern in ("*.yaml", "*.j2"):
        for path in tree.rglob(pattern):
            if path.is_file():
                names.update(re.findall(r"\bvault_[a-z0-9_]+", path.read_text(errors="replace")))
    values = {n: f"192.0.2.{10 + zlib.crc32(n.encode()) % 200}" if n.endswith(("_ip", "_vip")) else f"made-up-{n}"
              for n in sorted(names - known)}
    hosts = yaml.safe_load((tree / "vars/definitions/hosts.yaml").read_text())["host_model"]["hosts"]
    values["vault_docker_vrrp_priorities"] = {k: 100 for k, h in hosts.items() if "vip" in h["roles"]}
    return values


# ── from recorded calls to lines ─────────────────────────────────────────────────────────────────────────────────────

def digest(data):
    return hashlib.sha256(data).hexdigest()[:12]


def plain(value):
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return PRIVATE.sub("PRIVATE-IP", text)


def is_long(text):
    return len(text) > LONG or "\n" in text


def first_line(text):
    return next((line for line in text.splitlines() if not re.match(r"\s*(#|set -|$)", line)), "")[:80]


def shown(value):
    text = plain(value)
    if is_long(text):
        return f"<{first_line(text)} ... {digest(text.encode())}>"
    return json.dumps(text) if isinstance(value, str) and (not text or re.search(r"\s", text)) else text


def texts(calls):
    """[(name, hash, text), ...]: what the hashes in these calls' lines stand for. The name is the path the content goes
    to, or scripts/<first line> for a script or another long value."""
    found, sent = [], None
    for call in calls:
        if "sends" in call:
            sent = (call["sends"], plain(call["text"]))
            continue
        args = call["args"]
        if sent and (args.get("dest") or args.get("path")) and not args.get("get_checksum"):
            found.append((str(args.get("dest") or args["path"]).strip("/"), *sent))
            sent = None
        for key, value in args.items():
            text = plain(value)
            if value is not None and key not in NOISE and is_long(text):
                slug = re.sub(r"[^A-Za-z0-9]+", "-", first_line(text)).strip("-")[:40].strip("-")
                found.append((f"scripts/{slug}", digest(text.encode()), text))
    return found


def content_files(by_host):
    """{"content/<name>": [line, ...]} from {host: texts(calls)}: every distinct text once, under its hash and the
    machines that get it, in the order of those machines (so a changed text stays where it was)."""
    files = {}
    for host, found in sorted(by_host.items()):
        for name, key, text in found:
            hosts = files.setdefault(f"content/{name}", {}).setdefault(key, (text, []))[1]
            if host not in hosts:
                hosts.append(host)
    return {name: [line for key, (text, hosts) in sections.items()
                   for line in (f"======== {key} ({', '.join(hosts)})", *(t.rstrip() for t in text.splitlines()))]
            for name, sections in files.items()}


def to_lines(calls):
    lines, sent = [], None
    for call in calls:
        if "sends" in call:
            sent = call["sends"]
            continue
        module = call["module"].replace("ansible.builtin.", "")
        args = {k: v for k, v in call["args"].items() if v is not None}
        if module == "setup" or (module == "stat" and args.get("get_checksum")):
            continue   # Ansible's own look before a copy or a service call
        args = {k: v for k, v in args.items() if k not in NOISE and not (k == "src" and str(v).startswith("/nowhere"))}
        if sent:
            args["content"], sent = sent, None
        words = [shown(args.pop(k)) for k in ("_raw_params", "cmd") if k in args]
        words += [f"{k}={shown(v)}" for k, v in sorted(args.items())]
        lines.append(" ".join([module, *words] + ([] if call["become"] else ["(not as root)"])))
    return lines


# ── running and comparing ────────────────────────────────────────────────────────────────────────────────────────────

def collect(source=ROOT, limit=None, change=None):
    """({host or content/<name>: [line, ...]}, [error, ...]) for the tree at source. change(tree) may edit the copy first
    (tests)."""
    with tempfile.TemporaryDirectory(prefix="host-steps-") as tmp:
        tree = Path(tmp) / "tree"
        copy_tree(Path(source), tree)
        if change:
            change(tree)
        (tree / "host_steps_play.yaml").write_text(json.dumps(PLAY))
        (Path(tmp) / "vault.json").write_text(json.dumps(made_up_vault(tree)))
        env = {k: v for k, v in os.environ.items() if k not in ("ANSIBLE_CONFIG", "ANSIBLE_INVENTORY")}
        env.update(ANSIBLE_NOCOLOR="1", ANSIBLE_DEPRECATION_WARNINGS="0", ANSIBLE_LOCALHOST_WARNING="0", ANSIBLE_FORKS="4",
                   ANSIBLE_RETRY_FILES_ENABLED="0")
        runs = {}
        for case, (changed, exists) in CASES.items():
            (Path(tmp) / case).mkdir()
            command = [sys.executable, str(Path(__file__).resolve()), "--record", "-i", "inventory.yaml",
                       "host_steps_play.yaml", "-e", "ansible_connection=local", "-e", f"@{tmp}/vault.json",
                       *(["--limit", limit] if limit else [])]
            runs[case] = subprocess.Popen(command, cwd=tree, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          env=dict(env, STEPS_OUT=f"{tmp}/{case}", STEPS_CHANGED=str(int(changed)),
                                                   STEPS_EXISTS=str(int(exists))))
        outputs = {case: run.communicate()[0] for case, run in runs.items()}
        errors = []
        for case, run in runs.items():
            if run.returncode != 0:
                fatal = [line for line in outputs[case].splitlines() if line.startswith(("fatal:", "[ERROR]", "ERROR"))]
                errors += [f"{case}: {line[:600]}" for line in fatal or outputs[case].splitlines()[-15:]]
        lists, by_host = {}, {}
        for path in sorted((Path(tmp) / "new").iterdir()):
            calls = [json.loads(line.replace(str(tree), "REPO")) for line in path.read_text().splitlines()]
            host = path.name.split(".")[0]
            lists[host], by_host[host] = to_lines(calls), texts(calls)
        return {**lists, **content_files(by_host)}, errors


def out_of_date(lists, folder):
    """A readable difference between the committed lists and the new ones; empty when they are the same."""
    found = {str(p.relative_to(folder))[:-len(".txt")]: p.read_text().splitlines() for p in sorted(folder.rglob("*.txt"))}
    diff = []
    for host in sorted(set(found) | set(lists)):
        diff += difflib.unified_diff(found.get(host, []), lists.get(host, []), f"{host} (committed)", f"{host} (now)",
                                     lineterm="", n=1)
    return diff


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="compare only; exit 1 on a failure or a difference")
    args = parser.parse_args()
    lists, errors = collect()
    if errors:
        print("A machine cannot be set up from its definition:", *errors, sep="\n")
        return 1
    hosts = [name for name in lists if "/" not in name]
    folder = ROOT / LISTS
    diff = out_of_date(lists, folder)
    if args.check:
        if diff:
            print(*diff, "", f"{LISTS} is out of date: run python3 scripts/gen_host_steps.py and commit it.", sep="\n")
        else:
            print(f"host steps: ok ({len(hosts)} machines, {sum(len(lists[h]) for h in hosts)} steps)")
        return 1 if diff else 0
    for path in folder.rglob("*.txt"):
        path.unlink()
    for name, lines in lists.items():
        path = folder / f"{name}.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
    print(*diff, f"wrote {len(hosts)} lists and {len(lists) - len(hosts)} content files to {LISTS}", sep="\n")
    return 0


if __name__ == "__main__":
    sys.exit(record(sys.argv[2:]) if sys.argv[1:2] == ["--record"] else main())
