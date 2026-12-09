"""Backup / restore filters.

db_archive_map replaces an inline Jinja program (named in its docstring) and returns
exactly what that program returned. tests/filter_plugins/ renders the original
Jinja next to it on the same inputs and asserts equal results.
backup_prune_candidates is new logic (offline retention, backup_offline.yaml) with direct unit tests.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ _db_dump_results.results | default([]) | db_archive_map }}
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


def db_archive_map(results):
    """{database name: newest dump path} from the "Find latest SQL dump per database" loop.

    results -- the registered loop results: [{item: <db name>, stdout: <path or ''>}]; skipped items have no
               stdout. Databases without a dump (empty stdout) are left out; a name seen twice keeps its last path.

    Replaces the dict(... | zip(...)) chain duplicated in dr_rebuild.yaml and build_ubuntu.yaml. Its keys, in
    order, are the names with a dump, so ``map | list | intersect(names)`` gives the per-engine lists too.
    """
    return {r['item']: r['stdout'] for r in results if 'stdout' in r and r['stdout'] != ''}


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
            'db_archive_map': db_archive_map,
            'backup_prune_candidates': backup_prune_candidates,
        }
