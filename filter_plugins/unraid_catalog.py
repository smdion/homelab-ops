"""The unRAID container catalog (the stacks of vars/definitions/stacks/ an unRAID server runs), by host and by label.

Plan PR 20a (homelab-docs tasks/repo-structure-proposal.md 1.4 and 1.6). Used by scripts/gen_definitions.py, which
writes the lists the playbooks read as plain data, and by scripts/check_container_catalog.py. The lists are generated,
not computed at run time: a run-time expression that fails behind a `default([])` would turn into an empty exclude
list, and the appdata backup would then stop the Semaphore container that is running it.

unraid_catalog_report (plan PR 20b) is the one Ansible filter: tasks/monitoring/unraid_catalog_check.yaml.
"""

import copy
import hashlib
import json
import re


def container_name(key, entry):
    """The live container name, by the rule compose.j2 uses."""
    compose = entry.get('compose') or {}
    service = compose.get('service_name') or key.replace('_', '-')
    return compose.get('container_name') or service


def label_is(entry, label, value):
    labels = (entry.get('compose') or {}).get('labels') or {}
    return str(labels.get(label, '')).strip().lower() == value


def host_entries(stacks, containers):
    """{catalog key: entry} for the containers of these stacks, stack by stack in the order given."""
    return {k: e for s in stacks or [] for k, e in (containers or {}).items() if e.get('stack') == s}


def presence_names(stacks, containers):
    """The containers a host must be running (unraid_containers): all but homelab.presence: "false"."""
    return [container_name(k, e) for k, e in host_entries(stacks, containers).items()
            if not label_is(e, 'homelab.presence', 'false')]


def names_with_label(containers, label):
    """Sorted, unique names of the containers whose label is "true"."""
    return sorted({container_name(k, e) for k, e in (containers or {}).items() if label_is(e, label, 'true')})


def update_names(stacks, containers):
    """The containers of a host the update job may touch: all but homelab.update.exclude: "true"."""
    return [container_name(k, e) for k, e in host_entries(stacks, containers).items()
            if not label_is(e, 'homelab.update.exclude', 'true')]


def with_unraid_containers(resolved_model, containers):
    """The host model with unraid_host.containers filled in from each unRAID host's stacks."""
    model = copy.deepcopy(resolved_model)
    for entry in model.get('hosts', {}).values():
        block = entry.get('unraid_host')
        if block is not None:
            block['containers'] = presence_names(block.get('stacks'), containers)
    return model


# ── Drift: the catalog against what runs (plan PR 20b) ───────────────────────────────────────────────────────────

BASE_ENV = {'baseenv': ['TZ'], 'baseuid': ['TZ', 'PUID', 'PGID', 'UMASK']}   # what compose.j2's anchors add
# Added by unRAID itself: HOST_* always, and the template's port settings on host and custom networks.
UNRAID_ENV = re.compile(r'^(HOST_(OS|HOSTNAME|CONTAINERNAME)|(TCP|UDP)_PORT_\d+)$')


def _bind(text):
    """A bind in one spelling: no trailing slashes, `rw` (the default) dropped, options sorted."""
    parts = str(text).replace('${APPSDIR}', '/mnt/user/appdata').split(':')
    options = sorted(o for o in (parts[2] if len(parts) > 2 else '').split(',') if o and o != 'rw')
    return ':'.join([p.rstrip('/') or '/' for p in parts[:2]] + ([','.join(options)] if options else []))


def _image(text):
    return text if ':' in text.rsplit('/', 1)[-1] else text + ':latest'


def _port(text):
    ports, _, proto = str(text).partition('/')
    return '%s/%s' % (ports, proto or 'tcp')


def _wanted(entry, stacks):
    """The catalog entry in the shape files/unraid/unraid_containers.py reports."""
    compose = entry['compose']
    command = compose.get('command')
    return {
        'image': _image('%s:%s' % (entry['image'], entry['tag'])),
        'network': compose.get('network_mode') or stacks[entry['stack']]['network'],
        'address': compose.get('static_ip'),
        'ports': {_port(p) for p in compose.get('ports') or []},
        'binds': {_bind(b) for b in compose.get('volumes') or []},
        'env': set(BASE_ENV.get(compose.get('base'), [])) | set(compose.get('environment') or {}),
        'devices': {str(d).split(':')[0] for d in compose.get('devices') or []},
        'privileged': bool(compose.get('privileged')),
        'command_sha256': hashlib.sha256(json.dumps(command).encode()).hexdigest() if command else None,
    }


def unraid_catalog_drift(live, stacks_of_host, containers, stacks):
    """One line per difference between one host's containers and the catalog. Names settings, never their values.

    live            files/unraid/unraid_containers.py output for the host
    stacks_of_host  the host's unraid_host.stacks
    """
    if not isinstance(live, list) or not live:
        raise ValueError('unraid_catalog_drift: the host reported no containers')
    want = {container_name(k, e): _wanted(e, stacks) for k, e in host_entries(stacks_of_host, containers).items()}
    have = {c['name']: c for c in live}
    out = ['%s: in the catalog, not on the host' % n for n in sorted(set(want) - set(have))]
    out += ['%s: on the host, not in the catalog' % n for n in sorted(set(have) - set(want))]
    for name in sorted(set(want) & set(have)):
        w, h = want[name], have[name]
        if _image(h['image']) != w['image']:
            out.append('%s: image is %s, catalog has %s' % (name, _image(h['image']), w['image']))
        for field in ('network', 'address', 'privileged'):
            if h[field] != w[field]:
                out.append('%s: %s is %s, catalog has %s' % (name, field, h[field] or 'none', w[field] or 'none'))
        env = {e for e in h['env'] if not UNRAID_ENV.match(e)}
        for field, label, live_set, extra in (
                ('ports', 'port', {_port(p) for p in h['ports']}, None),
                ('binds', 'folder', {_bind(b) for b in h['binds']}, None),
                ('devices', 'device', set(h['devices']), None),
                # A variable the image sets itself is not a setting someone added.
                ('env', 'setting', env, env - set(h['image_env']))):
            out += ['%s: %s %s is missing on the host' % (name, label, x) for x in sorted(w[field] - live_set)]
            out += ['%s: %s %s is not in the catalog' % (name, label, x)
                    for x in sorted((live_set if extra is None else extra) - w[field])]
        if h['command_sha256'] != w['command_sha256']:
            out.append('%s: the start command differs' % name)
    return out


def unraid_catalog_report(results, containers, stacks):
    """Every host's drift as '<host> <line>'. results: loop results with item {key: host, value: its stacks}."""
    return ['%s %s' % (r['item']['key'], line) for r in results
            for line in unraid_catalog_drift(json.loads(r['stdout']), r['item']['value'], containers, stacks)]


class FilterModule:
    def filters(self):
        return {'unraid_catalog_report': unraid_catalog_report}
