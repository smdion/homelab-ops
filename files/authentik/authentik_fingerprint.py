"""Fingerprint Authentik's configuration (tasks/monitoring/authentik_check.yaml). Read-only.

Runs inside the authentik_worker container: `docker exec -e AK_DAYS=8 authentik_worker ak shell -c "<this file>"`. It reads
Authentik's own blueprint export, which holds secrets, and prints only a count and a SHA-256 per section, plus who
changed which object in the last AK_DAYS days (Authentik's event log). Nothing secret leaves the container.

Last line of the output: AUTHENTIK_REPORT {"sections": {<section>: {count, sha256}}, "changes": [...]}
"""

import hashlib
import io
import json
import os
import re
from collections import defaultdict
from datetime import timedelta

import yaml

# First match wins. Not configuration, or changed by Authentik itself: users, tokens, devices, notifications, ...
SECTIONS = [
    (None, r'authentik_(events|tasks_schedules|enterprise|blueprints|crypto)\.|authentik_core\.(user|token|objectattribute)$'
           r'|(device|connection)$'),
    ('applications', r'authentik_core\.application$'),
    ('access rules', r'authentik_policies\.policybinding$'),
    ('property mappings', r'mapping$'),
    ('providers', r'authentik_providers_'),
    ('groups', r'authentik_core\.group$|authentik_rbac\.role$'),
    ('login flows', r'authentik_(flows|stages_\w+)\.'),
    ('policies', r'authentik_policies_'),
    ('sign-in sources', r'authentik_sources_'),
    ('outposts and brand', r'authentik_(outposts|brands|tenants)\.'),
    ('other', r''),
]


class _Loader(yaml.SafeLoader):
    pass


def _tag(loader, suffix, node):
    """A blueprint tag (!Find, !KeyOf, ...) as plain data."""
    if isinstance(node, yaml.ScalarNode):
        return ['!' + suffix, loader.construct_scalar(node)]
    if isinstance(node, yaml.SequenceNode):
        return ['!' + suffix, loader.construct_sequence(node, True)]
    return ['!' + suffix, loader.construct_mapping(node, True)]


_Loader.add_multi_constructor('!', _tag)


def section_of(model):
    return next(name for name, pattern in SECTIONS if re.search(pattern, model))


def _plain(value):
    """Order-free: Authentik returns related objects in no fixed order."""
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return sorted((_plain(v) for v in value), key=lambda v: json.dumps(v, sort_keys=True, default=str))
    return value


def fingerprints(export):
    found = defaultdict(list)
    for entry in yaml.load(export, Loader=_Loader)['entries']:
        model, attrs = entry['model'], dict(entry.get('attrs') or {})
        ids = dict(entry.get('identifiers') or {})
        section = section_of(model)
        managed = attrs.get('managed') or ids.get('managed')
        if section is None or (section == 'property mappings' and str(managed or '').startswith('goauthentik.io/')):
            continue   # Authentik ships and updates its default mappings itself
        if model == 'authentik_core.group' and not attrs.get('is_superuser'):
            attrs.pop('users', None)   # membership is daily use, except for who is an admin
        found[section].append(_plain({'model': model, 'ids': ids, 'attrs': attrs}))
    names = [name for name, _ in SECTIONS if name]
    return {name: {'count': len(found[name]),
                   'sha256': hashlib.sha256(json.dumps(_plain(found[name]), sort_keys=True, default=str).encode())
                   .hexdigest()}
            for name in names}


def changes(days):
    """['2026-12-26 changed <section>: <object> by <user>', ...], newest first, one per object and day."""
    from authentik.events.models import Event
    from django.utils.timezone import now
    verbs = {'model_created': 'created', 'model_updated': 'changed', 'model_deleted': 'deleted'}
    out = []
    for event in Event.objects.filter(action__in=list(verbs), created__gte=now() - timedelta(days=days)) \
            .order_by('-created').iterator():
        model = event.context.get('model') or {}
        section = section_of('%s.%s' % (model.get('app'), model.get('model_name')))
        if section is None:
            continue
        line = '%s %s %s: %s by %s' % (event.created.date(), verbs[event.action], section, model.get('name'),
                                       (event.user or {}).get('username') or 'authentik')
        if line not in out:
            out.append(line)
    return out


def main():
    from django.core.management import call_command
    buffer = io.StringIO()
    call_command('export_blueprint', stdout=buffer)
    report = {'sections': fingerprints(buffer.getvalue()), 'changes': changes(int(os.environ.get('AK_DAYS', '8')))}
    print('AUTHENTIK_REPORT ' + json.dumps(report))


if os.environ.get('AK_DAYS'):
    main()
