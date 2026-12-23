"""Backup / restore filters.

archive_pick is the newest-archive choice of tasks/restore/discover_archives.yaml (plan PR 2; it replaced
db_archive_map and the discovery blocks copied in dr_rebuild, build_ubuntu, test_backup_restore and restore_app).
backup_prune_candidates is new logic (offline retention, backup_offline.yaml). Both have direct unit tests.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ _da_stack_found.results | archive_pick(allow_missing) }}
    {{ _old_files.files | backup_prune_candidates(_all_files.files, 4) }}
"""

import os
import re

# Date / time stamps in backup file names: 2026-12-01, 20261201, 2026-12-01_031500, 20261201T031500, 20261201_0300,
# epoch seconds or milliseconds, and dotted version numbers (UniFi autobackup_9.0.114_...). Replaced by one marker so
# every copy of the same backup lands in the same retention group.
_STAMP_RE = re.compile(
    r'\d{4}-?\d{2}-?\d{2}(?:[T_-]?\d{2}[:-]?\d{2}(?:[:-]?\d{2})?Z?)?'
    r'|\d{10,}'
    r'|\d+(?:\.\d+){2,}'
)


def archive_pick(results, allow_missing=''):
    """Newest archive per name from a looped `ansible.builtin.find` (tasks/restore/discover_archives.yaml).

    results       -- the registered loop results: [{item: <name>, files: [{path, mtime}, ...]}]; skipped items
                     (no `files`) count as missing.
    allow_missing -- comma-separated names (or a list) that may have no archive.

    Returns {'picked': {name: newest path}, 'missing': [names without an archive, not allowed],
    'allowed': [names without an archive that allow_missing covers]}, names in loop order. Newest = highest mtime,
    then the lexically last path, so the choice is stable when two files share an mtime.
    """
    if isinstance(allow_missing, str):
        allowed_set = {n.strip() for n in allow_missing.split(',') if n.strip()}
    else:
        allowed_set = {str(n).strip() for n in (allow_missing or []) if str(n).strip()}
    picked, missing, allowed = {}, [], []
    for r in results or []:
        name = r.get('item')
        files = r.get('files') or []
        if files:
            best = max(files, key=lambda f: (float(f.get('mtime', 0)), f.get('path', '')))
            picked[name] = best['path']
        elif name in allowed_set:
            allowed.append(name)
        else:
            missing.append(name)
    return {'picked': picked, 'missing': missing, 'allowed': allowed}


def backup_retention_group(path):
    """Retention group of a backup file: its directory plus its name with every date/time/version stamp replaced.

    /backup/auth/backup_auth_appdata_2026-12-01.tar.gz -> ('/backup/auth', 'backup_auth_appdata_#.tar.gz')
    Files of different apps or subtypes in one directory (all DB dumps sit in /backup/databases, docker_run and
    unraid_os archives share /backup/<host>) stay in separate groups.
    """
    return os.path.dirname(path), _STAMP_RE.sub('#', os.path.basename(path))


def backup_prune_candidates(old_files, all_files, keep=4):
    """The files of ``old_files`` that may be deleted: everything except the newest ``keep`` of each retention group.

    old_files -- find results ({path, mtime, ...}) already past the age limit
    all_files -- find results for every file under the same root (no age filter), to rank each group by mtime
    keep      -- copies to keep per group whatever their age (owner decision 2026-12-09: keep newest N)

    A backup job that stopped producing new files therefore keeps its last ``keep`` copies instead of losing all of
    them once they age out. Returns the old_files entries (dicts) in their original order.
    """
    keep = int(keep)
    groups = {}
    for f in list(all_files) + list(old_files):          # old_files are a subset; listed again in case they are not
        groups.setdefault(backup_retention_group(f['path']), {})[f['path']] = float(f.get('mtime', 0))
    protected = set()
    for members in groups.values():
        newest = sorted(members.items(), key=lambda kv: (kv[1], kv[0]), reverse=True)[:max(keep, 0)]
        protected.update(path for path, _ in newest)
    return [f for f in old_files if f['path'] not in protected]


class FilterModule(object):
    def filters(self):
        return {
            'archive_pick': archive_pick,
            'backup_prune_candidates': backup_prune_candidates,
        }
