#!/usr/bin/env python3
"""Set, add, alias or delete one key in vars/secrets.yaml without an editor and without showing a value.

  scripts/set_vault_key.py KEY                    replace the value (asked twice, or read from stdin)
  scripts/set_vault_key.py KEY --generate [LEN]   replace it with a random value (default 32 letters and digits)
  scripts/set_vault_key.py KEY --new [--after K]  add a key (at the end, or right after key K)
  scripts/set_vault_key.py KEY --alias OTHER      make it "{{ OTHER }}", so one secret is stored once
  scripts/set_vault_key.py KEY --empty            an app setting that is there but holds nothing
  scripts/set_vault_key.py KEY --delete
  scripts/set_vault_key.py --equal                list the keys that hold the same value

Why not ansible-vault edit: it needs a real terminal, and run without one it once rewrote the vault so that it no longer
decrypted (remediation #13). Here the plain text stays in memory, everything else in the file (comments, order,
other keys) is kept as it is, and the file is replaced only after the new version decrypts again and every other key
is unchanged. A value is never an argument (the process list shows those) and never printed.

Vault password: --vault-password-file, else $ANSIBLE_VAULT_PASSWORD_FILE, else [vault] password in the Semaphore CLI
config (/config/.claude/semaphore.conf). Afterwards: list a new key in vars/secrets.yaml.example, commit, and deploy
what uses it.
"""
import argparse
import configparser
import getpass
import json
import os
import re
import secrets
import string
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

import yaml
from ansible.parsing.vault import AnsibleVaultError, VaultLib, VaultSecret

ROOT = Path(__file__).resolve().parent.parent
VAULT = ROOT / "vars/secrets.yaml"
DEFAULT_CONFIG = "/config/.claude/semaphore.conf"
KEY_NAME = re.compile(r"^vault_[a-z0-9]+(_[a-z0-9]+)+$")   # as scripts/check_vault_keys.py
MIN_GENERATED = 16


class Refused(Exception):
    """Nothing was written; the message says why."""


def read_password(password_file, config):
    path = password_file or os.environ.get("ANSIBLE_VAULT_PASSWORD_FILE")
    if path:
        path = Path(path).expanduser()
        if os.access(path, os.X_OK):
            raise Refused(f"{path} is a password script; give a plain password file")
        password = path.read_text().strip()
    else:
        parser = configparser.RawConfigParser()
        parser.read(config)
        password = parser.get("vault", "password", fallback="").strip().strip("\"'")
    if not password:
        raise Refused("no vault password (use --vault-password-file)")
    return password.encode()


def entries(text):
    """{key: (key node, value node)} of the top-level mapping; the nodes know their place in the text."""
    root = yaml.compose(text, Loader=yaml.SafeLoader)
    if not isinstance(root, yaml.MappingNode):
        raise Refused("the vault is not a mapping of keys")
    found = {}
    for key, value in root.value:
        if key.value in found:
            raise Refused(f"{key.value} is in the vault twice")
        found[key.value] = (key, value)
    return found


def as_yaml(value, old=None):
    """The value as a double-quoted scalar; a number stays a number when it replaces one."""
    if isinstance(old, int) and not isinstance(old, bool) and value.isdecimal() and str(int(value)) == value:
        return value
    return json.dumps(value, ensure_ascii=False)


def scalar_entry(text, key):
    found = entries(text)
    if key not in found:
        raise Refused(f"{key} is not in the vault (add it with --new)")
    key_node, value_node = found[key]
    if not isinstance(value_node, yaml.ScalarNode):
        raise Refused(f"{key} holds a list or a map; only single values can be changed here")
    return key_node, value_node


def replace_value(text, key, rendered):
    _, node = scalar_entry(text, key)
    start, end = node.start_mark.index, node.end_mark.index
    # A block scalar (|) ends at the start of the next entry, a quoted or plain one at its last character
    tail = "\n" if text[start:end].endswith("\n") else ""
    lead = " " if text[start - 1] == ":" else ""   # an empty value: "key:"
    return text[:start] + lead + rendered + tail + text[end:]


def add_key(text, key, rendered, after=None):
    found = entries(text)
    if key in found:
        raise Refused(f"{key} is already in the vault (leave out --new to replace it)")
    if not KEY_NAME.match(key):
        raise Refused(f"{key} does not match vault_<area>_<name> (lower case)")
    line = f"{key}: {rendered}\n"
    if after is None:
        return text + ("" if text.endswith("\n") else "\n") + line
    if after not in found:
        raise Refused(f"--after {after}: not in the vault")
    pos = line_end(text, found[after][1])
    return text[:pos] + ("" if text[:pos].endswith("\n") else "\n") + line + text[pos:]


def line_end(text, node):
    """Index just after the last line of a value (a trailing comment included)."""
    end = node.end_mark.index
    if end and text[end - 1] == "\n":
        return end
    newline = text.find("\n", end)
    return len(text) if newline < 0 else newline + 1


