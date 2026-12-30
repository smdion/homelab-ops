"""Look inside a VM that was restored for a rehearsal: do its databases answer, and which containers run?

Started in the VM through the Proxmox guest agent (tasks/pve/look_inside_vm.yaml), as `python3 - '<json>'` with this file
on stdin: the VM has no network, so nothing can be copied to it or asked over SSH. Reads only. Waits for the databases
itself, because a VM without a network boots slowly (it waits for the network first).

The argument: {"databases": [{"container", "engine": "postgres"|"mariadb", "user", "names": [...]}], "wait": seconds}
Prints one line of JSON: {"databases": {"<container>/<name>": tables or "why not"}, "containers": {name: status},
"failed_units": [...], "waited": seconds}. The passwords stay in the VM: each container has its own.
"""
import json
import subprocess
import sys
import time

TABLES = "SELECT count(*) FROM information_schema.tables WHERE table_schema NOT IN ('pg_catalog', 'information_schema')"


def run(*command):
    """(worked, output or the last line of the error)"""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        return False, str(error)
    lines = (done.stderr or done.stdout).strip().splitlines()
    return done.returncode == 0, done.stdout.strip() if done.returncode == 0 else (lines[-1] if lines else 'no answer')


def tables(server, name):
    """The number of tables of a database, or why it cannot be told."""
    if server['engine'] == 'postgres':
        ok, out = run('docker', 'exec', server['container'], 'psql', '-U', server['user'], '-d', name, '-Atc', TABLES)
    else:
        ok, out = run('docker', 'exec', server['container'], 'sh', '-c',
                      'MYSQL_PWD="$MYSQL_ROOT_PASSWORD" exec mysql -N -u "$1" -e "$2"', 'sh', server['user'],
                      "SELECT count(*) FROM information_schema.tables WHERE table_schema = '%s'" % name)
    return int(out) if ok and out.isdigit() else (out[-200:] or 'no answer')


def containers():
    ok, out = run('docker', 'ps', '-a', '--format', '{{.Names}}\t{{.Status}}')
    return dict(line.split('\t', 1) for line in out.splitlines() if '\t' in line) if ok else {}


def main():
    want = json.loads(sys.argv[1])
    start, databases, seen = time.time(), {}, {}
    while True:
        databases = {'%s/%s' % (s['container'], n): tables(s, n) for s in want['databases'] for n in s['names']}
        seen = containers()
        settled = all(isinstance(t, int) for t in databases.values()) and not any('starting' in s for s in seen.values())
        if (settled and (seen or not want.get('docker', True))) or time.time() - start > want['wait']:
            break
        time.sleep(5)
    ok, units = run('systemctl', '--failed', '--no-legend', '--plain')
    print(json.dumps({'databases': databases, 'containers': seen, 'waited': int(time.time() - start),
                      'failed_units': [u.split()[0] for u in units.splitlines() if u.strip()] if ok else []}))


main()
