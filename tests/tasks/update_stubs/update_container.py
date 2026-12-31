"""Stub of unRAID update_container for tests/tasks/test_docker_update_rollback.py: rebuilds the named container on the
image its tag points at now (as dockerman does from the template). Shares the docker stub state ($DOCKER_STATE)."""

import json
import os
import sys

with open(os.environ['DOCKER_STATE']) as f:
    s = json.load(f)
s.setdefault('calls', []).append(['update_container'] + sys.argv[1:])
breaks = s.get('update_breaks', {}).get(sys.argv[1])     # what goes wrong: keeps_old, stopped or gone
for cid, c in list(s['containers'].items()):
    if c['name'] == sys.argv[1] and breaks != 'keeps_old':
        c['image_id'] = s['tags'].get(c['image'], c['image_id'])
        if breaks == 'stopped':
            c['status'] = 'exited'
        if breaks == 'gone':
            del s['containers'][cid]
with open(os.environ['DOCKER_STATE'], 'w') as f:
    json.dump(s, f, indent=1)