def delete_key(text, key):
    found = entries(text)
    if key not in found:
        raise Refused(f"{key} is not in the vault")
    key_node, last = found[key]
    # A block list or map "ends" where the next key starts, after the comments between them: go by its last value
    while isinstance(last, yaml.CollectionNode) and not last.flow_style and last.value:
        last = last.value[-1][1] if isinstance(last, yaml.MappingNode) else last.value[-1]
    return text[:key_node.start_mark.index] + text[line_end(text, last):]


def check_edit(before, after, key, expected):
    """Every other key is unchanged, and key holds what was asked (None: it is gone)."""
    old, new = yaml.safe_load(before), yaml.safe_load(after)
    entries(after)
    old.pop(key, None)
    got = new.pop(key, None)
    if old != new:
        raise Refused("the edit would have changed another key; nothing written")
    if (None if got is None else str(got)) != expected:
        raise Refused(f"the edit did not give {key} the new value; nothing written")


def write_vault(path, lib, secret, text):
    """Encrypt, prove the result decrypts to exactly text, then replace the file in one step."""
    path = Path(path).resolve()
    encrypted = lib.encrypt(text, secret=secret)
    if lib.decrypt(encrypted).decode() != text:
        raise Refused("the new vault did not decrypt to the same text; nothing written")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".set_vault_key.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(encrypted)
        os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def equal_values(data):
    """Groups of keys holding the same single value, in vault order (an alias is not a second copy)."""
    groups = defaultdict(list)
    for key, value in data.items():
        if isinstance(value, (str, int)) and value != "" and "{{" not in str(value):
            groups[str(value)].append(key)
    return [keys for keys in groups.values() if len(keys) > 1]


def read_value(key):
    if sys.stdin.isatty():
        value = getpass.getpass(f"New value for {key}: ")
        if getpass.getpass("Again: ") != value:
            raise Refused("the two values differ")
    else:
        value = sys.stdin.read()
        value = value.removesuffix("\n").removesuffix("\r")
    if not value:
        raise Refused("the value is empty")
    if any(mark in value for mark in ("{{", "{%", "{#")):
        raise Refused("the value contains {{, {% or {#, which Ansible would run as a template (--alias for a reference)")
    return value


def run(args):
    secret = VaultSecret(read_password(args.password_file, args.config))
    lib = VaultLib([("default", secret)])
    raw = args.file.read_bytes()
    if not raw.startswith(b"$ANSIBLE_VAULT;"):
        raise Refused(f"{args.file} is not encrypted")
    before = lib.decrypt(raw).decode()
    data = yaml.safe_load(before)

    if args.equal:
        for keys in equal_values(data):
            print(" = ".join(keys))
        return
    if not args.key:
        raise Refused("which key? (see --help)")

    key = args.key
    if args.delete:
        after, value, done = delete_key(before, key), None, "deleted"
    else:
        if args.alias:
            if args.alias == key or args.alias not in data:
                raise Refused(f"--alias {args.alias}: not another key in the vault")
            value = f"{{{{ {args.alias} }}}}"
        elif args.empty:
            value = ""
        elif args.generate is not None:
            if args.generate < MIN_GENERATED:
                raise Refused(f"--generate needs at least {MIN_GENERATED} characters")
            value = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(args.generate))
        else:
            # Refuse a wrong key name before asking for the value
            add_key(before, key, '""', args.after) if args.new else scalar_entry(before, key)
            value = read_value(key)
        rendered = as_yaml(value, data.get(key))
        if args.new:
            after, done = add_key(before, key, rendered, args.after), "added"
        else:
            after, done = replace_value(before, key, rendered), "replaced"
    if after == before:
        print(f"{key}: already has this value, nothing written")
        return

    check_edit(before, after, key, value)
    write_vault(args.file, lib, secret, after)
    new = yaml.safe_load(after)
    print(f"{key}: {done} ({len(data)} -> {len(new)} keys)")
    if args.new:
        print("Now list it in vars/secrets.yaml.example (CI checks that).")
    for keys in equal_values(new):
        if key in keys:
            print(f"Same value as: {', '.join(k for k in keys if k != key)} (use --alias if they are one secret, "
                  "another value if not)")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("key", nargs="?")
    how = ap.add_mutually_exclusive_group()
    how.add_argument("--generate", type=int, nargs="?", const=32, metavar="LEN")
    how.add_argument("--alias", metavar="OTHER")
    how.add_argument("--empty", action="store_true")
    how.add_argument("--delete", action="store_true")
    how.add_argument("--equal", action="store_true")
    ap.add_argument("--new", action="store_true", help="add the key instead of replacing it")
    ap.add_argument("--after", metavar="KEY", help="with --new: put it right after this key")
    ap.add_argument("--file", type=Path, default=VAULT)
    ap.add_argument("--vault-password-file", dest="password_file")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    args = ap.parse_args(argv)
    if args.after and not args.new or args.new and (args.delete or args.equal):
        ap.error("--after goes with --new, and --new not with --delete or --equal")
    try:
        run(args)
    except (Refused, AnsibleVaultError, OSError, yaml.YAMLError) as exc:
        # A YAML error quotes the text around it, which here is secret: name the problem, not the content
        message = "the vault text is not valid YAML" if isinstance(exc, yaml.YAMLError) else str(exc)
        print(f"set_vault_key: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
