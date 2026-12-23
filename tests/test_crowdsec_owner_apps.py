"""The owner app-traffic CrowdSec whitelist (templates/crowdsec/owner-apps-whitelist.yaml.j2, owner decision 2026-12-23).

The owner was banned by crowdsecurity/http-crawl-non_statics while using their own apps from a network outside the
whitelisted IPs. The whitelist exempts only successful GET/HEAD responses on the owner's app endpoints, so scanners
(4xx, forward-auth 302s, login POSTs) still reach every scenario. These tests render the template from the real
definitions and check its shape and safety rules; cscli explain proofs against real log lines are in the PR body.
"""

import json
import re
from pathlib import Path

import jinja2
import yaml

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / 'templates' / 'crowdsec' / 'owner-apps-whitelist.yaml.j2'
DEFS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'crowdsec_definitions.yaml').read_text())['crowdsec']
CONTAINERS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'container_definitions.yaml').read_text())
VMS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'vm_definitions.yaml').read_text())
HOSTS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'host_definitions.yaml').read_text())
DOMAIN = 'example.test'


def _defs_root(doc, key):
    return doc.get(key, doc) if isinstance(doc, dict) else doc


def render():
    text = TEMPLATE.read_text()
    header, body = text.split('\n', 1)
    # Ansible's template module applies the #jinja2 header; apply the same options here.
    assert header == '#jinja2: trim_blocks: True, lstrip_blocks: True'
    env = jinja2.Environment(trim_blocks=True, lstrip_blocks=True, undefined=jinja2.StrictUndefined)
    env.filters['to_json'] = json.dumps
    out = env.from_string(body).render(crowdsec=DEFS, vault_domain_ext=DOMAIN)
    return out, yaml.safe_load(out)


def _find_app(app):
    """Where an app's definition lives (containers, VMs or hosts), with its proxy settings."""
    for doc in (CONTAINERS, VMS, HOSTS):
        for root in (_defs_root(doc, 'container_definitions'), _defs_root(doc, 'vm_definitions'),
                     _defs_root(doc, 'host_definitions')):
            if isinstance(root, dict) and app in root and isinstance(root[app], dict):
                return root[app]
    return None


def _subdomains(entry):
    proxy = entry.get('proxy') or {}
    labels = (entry.get('compose') or {}).get('labels') or {}
    subs = {proxy.get('subdomain'), labels.get('homelab.proxy.subdomain')}
    for loc in (proxy.get('locations') or []):
        subs.add((loc or {}).get('subdomain'))
    return {s for s in subs if s}


def _forward_auth(entry):
    proxy = entry.get('proxy') or {}
    labels = (entry.get('compose') or {}).get('labels') or {}
    return proxy.get('auth') is True or str(labels.get('homelab.proxy.auth', '')).lower() == 'true'


def test_renders_valid_parser_whitelist():
    _, doc = render()
    assert doc['name'] == 'homelab/owner-app-traffic'
    assert doc['whitelist']['reason']
    exprs = doc['whitelist']['expression']
    assert len(exprs) == sum((1 if a.get('forward_auth') else 0) + (1 if a.get('paths') else 0)
                             + (1 if a.get('user_agents') else 0) for a in DEFS['owner_app_traffic'])


def test_filter_only_successful_get_head():
    _, doc = render()
    f = doc['filter']
    assert "evt.Meta.http_verb in ['GET', 'HEAD']" in f
    statuses = re.search(r"evt\.Meta\.http_status in (\[[^\]]*\])", f).group(1)
    assert sorted(yaml.safe_load(statuses)) == sorted(DEFS['owner_app_ok_statuses'])
    # never an error, auth-failure or redirect status (scanners and forward-auth 302s must still count)
    assert all(s.startswith('2') or s in ('101', '304') for s in DEFS['owner_app_ok_statuses'])


def test_every_expression_pins_one_owner_host():
    _, doc = render()
    hosts = {a['subdomain'] + '.' + DOMAIN for a in DEFS['owner_app_traffic']}
    for e in doc['whitelist']['expression']:
        m = re.match(r"evt\.Meta\.target_fqdn == '([^']+)'", e)
        assert m and m.group(1) in hosts, e


def test_no_login_or_auth_endpoints_exempt():
    out, _ = render()
    for bad in ('/api/tokens', "'/auth", '/login', 'auth.' + DOMAIN, '/admin'):
        assert bad not in out, bad


def test_subdomains_match_the_definitions():
    for a in DEFS['owner_app_traffic']:
        entry = _find_app(a['app'])
        assert entry is not None, a['app']
        assert a['subdomain'] in _subdomains(entry), (a['app'], a['subdomain'])


def test_forward_auth_entries_really_have_forward_auth():
    """A forward-auth entry exempts the whole host: only valid if SWAG puts Authentik in front of it."""
    for a in DEFS['owner_app_traffic']:
        if a.get('forward_auth'):
            assert _forward_auth(_find_app(a['app'])), a['app']
            assert not a.get('paths'), a['app']


def test_home_assistant_app_user_agent():
    _, doc = render()
    assert any("http_user_agent startsWith 'Home Assistant/'" in e and 'home.' + DOMAIN in e
               for e in doc['whitelist']['expression'])


def test_deploy_writes_host_first_log_format():
    """The whitelist needs evt.Meta.target_fqdn: crowdsec.log must be written with $host first."""
    play = yaml.safe_load((ROOT / 'deploy_crowdsec_configs.yaml').read_text())
    tasks = [t for p in play for blk in (p.get('tasks') or []) for t in (blk.get('block') or [blk])]
    byname = {t.get('name'): t for t in tasks}
    fmt = byname['SWAG nginx.conf — ensure the crowdsec log_format exists']['ansible.builtin.lineinfile']
    assert "'$host $remote_addr - $remote_user [$time_local] " in fmt['line']
    log = byname['SWAG nginx.conf — ensure dedicated CrowdSec file access_log exists (crowdsec format)']
    assert log['ansible.builtin.lineinfile']['line'].strip() == 'access_log /config/log/nginx/crowdsec.log crowdsec;'
    render_task = byname['Render CrowdSec config templates']
    assert {'src': 'owner-apps-whitelist.yaml.j2', 'dest': 'parsers/s02-enrich/homelab-owner-apps.yaml'} in render_task['loop']
