"""filter_plugins/proxmox_notify.py and templates/proxmox/discord_webhook_body.hbs.j2 (plan live fix L2 / O1).

New logic (no Jinja program to compare with). Live inputs are shaped like the real API output: PVE
GET /cluster/notifications/endpoints/webhook returns body and header values base64-encoded and secret names only.
The body template is checked by rendering it with Jinja, then filling the handlebars parts the way PVE/PBS would,
and parsing the multipart result.
"""

import base64
import json
import re

import proxmox_notify as pn
import pytest
import yaml
from conftest import ROOT, render

TARGETS = [{'name': 'discord-error', 'severity': 'error', 'status': 'Failed', 'color': 16711680},
           {'name': 'discord-warning', 'severity': 'warning', 'status': 'Warning', 'color': 16753920}]
URL = 'https://discord.com/api/webhooks/{{ secrets.id }}/{{ secrets.token }}'
BOUNDARY = 'pve-notify-7f3a91c2'
COMMENT = 'Managed by homelab-ops'
BODIES = {'discord-error': 'BODY-E\r\n', 'discord-warning': 'BODY-W\r\n'}


def b64(text):
    return base64.b64encode(text.encode()).decode()


def desired():
    return pn.proxmox_notify_desired(TARGETS, BODIES, URL, BOUNDARY, COMMENT)


def live_webhook(name, body, **over):
    """A webhook target as the PVE API returns it."""
    w = {'name': name, 'url': URL, 'method': 'post', 'body': b64(body),
         'header': ['name=Content-Type,value=' + b64('multipart/form-data; boundary=' + BOUNDARY)],
         'secret': ['name=id', 'name=token'], 'comment': COMMENT, 'origin': 'user-created'}
    w.update(over)
    return w


def live_matcher(name, severity, target, **over):
    m = {'name': name, 'mode': 'all', 'match-severity': [severity], 'target': [target], 'comment': COMMENT,
         'origin': 'user-created'}
    m.update(over)
    return m


LIVE_OK_W = [live_webhook('discord-error', 'BODY-E\r\n'), live_webhook('discord-warning', 'BODY-W\r\n')]
LIVE_OK_M = [live_matcher('route-discord-error', 'error', 'discord-error'),
             live_matcher('route-discord-warning', 'warning', 'discord-warning'),
             # builtins are ignored
             {'name': 'default-matcher', 'mode': 'all', 'target': ['mail-to-root'], 'origin': 'builtin'}]
JOBS_OK = [{'id': 'backup-1', 'notification-mode': 'notification-system'}]


def test_today_everything_is_missing():
    """The live state on 2026-12-22: no webhook, only the builtin default matcher, jobs already in system mode."""
    plan = pn.proxmox_notify_plan(desired(), [], LIVE_OK_M[2:], JOBS_OK, 'notification-system', 'vzdump job')
    assert plan['create_endpoints'] == ['discord-error', 'discord-warning']
    assert plan['create_matchers'] == ['route-discord-error', 'route-discord-warning']
    assert plan['fix_jobs'] == [] and not plan['in_sync']
    assert plan['findings'] == ['webhook target discord-error: missing', 'webhook target discord-warning: missing',
                                'matcher route-discord-error: missing', 'matcher route-discord-warning: missing']


def test_in_sync_reads_base64_and_json_text():
    plan = pn.proxmox_notify_plan(desired(), json.dumps(LIVE_OK_W), LIVE_OK_M, json.dumps(JOBS_OK),
                                  'notification-system')
    assert plan['in_sync'] and plan['findings'] == []


def test_header_as_dicts_is_accepted():
    """PBS (and some PVE versions) return the header list as objects."""
    w = [live_webhook('discord-error', 'BODY-E\r\n',
                      header=[{'name': 'Content-Type',
                               'value': b64('multipart/form-data; boundary=' + BOUNDARY)}],
                      secret=[{'name': 'id'}, {'name': 'token'}]),
         LIVE_OK_W[1]]
    assert pn.proxmox_notify_plan(desired(), w, LIVE_OK_M, JOBS_OK, 'notification-system')['in_sync']


def test_endpoint_differences_are_named():
    w = [live_webhook('discord-error', 'OLD\r\n', secret=['name=id'], disable=1), LIVE_OK_W[1]]
    plan = pn.proxmox_notify_plan(desired(), w, LIVE_OK_M, JOBS_OK, 'notification-system')
    assert plan['update_endpoints'] == ['discord-error']
    assert plan['findings'] == ['webhook target discord-error: differs (body, secret (token missing), disabled)']


def test_matcher_extra_rules_and_target():
    m = [live_matcher('route-discord-error', 'error', 'other', **{'invert-match': True}), LIVE_OK_M[1]]
    plan = pn.proxmox_notify_plan(desired(), LIVE_OK_W, m, JOBS_OK, 'notification-system')
    assert plan['update_matchers'] == ['route-discord-error']
    assert plan['findings'] == ['matcher route-discord-error: differs (target, extra rules (invert-match))']


