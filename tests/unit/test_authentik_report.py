"""The weekly Authentik report: files/authentik/authentik_fingerprint.py (in the container) and filter_plugins/authentik.py."""

import json
import sys
from pathlib import Path

import pytest
import yaml
from ansible.errors import AnsibleFilterError

ROOT = Path(__file__).resolve().parents[2]
for _d in ('files/authentik', 'filter_plugins'):
    sys.path.insert(0, str(ROOT / _d))

import authentik_fingerprint as fp  # noqa: E402
from authentik import MARKER, authentik_report  # noqa: E402

CONFIG = yaml.safe_load((ROOT / 'vars/configs/records/authentik.yaml').read_text())

EXPORT = '''
context: {}
entries:
- model: authentik_core.application
  identifiers: {slug: a}
  attrs: {name: A, provider: !Find [authentik_core.provider, [pk, 1]]}
- model: authentik_core.group
  identifiers: {name: staff}
  attrs: {is_superuser: false, users: [1]}
- model: authentik_core.group
  identifiers: {name: admins}
  attrs: {is_superuser: true, users: [1]}
- model: authentik_providers_oauth2.oauth2provider
  identifiers: {name: P}
  attrs: {client_secret: s3cret, property_mappings: [x, y]}
- model: authentik_providers_oauth2.scopemapping
  identifiers: {name: default, managed: goauthentik.io/providers/oauth2/scope-email}
  attrs: {expression: v1}
- model: authentik_stages_password.passwordstage
  identifiers: {name: pw}
  attrs: {}
- model: authentik_stages_authenticator_duo.duodevice
  identifiers: {pk: 1}
  attrs: {name: phone}
- model: authentik_core.token
  identifiers: {identifier: t}
  attrs: {key: tok}
'''


def changed(old, new):
    a, b = fp.fingerprints(EXPORT), fp.fingerprints(EXPORT.replace(old, new))
    assert EXPORT != EXPORT.replace(old, new)
    return [name for name in a if a[name] != b[name]]


def test_objects_land_in_their_section_and_runtime_objects_do_not_count():
    counts = {k: v['count'] for k, v in fp.fingerprints(EXPORT).items() if v['count']}
    assert counts == {'applications': 1, 'groups': 2, 'providers': 1, 'login flows': 1}


@pytest.mark.parametrize('old,new,sections', [
    ('name: A,', 'name: B,', ['applications']),
    ('[pk, 1]', '[pk, 2]', ['applications']),
    ('s3cret', 'other', ['providers']),                               # a changed secret is noticed, never shown
    ('[x, y]', '[y, x]', []),                                         # order means nothing
    ('is_superuser: false, users: [1]', 'is_superuser: false, users: [1, 2]', []),   # daily use
    ('is_superuser: true, users: [1]', 'is_superuser: true, users: [1, 2]', ['groups']),   # a new admin
    ('expression: v1', 'expression: v2', []),                         # Authentik's own default mapping
    ('key: tok', 'key: tik', []),
])
def test_what_changes_a_fingerprint(old, new, sections):
    assert changed(old, new) == sections


def test_an_unknown_kind_of_object_shows_up_as_other():
    assert fp.section_of('authentik_brandnew.thing') == 'other'


def output(sections, changes=()):
    return 'banner\n' + MARKER + json.dumps({'sections': sections, 'changes': list(changes)}) + '\n'


def test_report():
    want = {'groups': {'count': 2, 'sha256': 'a'}, 'policies': {'count': 1, 'sha256': 'b'}}
    assert authentik_report(output(want), want) == {'drift': [], 'changes': [], 'record': {}}
    live = {'groups': {'count': 2, 'sha256': 'x'}, 'policies': {'count': 3, 'sha256': 'y'}}
    report = authentik_report(output(live, ['c']), want)
    assert report == {'drift': ['groups: changed (still 2)', 'policies: 3, recorded 1'], 'changes': ['c'], 'record': live}
    assert authentik_report(output({}), want)['drift'][0].startswith('groups: recorded, but')


def test_no_report_line_is_an_error_not_in_sync():
    with pytest.raises(AnsibleFilterError):
        authentik_report('Traceback ...', {})


def test_the_recorded_sections_are_the_ones_the_script_reports():
    assert list(CONFIG['authentik_sections']) == list(fp.fingerprints('entries: []'))
