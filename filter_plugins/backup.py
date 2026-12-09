"""Backup / restore filters.

Each filter replaces an inline Jinja program (named in its docstring) and returns
exactly what that program returned. tests/filter_plugins/ renders the original
Jinja next to each filter on the same inputs and asserts equal results.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ _db_dump_results.results | default([]) | db_archive_map }}
"""


def db_archive_map(results):
    """{database name: newest dump path} from the "Find latest SQL dump per database" loop.

    results -- the registered loop results: [{item: <db name>, stdout: <path or ''>}]; skipped items have no
               stdout. Databases without a dump (empty stdout) are left out; a name seen twice keeps its last path.

    Replaces the dict(... | zip(...)) chain duplicated in dr_rebuild.yaml and build_ubuntu.yaml. Its keys, in
    order, are the names with a dump, so ``map | list | intersect(names)`` gives the per-engine lists too.
    """
    return {r['item']: r['stdout'] for r in results if 'stdout' in r and r['stdout'] != ''}


class FilterModule(object):
    def filters(self):
        return {
            'db_archive_map': db_archive_map,
        }