def test_jobs_and_datastores_in_the_wrong_mode():
    jobs = [{'id': 'a', 'notification-mode': 'legacy-sendmail'}, {'id': 'b'}]
    plan = pn.proxmox_notify_plan(desired(), LIVE_OK_W, LIVE_OK_M, jobs, 'notification-system', 'vzdump job')
    assert plan['fix_jobs'] == ['a', 'b']
    assert plan['findings'][0] == 'vzdump job a: notification-mode legacy-sendmail, want notification-system'
    assert plan['findings'][1] == 'vzdump job b: notification-mode auto, want notification-system'
    stores = [{'name': 'unraid', 'notification-mode': 'notification-system'}, {'name': 'x'}]
    plan = pn.proxmox_notify_plan(desired(), LIVE_OK_W, LIVE_OK_M, stores, 'notification-system', 'datastore',
                                  'name')
    assert plan['fix_jobs'] == ['x']


def test_endpoint_params_base64_and_secrets_only_when_asked():
    want = desired()['endpoints']['discord-error']
    p = pn.proxmox_notify_endpoint_params(want, 'discord-error')
    assert 'secret' not in p and p['name'] == 'discord-error' and p['disable'] == 0
    assert base64.b64decode(p['body']).decode() == 'BODY-E\r\n'
    assert p['header'] == ['name=Content-Type,value=' + b64('multipart/form-data; boundary=' + BOUNDARY)]
    p = pn.proxmox_notify_endpoint_params(want, None, {'id': '123', 'token': 'abc'}, True)
    assert 'name' not in p
    assert p['secret'] == ['name=id,value=' + b64('123'), 'name=token,value=' + b64('abc')]
    with pytest.raises(ValueError):
        pn.proxmox_notify_endpoint_params(want, None, {'id': '123', 'token': ''}, True)


def test_cli_args_repeat_lists():
    params = pn.proxmox_notify_matcher_params(desired()['matchers']['route-discord-error'], 'route-discord-error')
    assert pn.proxmox_notify_cli_args(params) == [
        '--mode', 'all', '--match-severity', 'error', '--target', 'discord-error', '--comment', COMMENT,
        '--disable', '0', '--name', 'route-discord-error']
    assert pn.proxmox_notify_cli_args({'delete': ['a', 'b']}) == ['--delete', 'a', '--delete', 'b']


def test_repo_config_shape():
    cfg = yaml.safe_load((ROOT / 'group_vars/all/35_proxmox_notifications.yaml').read_text())
    assert {t['severity'] for t in cfg['proxmox_notify_targets']} == {'error', 'warning'}
    assert set(cfg['proxmox_notify_products']) == {'pve', 'pbs'}
    assert not cfg['pve_notify_apply'] and not cfg['pbs_notify_apply'] and not cfg['proxmox_notify_rotate_secret']


# ── the body template ───────────────────────────────────────────────────────

def fill_handlebars(text, note):
    """Render the handlebars subset the body uses, as PVE/PBS would (no HTML escaping)."""
    def value(path):
        cur = note
        for part in path.split('.'):
            cur = cur.get(part) if isinstance(cur, dict) else None
        return cur

    def if_block(m):
        return m.group(2) if value(m.group(1)) else (m.group(4) or '')

    text = re.sub(r'\{\{#if ([\w.-]+)\}\}(.*?)(\{\{else\}\}(.*?))?\{\{/if\}\}', if_block, text, flags=re.S)
    text = re.sub(r'\{\{ json ([\w.-]+) \}\}', lambda m: json.dumps(value(m.group(1))), text)
    text = re.sub(r'\{\{ escape ([\w.-]+) \}\}', lambda m: json.dumps(value(m.group(1)))[1:-1], text)
    return text.replace('{{ message }}', note['message'])


@pytest.mark.parametrize('note', [
    {'title': 'vzdump backup status (pve1): backup failed', 'message': 'line 1\nline "2"\n' + 'x' * 9000,
     'severity': 'error', 'fields': {'type': 'vzdump', 'hostname': 'pve1'}},
    {'title': 'Test notification', 'message': 'hello', 'severity': 'error', 'fields': {}},
])
def test_body_is_a_valid_multipart_discord_post(note):
    cfg = yaml.safe_load((ROOT / 'group_vars/all/35_proxmox_notifications.yaml').read_text())
    tmpl = (ROOT / 'templates/proxmox/discord_webhook_body.hbs.j2').read_text()
    rendered = render(tmpl, {'proxmox_notify_boundary': cfg['proxmox_notify_boundary'],
                             'discord_thumbnail_default': 'https://example.invalid/t.png',
                             '_pn_target': TARGETS[0], '_pn_product': cfg['proxmox_notify_products']['pve']})
    body = fill_handlebars(rendered, note)
    sep = '--' + cfg['proxmox_notify_boundary']
    assert body.rstrip().endswith(sep + '--')
    parts = [p for p in body.split(sep) if p.strip() not in ('', '--')]
    assert len(parts) == 2
    head, payload = parts[0].split('\n\n', 1)
    assert 'name="payload_json"' in head
    embed = json.loads(payload)['embeds'][0]
    assert embed['title'] == note['title'] and embed['color'] == 16711680
    assert embed['author']['name'] == note['fields'].get('hostname', 'Proxmox VE')
    assert embed['description'] == ('Failed — vzdump' if note['fields'].get('type') else 'Failed')
    assert [f['name'] for f in embed['fields']] == ['Severity', 'Type']
    assert all(f['value'] for f in embed['fields'])  # Discord rejects an empty field value
    assert len(json.dumps(embed)) < 6000  # the long text goes in the file, not the embed
    fhead, ftext = parts[1].split('\n\n', 1)
    assert 'filename="notification.txt"' in fhead and note['message'] in ftext
