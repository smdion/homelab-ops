"""Container log rotation (plan O7, audit #75).

- compose.j2 gives every service without its own `logging:` the docker_logging_default (local driver, rotated).
- Services that set `logging:` keep theirs (authentik's syslog to CrowdSec, homepage and swag's capped json-file).
- Without docker_logging_default the output has no logging block.
- roles/docker_host/tasks/daemon_config.yaml merges the log defaults into any existing daemon.json, validates it with
  dockerd, and never restarts the daemon.
"""

import base64
import json
import re
from pathlib import Path

import yaml
from ansible.parsing.dataloader import DataLoader
from ansible.template import Templar, trust_as_template

ROOT = Path(__file__).resolve().parents[2]

DEFS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'container_definitions.yaml').read_text())['container_definitions']
STACKS = yaml.safe_load((ROOT / 'vars' / 'definitions' / 'stack_definitions.yaml').read_text())['stack_definitions']
SECRETS = yaml.safe_load((ROOT / 'vars' / 'secrets.yaml.example').read_text())
DEFAULT = yaml.safe_load((ROOT / 'group_vars' / 'all' / '45_docker.yaml').read_text())['docker_logging_default']
# Vault keys the definitions read that the example vault does not hold: a placeholder each, so every stack renders.
PLACEHOLDERS = {k: '10.0.0.1' for k in sorted(set(re.findall(
    r'\bvault_[a-z0-9_]+', (ROOT / 'vars' / 'definitions' / 'container_definitions.yaml').read_text())) - set(SECRETS))}


