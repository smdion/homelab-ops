#!/usr/bin/env python3
"""Rename backup files from before 2026-12-27 to the names of filter_plugins/backup_names.py. One-time move.

Kept while old offline / offsite copies can still turn up (Synology deleted/ 90 days, B2 3 months): run it on a folder
restored from one of those before using it. Delete this script and its test after 2027-04-01.

  plan   on a checkout: old name -> new name for every file of a listing, nothing is touched
             find <base> -type f -printf '%T@\\t%P\\n' > listing
             python3 scripts/rename_backups.py plan listing --server-host postgres-immich=<host> > plan.tsv
         Exits 1 when a backup cannot be placed or two files would get one name.
  apply  on the machine that holds the files (Python standard library only)
             python3 rename_backups.py apply <base> plan.tsv            shows what it would do
             python3 rename_backups.py apply <base> plan.tsv --yes      does it
         --undo reverses it; --allow-missing skips planned files this copy does not have. It checks every rename before
         the first one and never overwrites a file. Contents, times, owners and modes stay; new folders copy the owner
         and mode of the old one; old folders that end up empty are removed.

An old name does not say everything the new one does. The rest comes from the definitions: a stack's host, a database's
server (and that server's host), a host's config file. A stack on several hosts (infra) had one shared name, so only
the archive of the host that ran last survived: the last host of vm_definitions.
The new time stamp is the file time, or the date of the old name when the two are more than a day apart.
"""
import argparse
import os
import re
import sys
import time
from datetime import date, datetime
from pathlib import Path

DATE = r'_(?P<date>\d{4}-\d{2}-\d{2})\.'
# (pattern, kind, name, whose): name None = from the match; whose = where the host comes from
OLD = [(re.compile(p), kind, name, whose) for p, kind, name, whose in (
    (r'backup_amp_(?P<name>.+?)(?:_config)?' + DATE + r'(?P<ext>tar\.gz)', 'game', None, 'folder'),
    (r'backup_(?P<name>.+)_config' + DATE + r'(?P<ext>tar\.gz|zip)', 'config', None, 'folder'),
    (r'backup_(?P<name>.+)_appdata' + DATE + r'(?P<ext>tar\.gz)', 'appdata', None, 'stack'),
    (r'backup_(?P<name>.+)' + DATE + r'versions\.(?P<ext>txt)', 'images', None, 'stack'),
    (r'pg_roles_(?P<name>.+)' + DATE + r'(?P<ext>sql\.gz)', 'dbroles', None, 'server'),
    (r'grants' + DATE + r'(?P<ext>sql\.gz)', 'dbroles', 'mariadb', 'server'),
    (r'backup_(?P<name>.+)' + DATE + r'(?P<ext>sql\.gz|sql)', 'database', None, 'database'),
    (r'amp_instances' + DATE + r'(?P<ext>json)', 'inventory', 'amp_registry', 'folder'),
    (r'amp_instance_inventory' + DATE + r'(?P<ext>json)', 'inventory', 'amp_instances', 'folder'),
    (r'unifi_device_inventory' + DATE + r'(?P<ext>json)', 'inventory', 'unifi_devices', 'folder'),
    (r'protect_camera_inventory' + DATE + r'(?P<ext>json)', 'inventory', 'protect_cameras', 'folder'),
)]
# The config file a host is backed up with, by inventory group (backup_hosts.yaml config_file)
GROUP_CONFIG = {'unraid': 'unraid_os', 'pve': 'proxmox', 'pve_standalone': 'proxmox', 'pbs': 'proxmox',
                'pikvm': 'pikvm', 'unifi_network': 'unifi_network', 'unifi_protect': 'unifi_protect'}
# Stacks that were split up on 2026-12-30: the definitions do not know them any more
OLD_STACKS = {'auth': 'core', 'media': 'core', 'apps': 'apps', 'monitoring': 'apps'}


class Facts:
    """What the definitions say about hosts, stacks and databases."""

    def __init__(self, root, server_host=None):
        import yaml

        class Loader(yaml.SafeLoader):
            pass
        Loader.add_multi_constructor('!', lambda loader, suffix, node: None)

        def load(path, key=None):
            data = yaml.load((Path(root) / path).read_text(), Loader)
            return data[key] if key else data
        hosts = load('vars/definitions/hosts.yaml', 'host_model')['hosts']
        self.stack_host = dict(OLD_STACKS)
        for host, d in load('vars/definitions/generated/vm_definitions.yaml', 'vm_definitions').items():
            for stack in d.get('stacks') or []:
                self.stack_host[stack] = host
        self.config = {}
        for host, d in hosts.items():
            for stack in (d.get('docker_stacks') or {}).get('stacks') or []:
                self.stack_host.setdefault(stack, str(d.get('hostname') or host).lower())    # the VPS
            for group in d.get('groups') or []:
                if group in GROUP_CONFIG:
                    self.config[str(d.get('hostname') or host).lower()] = GROUP_CONFIG[group]
        containers = load('vars/definitions/generated/container_definitions.yaml', 'container_definitions')
        self.server_host, self.database = dict(server_host or {}), {}
        db_servers = load('vars/definitions/db_servers.yaml', 'db_servers')
        for app in load('vars/definitions/generated/app_definitions.yaml', 'app_definitions').values():
            if not app.get('db_config'):
                continue
            server = db_servers[app['db_config']]['db_container_name']
            for db in app.get('db_names') or []:
                self.database[db] = server
            host = self.stack_host.get((containers.get(server) or {}).get('stack'))
            if host:
                self.server_host.setdefault(server, host)


