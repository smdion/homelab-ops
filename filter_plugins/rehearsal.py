"""What a restored VM must have inside to count as a good rehearsal (rehearse_restore.yaml).

Pure Python with no Ansible imports.
"""


def rehearsal_expect(vm, db_servers):
    """What to look for in a restored copy of ``vm`` (an entry of vm_definitions), as the argument of
    files/restore/look_inside.py, without its ``wait``: every database of the servers that run on this VM."""
    databases = [{'container': s['db_container_name'], 'engine': 'postgres' if s['is_postgres'] else 'mariadb',
                  'user': s['db_username'], 'names': sorted(s['db_names'])}
                 for _, s in sorted(db_servers.items()) if s['db_host'] == vm['vm_hostname']]
    return {'databases': databases, 'docker': bool(vm.get('stacks'))}


def rehearsal_findings(look, expect):
    """{ok, problems: [text], notes: [text], summary} of what look_inside.py found.

    A problem fails the rehearsal: a database that does not answer or has no tables, or a Docker host without a running
    container. Containers that do not run are only a note: without a network many cannot, and that is not the image.
    """
    problems, notes = [], []
    found = look.get('databases') or {}
    wanted = ['%s/%s' % (s['container'], n) for s in expect['databases'] for n in s['names']]
    for name in wanted:
        answer = found.get(name, 'was not looked at')
        if not isinstance(answer, int):
            problems.append('database %s: %s' % (name, answer))
        elif answer == 0:
            problems.append('database %s has no tables' % name)
    containers = look.get('containers') or {}
    up = [n for n, s in containers.items() if s.startswith('Up') and 'unhealthy' not in s and 'starting' not in s]
    if expect['docker'] and not up:
        problems.append('no container runs')
    down = sorted(set(containers) - set(up))
    if down:
        notes.append('not running well, which can be the missing network: %s' % ', '.join(down))
    if look.get('failed_units'):
        notes.append('failed services: %s' % ', '.join(look['failed_units']))
    parts = ['it boots']
    if wanted:
        good = [n for n in wanted if isinstance(found.get(n), int) and found[n] > 0]
        parts.append('%d of %d databases answer, with %d tables' % (len(good), len(wanted), sum(found[n] for n in good)))
    if expect['docker']:
        parts.append('%d of %d containers run' % (len(up), len(containers)))
    return {'ok': not problems, 'problems': problems, 'notes': notes, 'summary': ', '.join(parts)}


class FilterModule(object):
    def filters(self):
        return {'rehearsal_expect': rehearsal_expect, 'rehearsal_findings': rehearsal_findings}
