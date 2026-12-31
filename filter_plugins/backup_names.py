"""Backup file names: the one place that builds and reads them (owner request 2026-12-27: systematic, no one-offs).

    <backup_base_dir>/<host>/<kind>/<host>_<kind>_<name>_<YYYY-MM-DD_HHMMSS>.<ext>
    /backup/core/appdata/core_appdata_infra_2026-12-27_020000.tar.gz

    host   short inventory name of the machine the data came from (never an address)
    kind   one of KINDS below; it fixes the extension
    name   what is in the file: the stack, the config file (docker_run, unraid_os, proxmox...), the AMP instance, the
           database server, or <database server>.<database>
    stamp  start of the backup run in local time (TIMEZONE below), so two runs on one day never overwrite each other

Every job goes through these filters. scripts/check_backup_names.py fails on a backup name or glob written by hand.

    {{ inventory_hostname | backup_name('appdata', _stack, ansible_facts.date_time.epoch) }}      -> the file name
    {{ backup_base_dir | backup_path(<file name>) }}                                              -> where it lives
    {{ backup_base_dir | backup_files('appdata', _stack, host=inventory_hostname) }}              -> newest first

Files from before 2026-12-27 were renamed once with scripts/rename_backups.py. An old offline or offsite copy still has
its old name: run that script on the folder it was restored to before using it.

backup_files lists directories, on the controller (filters run there). Python standard library only, no Ansible.
"""

import hashlib
import json
import os
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

# Named here, not taken from the environment: Semaphore does not pass its TZ on to the playbooks (they run in UTC), a
# run from a shell would then give the same backup another time.
TIMEZONE = ZoneInfo('America/Chicago')

# kind -> the extensions it may have; the first is the default
KINDS = {
    'appdata': ('tar.gz',),            # application data of one stack, or of a whole docker_run host
    'config': ('tar.gz', 'zip'),       # configuration of a host or appliance (UniFi Protect exports a zip)
    'game': ('tar.gz',),               # one AMP game server instance
    'database': ('sql.gz', 'sql'),     # dump of one database
    'dbroles': ('sql.gz',),            # roles / grants of one database server
    'images': ('txt',),                # image versions running when the appdata was archived
    'inventory': ('json', 'txt.gz'),   # lists exported next to a backup (devices, cameras, AMP registry, unRAID's files)
    'crash': ('txt',),                 # text of a host's crash records (tasks/host/crash_text.yaml)
    'manifest': ('json',),             # what one run left behind: backup_manifest below
}

_NAME_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]*')
_FILE_RE = re.compile(r'(?P<host>[a-z0-9-]+)_(?P<kind>[a-z]+)_(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)'
                      r'_(?P<stamp>\d{4}-\d{2}-\d{2}_\d{6})\.(?P<ext>[a-z.]+)')


def backup_host(host):
    """The short name of an inventory host: core.example.lan -> core. An address is refused (it names no machine)."""
    host = str(host).strip().lower()
    short = host.split('.')[0]
    if re.fullmatch(r'[\d.]+', host) or ':' in host or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', short):
        raise ValueError('backup_host: %r is not a host name' % host)
    return short


def _kind(kind):
    kind = str(kind).strip().lower()
    if kind not in KINDS:
        raise ValueError('unknown backup kind %r (one of: %s)' % (kind, ', '.join(KINDS)))
    return kind


def backup_name(host, kind, name, epoch, ext=''):
    """The file name of a new backup. ``epoch``: start of the run (ansible_facts.date_time.epoch)."""
    kind = _kind(kind)
    ext = str(ext or KINDS[kind][0]).lstrip('.')
    if ext not in KINDS[kind]:
        raise ValueError('backup_name: a %s backup cannot be a .%s (%s)' % (kind, ext, ', '.join(KINDS[kind])))
    name = str(name)
    if not _NAME_RE.fullmatch(name):
        raise ValueError('backup_name: %r cannot be part of a file name' % name)
    return '%s_%s_%s_%s.%s' % (backup_host(host), kind, name, backup_stamp(epoch), ext)


def backup_stamp(epoch):
    """The time stamp in the names of a run that started at ``epoch``."""
    if int(epoch) <= 0:
        raise ValueError('backup_stamp: no start time')
    return datetime.fromtimestamp(int(epoch), TIMEZONE).strftime('%Y-%m-%d_%H%M%S')


def backup_parse(path):
    """{host, kind, name, stamp, ext} of a backup file, or None for any other file."""
    m = _FILE_RE.fullmatch(os.path.basename(str(path)))
    if m and m.group('kind') in KINDS and m.group('ext') in KINDS[m.group('kind')]:
        return m.groupdict()
    return None


