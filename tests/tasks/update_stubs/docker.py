"""Stub `docker` for tests/tasks/test_docker_update_rollback.py (the test prepends a shebang and puts it first on PATH).

Plays images, tags, a registry and containers for files/docker/update_stack.sh, files/docker/update_unraid.sh and
tasks/docker/rollback_images.yaml. State is a JSON file ($DOCKER_STATE), rewritten after every call:
  images      {image id: {"repo_digests": [...], "version"}}  on disk; a pruned image is absent
  tags        {image ref: image id}                        what a tag points at locally
  registry    {image ref or repo@sha256 digest: image id}  what `docker pull` / `compose pull` fetches
  containers  {container id: {"name", "service", "image", "image_id", "status"}}
  pull_fail   [image refs whose pull fails with "manifest unknown"]
  up_fail     true: `docker compose up` exits 1
  calls       every argv, appended (for assertions)
"""

import json
import os
import sys

STATE = os.environ['DOCKER_STATE']


def load():
    with open(STATE) as f:
        return json.load(f)


def save(s):
    with open(STATE, 'w') as f:
        json.dump(s, f, indent=1)


def resolve(s, ref):
    """An image ref, id or digest -> the local image id, or None."""
    if ref in s['images']:
        return ref
    if ref in s['tags']:
        return s['tags'][ref]
    if '@sha256:' in ref:
        iid = s['registry'].get(ref)
        return iid if iid in s['images'] else None
    return None


def container(s, key):
    for cid, c in s['containers'].items():
        if key in (cid, c['name']):
            return cid, c
    return None, None


def fetch(s, ref):
    if ref in s.get('pull_fail', []) or ref not in s['registry']:
        sys.stderr.write('Error response from daemon: manifest unknown: %s\n' % ref)
        return 1
    iid = s['registry'][ref]
    s['images'].setdefault(iid, {'repo_digests': []})
    if '@sha256:' not in ref:
        s['tags'][ref] = iid
    return 0


def fmt_container(c, fmt):
    if fmt == '{{.Image}}':
        return c['image_id']
    if fmt == '{{.Config.Image}}':
        return c['image']
    if fmt == '{{.State.Status}}':
        return c.get('status', 'running')
    if fmt.startswith('{{index .Config.Labels'):
        return '<no value>'
    raise SystemExit('stub: unknown container format %s' % fmt)


def compose(s, args):
    sub = args[0]
    rest = [a for a in args[1:] if not a.startswith('-')]
    if sub == 'ps':
        svc = rest[0] if rest else None
        for cid, c in s['containers'].items():
            if c.get('service') == svc:
                print(cid)
                break
        return 0
    if sub == 'pull':
        services = rest or [c['service'] for c in s['containers'].values()]
        rc = 0
        for svc in services:
            for c in s['containers'].values():
                if c.get('service') == svc and fetch(s, c['image']) != 0:
                    rc = 1
        return rc
    if sub == 'up':
        if s.get('up_fail'):
            sys.stderr.write('stub: compose up failed\n')
            return 1
        for svc in rest:
            for c in s['containers'].values():
                if c.get('service') == svc:
                    c['image_id'] = s['tags'].get(c['image'], c['image_id'])
        return 0
    raise SystemExit('stub: unknown compose call %s' % args)


def main(argv):
    s = load()
    s.setdefault('calls', []).append(argv)
    rc = 0
    try:
        if argv[0] == 'info':
            rc = 0
        elif argv[0] == 'compose':
            rc = compose(s, argv[1:])
        elif argv[0] == 'pull':
            rc = fetch(s, argv[1])
        elif argv[0] == 'tag':
            iid = resolve(s, argv[1])
            if iid is None:
                sys.stderr.write('Error response from daemon: No such image: %s\n' % argv[1])
                rc = 1
            else:
                s['tags'][argv[2]] = iid
        elif argv[:2] == ['image', 'inspect']:
            args = argv[2:]
            fmt = None
            if args[0] == '--format':
                fmt, args = args[1], args[2:]
            iid = resolve(s, args[0])
            if iid is None:
                sys.stderr.write('Error: No such image: %s\n' % args[0])
                rc = 1
            elif fmt is None:
                print(json.dumps([{'Id': iid, 'RepoDigests': s['images'][iid].get('repo_digests', [])}], indent=1))
            elif fmt == '{{.Id}}':
                print(iid)
            elif fmt == '{{index .RepoDigests 0}}':
                d = s['images'][iid].get('repo_digests', [])
                if d:
                    print(d[0])
                else:
                    sys.stderr.write('template: :1:2: executing "" at <index .RepoDigests 0>: index out of range\n')
                    rc = 1
            else:
                raise SystemExit('stub: unknown image format %s' % fmt)
        elif argv[0] == 'inspect':
            fmt, key = argv[2], argv[3]
            _, c = container(s, key)
            if c is None and key in s['images'] and 'image.version' in fmt:
                print(s['images'][key].get('version', '<no value>'))
            elif c is None:
                rc = 1
            else:
                print(fmt_container(c, fmt))
        else:
            raise SystemExit('stub: unknown docker call %s' % argv)
    finally:
        save(s)
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
