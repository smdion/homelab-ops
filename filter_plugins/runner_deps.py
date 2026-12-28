"""Runner dependency filters: compare what the Semaphore runner has installed with the repo pins.

The pins: galaxy-requirements.yaml (Galaxy collections) and requirements.txt (Python packages), both exact.
tasks/common/runner_dependencies_probe.yaml reads what is installed (ansible-galaxy collection list -p <shared path>
--format json; python -m pip list --format json) and builds the plan with runner_deps_plan;
tasks/common/runner_dependencies.yaml (Maintain — Ansible [Health]) installs what drifted; maintain_health CHECK 39
records runner_deps_health_row. Unit-tested in tests/filter_plugins/test_runner_deps.py.

Usage (Ansible):
    {{ galaxy_requirements | runner_deps_plan(requirements_text, galaxy_list, pip_list, collections_path) }}
    {{ _runner_deps | runner_deps_health_row }}
    {{ installed | version_lag(latest) }}          (Maintain — Ansible [Health], checks 2, 3 and 5)
"""

import json
import posixpath
import re
from collections.abc import Mapping

_PIN_RE = re.compile(r'^([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;#]+)')
_VERSION_RE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)')


def _norm(name):
    """PEP 503 name normalization: PyMySQL, pymysql and py_mysql are one package."""
    return re.sub(r'[-_.]+', '-', str(name)).lower()


def _data(value):
    """Accept parsed data or JSON text (a registered command stdout)."""
    if isinstance(value, str):
        value = value.strip()
        return json.loads(value) if value else None
    return value


def runner_collection_pins(galaxy_requirements):
    """{fqcn: version} from galaxy-requirements.yaml. A collection without an exact version maps to None."""
    out = {}
    for item in (galaxy_requirements or {}).get('collections') or []:
        if isinstance(item, Mapping):
            version = str(item.get('version', '')).strip()
            exact = bool(version) and not re.match(r'^[<>=!~*]', version) and ',' not in version
            out[str(item['name'])] = version if exact else None
        else:
            out[str(item)] = None
    return out


def runner_pip_pins(requirements_text):
    """{normalized name: (name as written, version)} from requirements.txt; a line without == maps to version None."""
    out = {}
    for raw in str(requirements_text or '').splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or line.startswith('-'):
            continue
        match = _PIN_RE.match(line)
        if match:
            out[_norm(match.group(1))] = (match.group(1), match.group(2))
        else:
            name = re.split(r'[\s<>=!~;\[]', line, maxsplit=1)[0]
            out[_norm(name)] = (name, None)
    return out


def runner_collections_installed(galaxy_list, collections_path):
    """{fqcn: version} installed under collections_path, from `ansible-galaxy collection list --format json`.

    That output is keyed by <path>/ansible_collections and also lists every other configured path (-p adds to them);
    only the shared path counts.
    """
    data = _data(galaxy_list) or {}
    root = posixpath.normpath(str(collections_path))
    wanted = {root, posixpath.join(root, 'ansible_collections')}   # ansible-galaxy prints normalized paths
    out = {}
    for path, collections in data.items():
        if posixpath.normpath(str(path)) in wanted:
            for fqcn, info in (collections or {}).items():
                out[fqcn] = str((info or {}).get('version', ''))
    return out


def runner_pip_installed(pip_list):
    """{normalized name: version} from `python -m pip list --format json`."""
    return {_norm(p['name']): str(p['version']) for p in (_data(pip_list) or []) if 'name' in p}


def runner_deps_plan(galaxy_requirements, requirements_text, galaxy_list, pip_list, collections_path):
    """What differs between the pins and the runner, one finding per collection or package.

    Findings read "<name>: <installed or missing>, pinned <version>" (pip packages end in " (pip)"); a pin that is
    not exact reads "<name>: not pinned exactly". collections_drift / pip_drift say which installer must run.
    """
    coll_pins = runner_collection_pins(galaxy_requirements)
    coll_inst = runner_collections_installed(galaxy_list, collections_path)
    pip_pins = runner_pip_pins(requirements_text)
    pip_inst = runner_pip_installed(pip_list)

    collections, pip, unpinned = [], [], []
    for fqcn, version in sorted(coll_pins.items()):
        if version is None:
            unpinned.append('%s: not pinned exactly' % fqcn)
        elif coll_inst.get(fqcn) != version:
            collections.append('%s: %s, pinned %s' % (fqcn, coll_inst.get(fqcn, 'missing'), version))
    for key, (name, version) in sorted(pip_pins.items()):
        if version is None:
            unpinned.append('%s (pip): not pinned exactly' % name)
        elif pip_inst.get(key) != version:
            pip.append('%s (pip): %s, pinned %s' % (name, pip_inst.get(key, 'missing'), version))
    return {
        'applicable': True,
        'collections': collections,
        'pip': pip,
        'unpinned': unpinned,
        'drift': collections + pip + unpinned,
        'collections_drift': bool(collections),
        'pip_drift': bool(pip),
        'pinned': {'collections': len(coll_pins), 'pip': len(pip_pins)},
    }


def runner_deps_health_row(plan):
    """The maintain_health CHECK 39 row: a check_warning naming each drift, ok when the runner matches the pins."""
    plan = plan or {}
    if not plan.get('applicable'):
        return {'check_name': 'runner_dependencies', 'status': 'ok', 'value': 'not on the Semaphore runner',
                'detail': ''}
    drift = list(plan.get('drift') or [])
    if drift:
        return {'check_name': 'runner_dependencies', 'status': 'check_warning',
                'value': '%d differ from the pins' % len(drift), 'detail': '; '.join(drift)[:500]}
    pinned = plan.get('pinned') or {}
    return {'check_name': 'runner_dependencies', 'status': 'ok',
            'value': '%d collections, %d packages as pinned' % (pinned.get('collections', 0), pinned.get('pip', 0)),
            'detail': ''}


def version_lag(current, latest):
    """How far a version is behind: 'red' = a newer major or minor release exists, 'yellow' = only a newer patch
    release, 'ok' = current (or ahead). Anything that is not x.y.z (with or without a leading v) is an error, so an
    unreadable version is never reported as current."""
    parts = []
    for version in (current, latest):
        match = _VERSION_RE.match(str(version))
        if not match:
            raise ValueError('not an x.y.z version: %r' % (version,))
        parts.append(tuple(int(p) for p in match.groups()))
    have, want = parts
    return 'red' if have[:2] < want[:2] else 'yellow' if have < want else 'ok'


class FilterModule(object):
    def filters(self):
        return {
            'version_lag': version_lag,
            'runner_deps_plan': runner_deps_plan,
            'runner_deps_health_row': runner_deps_health_row,
        }