def backup_when(path):
    """When a backup was taken, for alerts: '2026-12-27 02:00'. The file's own name when it is not a backup file."""
    parsed = backup_parse(path)
    if not parsed:
        return os.path.basename(str(path))
    return '%s %s:%s' % (parsed['stamp'][:10], parsed['stamp'][11:13], parsed['stamp'][13:15])


def backup_path(base, filename):
    """The full path of a file named by backup_name: its directory follows from its name."""
    parsed = backup_parse(filename)
    if not parsed or os.path.basename(str(filename)) != str(filename):
        raise ValueError('backup_path: %r is not a backup file name' % filename)
    return os.path.join(str(base), parsed['host'], parsed['kind'], filename)


def _listdir(path):
    try:
        return sorted(os.listdir(path))
    except (FileNotFoundError, NotADirectoryError):
        return []


def backup_files(base, kind, name='', host='', date='', before=0, exts=None, server=''):
    """The backups of one kind under ``base``, newest first (by file time, then path).

    name   -- the stack, config file, instance, database or database server ('' = all)
    host   -- only backups of this host ('' = any). Two hosts can run the same stack (infra), so pass it when known.
    date   -- only backups of this day (YYYY-MM-DD; a prefix works)
    before -- only files older than this epoch (rollback: taken before the update)
    exts   -- only these extensions
    server -- kind database: the database container. Without it a bare database name matches on any server.

    Returns [{path, file, mtime, age_days, host, kind, name, stamp, ext}].
    """
    base, kind, name, date = str(base), _kind(kind), str(name or ''), str(date or '').strip()
    if server and name:
        name = '%s.%s' % (server, name)
    any_server = kind == 'database' and '.' not in name
    before, now, out = float(before or 0), time.time(), []
    for h in [backup_host(host)] if host else _listdir(base):
        folder = os.path.join(base, h, kind)
        for filename in _listdir(folder):
            p = backup_parse(filename)
            if not p or (p['host'], p['kind']) != (h, kind) or not p['stamp'].startswith(date):
                continue
            if name and name not in (p['name'], p['name'].split('.', 1)[-1] if any_server else p['name']):
                continue
            if exts and p['ext'] not in exts:
                continue
            path = os.path.join(folder, filename)
            mtime = os.stat(path).st_mtime
            if before and mtime >= before:
                continue
            out.append(dict(p, path=path, file=filename, mtime=mtime, age_days=round((now - mtime) / 86400, 1)))
    return sorted(out, key=lambda f: (f['mtime'], f['path']), reverse=True)


def backup_find_each(base, names, kind, **kwargs):
    """backup_files for each of ``names``, shaped like a looped ansible.builtin.find: [{item, files}] (archive_pick)."""
    return [{'item': n, 'files': backup_files(base, kind, n, **kwargs)} for n in names or []]


def backup_latest(base, kind, name='', **kwargs):
    """The path of the newest backup backup_files finds, or ''."""
    found = backup_files(base, kind, name, **kwargs)
    return found[0]['path'] if found else ''


def backup_latest_each(base, names, kind, **kwargs):
    """backup_latest for each of ``names``: [{item: name, stdout: path or ''}] (the shape of a looped `ls | head -1`,
    which the verify and restore tasks read)."""
    return [{'item': n, 'stdout': backup_latest(base, kind, n, **kwargs)} for n in names or []]


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def backup_manifest(base, host, job, epoch, run='', rows=None):
    """What one backup run of ``host`` left under ``base``: the content of its manifest file.

    Read from the share, not from what the run believes it stored: every file whose name carries the run's stamp, also
    the database dumps such a run takes from other hosts.

    job  -- the config file of the job (docker_stacks, unraid_os, db_primary_mariadb...)
    run  -- the stamp of the whole run ('' = this host's own). A run over several hosts gives every host its own stamp
            and all of them the same ``run``: that is what ties an app on one host to its database on another.
    rows -- the run's results: {file or file_name, failed or backup_rc, paths (in the archive), missing (paths that were
            not there)}

    Returns {format, run, stamp, host, job, complete, failed: [name], files: [{file, host, kind, name, size, sha256,
    paths, missing}]}; paths and missing only where a row names them. ``files`` is empty when nothing was stored.
    """
    stamp = backup_stamp(epoch)
    details, failed = {}, []
    for row in rows or []:
        filename = str(row.get('file') or row.get('file_name') or '')
        details[filename] = {k: list(row[k]) for k in ('paths', 'missing') if row.get(k)}
        if row.get('failed') or row.get('backup_rc'):
            failed.append((backup_parse(filename) or {'name': filename})['name'])
    files = []
    for h in _listdir(str(base)):
        for kind in KINDS:
            for filename in _listdir(os.path.join(str(base), h, kind)) if kind != 'manifest' else []:
                p = backup_parse(filename)
                if p and (p['host'], p['kind'], p['stamp']) == (h, kind, stamp):
                    path = os.path.join(str(base), h, kind, filename)
                    files.append(dict({'file': filename, 'host': h, 'kind': kind, 'name': p['name'],
                                       'size': os.path.getsize(path), 'sha256': _sha256(path)},
                                      **details.get(filename, {})))
    return {'format': 1, 'run': str(run or stamp), 'stamp': stamp, 'host': backup_host(host), 'job': str(job),
            'complete': not failed, 'failed': sorted(failed), 'files': files}