def _trust(value):
    if isinstance(value, str):
        return trust_as_template(value)
    if isinstance(value, dict):
        return {k: _trust(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_trust(v) for v in value]
    return value


def _compose_stack(stack, with_default=True):
    members = {k: v for k, v in DEFS.items() if v.get('stack') == stack}
    variables = dict(SECRETS, container_definitions=_trust(members), stack_definitions=_trust(STACKS),
                     _current_stack=stack, inventory_hostname='core', docker_mem_limit='1g',
                     docker_restart='unless-stopped', docker_tz='UTC', docker_puid=1000, docker_pgid=1000,
                     docker_umask='022', docker_appsdir='/opt', _test_mode=False, **PLACEHOLDERS)
    if with_default:
        variables['docker_logging_default'] = DEFAULT
    text = (ROOT / 'roles' / 'docker_stacks' / 'templates' / 'compose.j2').read_text()
    return yaml.safe_load(Templar(loader=DataLoader(), variables=variables).template(trust_as_template(text)))


def _service(compose, name):
    svc_name = DEFS[name].get('compose', {}).get('service_name', name.replace('_', '-'))
    return compose['services'].get(svc_name) or compose['services'][name]


def test_default_is_rotated_local_driver():
    assert DEFAULT['driver'] == 'local'
    assert DEFAULT['options'] == {'max-size': '20m', 'max-file': '5'}


def test_every_compose_service_has_bounded_logs():
    # A service with no `logging:` gets the rotated default (test_services_without_own_logging_get_the_default);
    # one that sets its own must bound it too, or ship it off-host over syslog.
    services = {k: v for k, v in DEFS.items() if v.get('stack') in STACKS and v.get('compose')}
    assert services
    for name, c in services.items():
        log = c['compose'].get('logging')
        if log is None or log.get('driver') == 'syslog':
            continue
        assert log.get('options', {}).get('max-size'), '%s sets unbounded logging' % name


def test_services_without_own_logging_get_the_default():
    name = next(k for k, v in DEFS.items()
                if v.get('stack') in STACKS and 'logging' not in v.get('compose', {}) and v.get('compose'))
    log = _service(_compose_stack(DEFS[name]['stack']), name)['logging']
    assert log == {'driver': 'local', 'options': {'max-size': '20m', 'max-file': '5'}}


def test_explicit_logging_is_kept():
    swag = _service(_compose_stack('proxy'), 'swag')['logging']
    assert swag['driver'] == 'json-file' and swag['options']['max-size'] == '10m'
    authentik = _service(_compose_stack('authentik'), 'authentik')['logging']
    assert authentik['driver'] == 'syslog'   # CrowdSec's authentik acquisition depends on it
    assert authentik['options']['tag'] == 'authentik'


def test_renderers_without_the_default_are_unchanged():
    name = next(k for k, v in DEFS.items()
                if v.get('stack') in STACKS and 'logging' not in v.get('compose', {}) and v.get('compose'))
    assert 'logging' not in _service(_compose_stack(DEFS[name]['stack'], with_default=False), name)


# ── daemon.json ─────────────────────────────────────────────────────────────────────────────────────────────────

DOCKER_HOST = ROOT / 'roles' / 'docker_host' / 'tasks'
TASKS = yaml.safe_load((DOCKER_HOST / 'daemon_config.yaml').read_text())


def _merge(existing):
    merge = next(t for t in TASKS if 'ansible.builtin.set_fact' in t)['ansible.builtin.set_fact']
    merge = merge['_docker_host_daemon_json']
    current = {} if existing is None else {'content': base64.b64encode(json.dumps(existing).encode()).decode()}
    variables = {'_docker_host_daemon_current': current, 'docker_logging_default': DEFAULT}
    out = Templar(loader=DataLoader(), variables=variables).template(trust_as_template(merge))
    return out if isinstance(out, dict) else json.loads(out)


def test_daemon_json_from_nothing():
    assert _merge(None) == {'log-driver': 'local', 'log-opts': {'max-size': '20m', 'max-file': '5'}}


def test_daemon_json_keeps_existing_keys():
    out = _merge({'live-restore': True, 'log-driver': 'json-file'})
    assert out['live-restore'] is True
    assert out['log-driver'] == 'local'
    assert out['log-opts'] == {'max-size': '20m', 'max-file': '5'}


def test_daemon_config_never_restarts_and_validates():
    for task in TASKS:
        assert 'notify' not in task, task.get('name')
        mod = next((k for k in task if k.startswith('ansible.builtin.')), '')
        assert mod not in ('ansible.builtin.systemd', 'ansible.builtin.service', 'ansible.builtin.systemd_service'), \
            task.get('name')
    write = next(t for t in TASKS if 'ansible.builtin.copy' in t)['ansible.builtin.copy']
    assert write['dest'] == '/etc/docker/daemon.json'
    assert write['validate'] == 'dockerd --validate --config-file %s'
    # nor does the task of the role that includes it
    main = yaml.safe_load((DOCKER_HOST / 'main.yaml').read_text())
    assert 'notify' not in next(t for t in main if t.get('ansible.builtin.include_tasks') == 'daemon_config.yaml')


def test_a_daemon_json_that_cannot_be_read_is_never_written_anew():
    """Only a missing file counts as empty; every other read error must fail, or its other settings are lost."""
    read = next(t for t in TASKS if 'ansible.builtin.slurp' in t)
    assert read['when'] == '_docker_host_daemon_file.stat.exists'
    assert not {'failed_when', 'ignore_errors'} & set(read)


def _walk(tasks):
    for t in tasks:
        yield t
        for key in ('block', 'rescue', 'always'):
            yield from _walk(t.get(key, []))


def test_deploy_skips_daemon_config_on_dry_runs():
    play = yaml.safe_load((ROOT / 'deploy_stacks.yaml').read_text())[0]
    tasks = list(_walk(play.get('pre_tasks', []) + play.get('tasks', [])))
    inc = next(t for t in tasks if t.get('ansible.builtin.include_role', {}).get('tasks_from') == 'daemon_config')
    assert inc['when'] == 'not (_deploy_stage_only | bool)'
    assert 'ansible_check_mode or' in play['vars']['_deploy_stage_only']