def new_name(path, mtime, facts):
    """(new relative path, '') or (None, reason) for one old file; reason '' = not a backup file."""
    folder, _, filename = path.rpartition('/')
    match = next(((m, *rest) for m, *rest in ((o[0].fullmatch(filename), *o[1:]) for o in OLD) if m), None)
    if not match:
        return None, ''
    m, kind, name, whose = match
    name = name or m.group('name')
    short = folder.split('.')[0].lower()
    if whose == 'folder':
        host = short
        if kind == 'config':
            name = facts.config.get(host)
            if not name:
                return None, 'no config file known for host %s' % host
    elif whose == 'stack' and name == folder and '.' in folder:
        host, name = short, 'docker_run'                      # the whole-host archive of a docker_run host
    elif whose == 'stack':
        host = facts.stack_host.get(name)
    elif whose == 'server':
        host = facts.server_host.get(name)
    else:
        server = facts.database.get(name)
        if not server:
            return None, 'no server known for database %s' % name
        host, name = facts.server_host.get(server), '%s.%s' % (server, name)
    if not host:
        return None, 'no host known for %s %s' % (kind, name)
    when = datetime.fromtimestamp(float(mtime))
    named = date.fromisoformat(m.group('date'))
    stamp = when.strftime('%Y-%m-%d_%H%M%S') if abs((when.date() - named).days) <= 1 else '%s_000000' % named
    return '%s/%s/%s_%s_%s_%s.%s' % (host, kind, host, kind, name, stamp, m.group('ext')), ''


def plan(lines, facts, parse):
    """(moves [(old, new)], problems, ignored) for a listing of 'mtime<TAB>relative path' lines."""
    moves, problems, ignored, taken = [], [], [], {}
    entries = sorted(line.rstrip('\n').split('\t', 1)[::-1] for line in lines if line.strip())
    for path, _ in entries:
        if parse(path):
            taken[path] = path                                # already has a new name
    for path, mtime in entries:
        if path in taken:
            continue
        new, reason = new_name(path, mtime, facts)
        if not new:
            (problems if reason else ignored).append('%s: %s' % (path, reason) if reason else path)
        elif not parse(new):
            problems.append('%s: %s is not a valid new name' % (path, new))
        elif new in taken:
            problems.append('%s: %s is already the name of %s' % (path, new, taken[new]))
        else:
            taken[new] = path
            moves.append((path, new))
    return moves, problems, ignored


def apply(base, moves, undo=False, allow_missing=False, yes=False):
    """Do (or preview) the renames. Returns (done or planned, missing); raises SystemExit before touching anything."""
    pairs = [(new, old) if undo else (old, new) for old, new in moves]
    missing = [a for a, _ in pairs if not os.path.isfile(os.path.join(base, a))]
    clash = [b for a, b in pairs if a not in missing and os.path.lexists(os.path.join(base, b))]
    bad = [p for pair in pairs for p in pair if p.startswith('/') or '..' in p.split('/')]
    if clash or bad or (missing and not allow_missing):
        sys.exit('nothing renamed: %d missing, %d targets exist, %d bad paths: %s' % (
            len(missing), len(clash), len(bad), ', '.join((missing if not allow_missing else []) + clash + bad)[:2000]))
    todo = [p for p in pairs if p[0] not in missing]
    if yes:
        for a, b in todo:
            src, dst = os.path.join(base, a), os.path.join(base, b)
            _make_dirs(base, os.path.dirname(b), os.stat(os.path.dirname(src)))
            os.rename(src, dst)
        for folder in sorted({os.path.dirname(a) for a, _ in todo}, key=len, reverse=True):
            while folder:
                try:
                    os.rmdir(os.path.join(base, folder))      # only when empty
                except OSError:
                    break
                folder = os.path.dirname(folder)
    return todo, missing


def _make_dirs(base, folder, like):
    path = base
    for part in folder.split('/'):
        path = os.path.join(path, part)
        if not os.path.isdir(path):
            os.mkdir(path)
            os.chmod(path, like.st_mode & 0o7777)
            if os.geteuid() == 0:
                os.chown(path, like.st_uid, like.st_gid)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest='command', required=True)
    p = sub.add_parser('plan')
    p.add_argument('listing')
    p.add_argument('--server-host', action='append', default=[], metavar='SERVER=HOST')
    a = sub.add_parser('apply')
    a.add_argument('base')
    a.add_argument('plan')
    for flag in ('--yes', '--undo', '--allow-missing'):
        a.add_argument(flag, action='store_true')
    args = ap.parse_args(argv)
    if args.command == 'plan':
        root = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(root / 'filter_plugins'))
        from backup_names import backup_parse
        facts = Facts(root, dict(s.split('=', 1) for s in args.server_host))
        moves, problems, ignored = plan(Path(args.listing).read_text().splitlines(), facts, backup_parse)
        for old, new in moves:
            print('%s\t%s' % (old, new))
        for text in problems:
            print('PROBLEM %s' % text, file=sys.stderr)
        for text in ignored:
            print('left alone: %s' % text, file=sys.stderr)
        print('%d to rename, %d problems, %d left alone (time zone %s)' % (
            len(moves), len(problems), len(ignored), time.tzname[0]), file=sys.stderr)
        return 1 if problems else 0
    moves = [tuple(line.split('\t')) for line in Path(args.plan).read_text().splitlines() if line]
    todo, missing = apply(args.base, moves, args.undo, args.allow_missing, args.yes)
    print('%s %d of %d, %d not here' % ('renamed' if args.yes else 'would rename', len(todo), len(moves), len(missing)))
    return 0


if __name__ == '__main__':
    sys.exit(main())