def _manifests(base):
    """({run: [its files, of all its hosts]}, [names of the manifests that cannot be read]) under ``base``."""
    runs, broken = {}, []
    for f in backup_files(base, 'manifest'):
        try:
            with open(f['path'], encoding='utf-8') as fh:
                content = json.load(fh)
            if content['format'] != 1:
                raise ValueError('format %r' % content['format'])
            runs.setdefault(content['run'], []).extend(
                dict(entry, failed=entry['name'] in content['failed']) for entry in content['files'])
        except (OSError, ValueError, KeyError, TypeError):
            broken.append(f['file'])
    return runs, sorted(broken)


def backup_run(base, parts, date=''):
    """The newest backup run that holds every one of ``parts``, so a restore never mixes two runs.

    Only manifests are read, never dates or file times: the hosts of one run have different stamps, and the nightly
    dumps of a day are a run of their own.

    parts -- [{kind, name, host}] (backup.py app_backup_parts); host '' = any host
    date  -- only runs that started on this day (YYYY-MM-DD, or longer: YYYY-MM-DD_HHMMSS names one run)

    Returns {run, files, newer, skipped, broken}:
      run     -- its stamp, '' when no run holds everything
      files   -- {kind: {name: {path, file, sha256, failed, paths, missing...}}}; a database is named without its server.
                 failed: the run stored this file but reported a failure for it (the stack did not start again, say)
      newer   -- one line per part that a later run also holds: what restoring this run leaves behind
      skipped -- one line per later run that holds some of the parts and why it was not taken
      broken  -- manifests that cannot be read
    """
    runs, broken = _manifests(base)
    label = {id(p): '%s %s' % (p['kind'], p['name']) for p in parts}
    newer, skipped, seen = [], [], set()
    for run in sorted(runs, reverse=True):
        found, lacks = {}, []
        for p in parts:
            entry = next((e for e in runs[run] if (e['kind'], e['name']) == (p['kind'], p['name'])
                          and (not p.get('host') or e['host'] == backup_host(p['host']))), None)
            path = backup_path(base, entry['file']) if entry else ''
            if not entry:
                lacks.append('no ' + label[id(p)])
            elif not os.path.isfile(path):
                lacks.append('%s is gone from the share' % entry['file'])
            elif os.path.getsize(path) != entry['size']:
                lacks.append('%s has another size than the run stored' % entry['file'])
            else:
                found[id(p)] = dict(entry, path=path)
        if found and not lacks and run.startswith(str(date or '').strip()):
            files = {}
            for p in parts:
                name = p['name'].split('.', 1)[-1] if p['kind'] == 'database' else p['name']
                files.setdefault(p['kind'], {})[name] = found[id(p)]
            return {'run': run, 'files': files, 'newer': newer, 'skipped': skipped, 'broken': broken}
        if found and lacks:
            skipped.append('%s: %s' % (run, ', '.join(lacks)))
        for p in parts:
            if id(p) in found and id(p) not in seen:
                seen.add(id(p))
                newer.append('%s: %s' % (label[id(p)], run))
    return {'run': '', 'files': {}, 'newer': newer, 'skipped': skipped, 'broken': broken}


def run_gaps(base, run, apps):
    """The apps that could not be restored from this one backup run, one sentence each with the reason; [] = all could.

    run  -- the stamp of the run
    apps -- {app: its parts} (backup.py apps_on)
    """
    out = []
    for app, parts in sorted((apps or {}).items()):
        found = backup_run(base, parts, run)
        if not found['run']:
            why = next((line.split(': ', 1)[1] for line in found['skipped'] if line.startswith(run + ': ')),
                       'the run holds nothing of it')
            out.append('%s (%s)' % (app, why))
    return out


class FilterModule(object):
    def filters(self):
        return {
            'backup_run': backup_run,
            'run_gaps': run_gaps,
            'backup_manifest': backup_manifest,
            'backup_stamp': backup_stamp,
            'backup_name': backup_name,
            'backup_when': backup_when,
            'backup_path': backup_path,
            'backup_files': backup_files,
            'backup_find_each': backup_find_each,
            'backup_latest': backup_latest,
            'backup_latest_each': backup_latest_each,
        }
