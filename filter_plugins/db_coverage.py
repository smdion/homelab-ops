"""Database backup coverage (maintain_health CHECK 41, plan O11): every live MariaDB / PostgreSQL database on a Docker
host must be in the db_names of a backup config in combined_db_configs (group_vars/all/45_docker.yaml), which
backup_hosts.yaml with_databases dumps. db_names come from app_definitions (each app's db_config + db_names).

tasks/health/41_db_backup_coverage.yaml lists the running containers, works out the database servers with
db_coverage_servers, lists each configured server's databases, and records db_coverage_row. Unit-tested in
tests/filter_plugins/test_db_coverage.py.

Usage (Ansible):
    {{ docker_ps_lines | db_coverage_servers(configs, config_names, inventory_hostname, engine_images) }}
    {{ servers | db_coverage_row(live_databases, exclude) }}
"""

import fnmatch
import re

# Databases a server always has: never app data, never backed up per database.
SYSTEM_DATABASES = {
    'postgres': {'postgres', 'template0', 'template1'},
    'mariadb': {'information_schema', 'mysql', 'performance_schema', 'sys'},
}
# Temporary copies verify_backups.yaml restores into and drops again (tasks/db/db_restore.yaml _db_target_name). One
# left behind by a failed verify is a copy of a covered database, not an unprotected one.
TEMP_DATABASE_PATTERNS = ('_restore_test_*',)

# Image name (last path component, without registry, tag or digest) -> engine, matched whole (so postgres-exporter or
# mysqld-exporter are not servers); health_db_engine_images (group_vars/all/40_health.yaml) passes these.
DEFAULT_ENGINE_IMAGES = {
    'postgres': r'postgres|postgis|pgvecto-rs|timescaledb(-ha)?',
    'mariadb': r'mariadb|mysql|percona(-server)?',
}


def _short(host):
    return str(host or '').split('.')[0]


def _image_engine(image, engine_images):
    name = str(image or '').split('@')[0].rsplit('/', 1)[-1].split(':')[0].lower()
    for engine, pattern in sorted((engine_images or DEFAULT_ENGINE_IMAGES).items()):
        if re.fullmatch(pattern, name):
            return engine
    return None


def _config_engine(cfg):
    if str(cfg.get('is_postgres', False)).lower() in ('true', '1', 'yes'):
        return 'postgres'
    if str(cfg.get('is_mariadb', False)).lower() in ('true', '1', 'yes'):
        return 'mariadb'
    return None


def db_coverage_servers(ps_lines, configs, config_names, hostname, engine_images=None):
    """The database servers on this host, one dict per container, sorted by container:
        container, engine, running (bool), config (the combined_db_configs name, or None), user, db_names.

    ps_lines: `docker ps --format '{{.Names}}\\t{{.Image}}'` lines (running containers). configs: the loaded config
    files (in config_names order). A running container whose image is a database engine is a server; so is a
    configured container (its db_host is this host), running or not. No secrets are copied into the result."""
    running = {}
    for line in ps_lines or []:
        name, _, image = str(line).partition('\t')
        if name.strip():
            running[name.strip()] = image.strip()
    servers = {}
    for name, image in running.items():
        engine = _image_engine(image, engine_images)
        if engine:
            servers[name] = {'container': name, 'engine': engine, 'running': True, 'config': None, 'user': None,
                             'db_names': []}
    for cfg_name, cfg in zip(config_names or [], configs or []):
        if _short(cfg.get('db_host')) != _short(hostname):
            continue
        name = str(cfg.get('db_container_name', ''))
        entry = servers.setdefault(name, {'container': name, 'running': name in running, 'config': None,
                                          'db_names': []})
        entry.update({'engine': _config_engine(cfg) or entry.get('engine'), 'config': cfg_name,
                      'user': cfg.get('db_username'),
                      'db_names': sorted(set(entry['db_names']) | set(cfg.get('db_names') or []))})
    return [servers[k] for k in sorted(servers)]


def _excluded(container, database, exclude):
    key = '%s/%s' % (container, database) if database is not None else container
    return any(fnmatch.fnmatchcase(key, pat) for pat in exclude or [])


def db_coverage_row(servers, live, exclude=None):
    """The db_backup_coverage row for host_health_issues.

    servers: db_coverage_servers. live: {container: [database, ...]}, the databases each configured, running server
    lists. exclude: fnmatch patterns, "container/database" (one database) or "container" (a whole server).

    warning, one item per finding (detail joined with '; '):
        "<container>: <database> (no backup)"   a live database no config lists
        "<container>: no backup config"         a running database container that is in no combined_db_configs file
    ok: the detail lists what is covered, per server, so a run shows every database it checked."""
    findings, covered, checked = [], [], 0
    for srv in servers or []:
        name = srv['container']
        if _excluded(name, None, exclude):
            continue
        if srv.get('config') is None:
            if srv.get('running'):
                findings.append('%s: no backup config' % name)
            continue
        if not srv.get('running'):
            continue   # a configured server that is down: docker_health and the failed backup report it
        system = SYSTEM_DATABASES.get(srv.get('engine'), set())
        dbs = sorted({str(d).strip() for d in (live or {}).get(name) or [] if str(d).strip()})
        dbs = [d for d in dbs if d not in system
               and not any(fnmatch.fnmatchcase(d, p) for p in TEMP_DATABASE_PATTERNS)
               and not _excluded(name, d, exclude)]
        checked += len(dbs)
        listed = set(srv.get('db_names') or [])
        missing = [d for d in dbs if d not in listed]
        findings += ['%s: %s (no backup)' % (name, d) for d in missing]
        ok = [d for d in dbs if d in listed]
        if ok:
            covered.append('%s (%d): %s' % (name, len(ok), ', '.join(ok)))
    if findings:
        missing_dbs = sum(1 for f in findings if f.endswith(' (no backup)'))
        unconfigured = len(findings) - missing_dbs
        parts = []
        if missing_dbs:
            parts.append('%d of %d database(s) without a backup' % (missing_dbs, checked))
        if unconfigured:
            parts.append('%d database server(s) without a backup config' % unconfigured)
        return {'check_name': 'db_backup_coverage', 'status': 'warning', 'value': ', '.join(parts),
                'detail': '; '.join(findings)}
    if not checked:
        return {'check_name': 'db_backup_coverage', 'status': 'ok', 'value': 'no databases to check', 'detail': ''}
    return {'check_name': 'db_backup_coverage', 'status': 'ok',
            'value': 'all %d database(s) covered' % checked, 'detail': '; '.join(covered)}


class FilterModule(object):
    def filters(self):
        return {
            'db_coverage_servers': db_coverage_servers,
            'db_coverage_row': db_coverage_row,
        }
