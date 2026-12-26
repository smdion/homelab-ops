"""PBS definitions: vars/definitions/pbs_definitions.yaml against the live PBS (plan Phase 3 PR 17, owner decision D7).

Reconciled by maintain_pve.yaml Play 7 (tasks/pve/pbs_definitions.yaml) over `proxmox-backup-manager ... list
--output-format json` on the PBS host. Unit-tested in tests/filter_plugins/test_pbs_definitions.py.

Applied (with pbs_apply): prune / verify / sync jobs (create missing, update different, --delete keys set live but not
defined) and the datastore's gc-schedule and comment. Report only: a missing datastore or a different path, jobs
present live but not defined (never deleted), access (users, tokens, ACL lines). notification-mode is not compared
here: Play 5 owns it.

Usage (Ansible):
    {{ pbs_definitions | pbs_definitions_plan(live) }}
      live = {datastore, prune-job, verify-job, sync-job, users, tokens, acl}: each a list (or JSON text)
    -> {in_sync, findings, report_only, actions: [{label, argv}]}
"""

import json
from collections.abc import Mapping

CLI = 'proxmox-backup-manager'
JOB_KINDS = (('prune_jobs', 'prune-job', 'prune job'), ('verify_jobs', 'verify-job', 'verify job'),
             ('sync_jobs', 'sync-job', 'sync job'))
# Keys the list output carries that are not configuration.
JOB_IGNORED = {'id', 'digest', 'next-run', 'last-run-upid', 'last-run-state', 'last-run-endtime'}
DATASTORE_APPLIED = ('gc-schedule', 'comment')


def _data(value):
    if isinstance(value, str):
        value = value.strip()
        return json.loads(value) if value else []
    return value if value is not None else []


def _norm(value):
    """Compare booleans and numbers the way the CLI prints and takes them."""
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if value is None:
        return ''
    if isinstance(value, str) and value.lower() in ('true', 'false'):
        return value.lower()
    return str(value)


def _unset(value):
    """An empty string (comment, ns) is the same as not set."""
    return value is None or _norm(value) == ''


def _flags(params):
    args = []
    for key, value in params.items():
        args += ['--%s' % key, _norm(value)]
    return args


def _job_diff(want, have):
    """(changed: {key: wanted}, delete: [key]) between a defined job and the live one."""
    changed = {k: v for k, v in want.items() if _norm(v) != _norm(have.get(k))}
    delete = sorted(k for k, v in have.items()
                    if k not in want and k not in JOB_IGNORED and not _unset(v))
    return changed, delete


def pbs_definitions_plan(desired, live):
    desired = desired if isinstance(desired, Mapping) else {}
    live = {k: _data(v) for k, v in (live or {}).items()}
    findings, report_only, actions = [], [], []

    # Datastores
    stores = {d.get('name'): d for d in live.get('datastore', []) if isinstance(d, Mapping)}
    for name, want in (desired.get('datastores') or {}).items():
        have = stores.get(name)
        if have is None:
            msg = 'datastore %s: missing on PBS (never created by Ansible)' % name
            findings.append(msg)
            report_only.append(msg)
            continue
        if 'path' in want and _norm(want['path']) != _norm(have.get('path')):
            msg = 'datastore %s path: %s (want %s; never moved by Ansible)' % (name, have.get('path'), want['path'])
            findings.append(msg)
            report_only.append(msg)
        update, delete = {}, []
        for key in DATASTORE_APPLIED:
            if key not in want:
                continue
            if _unset(want[key]):
                if not _unset(have.get(key)):
                    delete.append(key)
            elif _norm(want[key]) != _norm(have.get(key)):
                update[key] = want[key]
        for key, value in update.items():
            findings.append('datastore %s %s: %s (want %s)' % (name, key, have.get(key, 'unset'), value))
        for key in delete:
            findings.append('datastore %s %s: %s (want unset)' % (name, key, have.get(key)))
        if update or delete:
            argv = [CLI, 'datastore', 'update', name] + _flags(update)
            for key in delete:
                argv += ['--delete', key]
            actions.append({'label': 'datastore %s' % name, 'argv': argv})
    for name in sorted(set(stores) - set(desired.get('datastores') or {})):
        msg = 'datastore %s: on PBS but not in pbs_definitions' % name
        findings.append(msg)
        report_only.append(msg)

    # Jobs
    for def_key, kind, label in JOB_KINDS:
        have_jobs = {j.get('id'): j for j in live.get(kind, []) if isinstance(j, Mapping)}
        want_jobs = desired.get(def_key) or {}
        for job_id, want in want_jobs.items():
            want = dict(want or {})
            have = have_jobs.get(job_id)
            if have is None:
                findings.append('%s %s: missing' % (label, job_id))
                actions.append({'label': '%s %s (create)' % (label, job_id),
                                'argv': [CLI, kind, 'create', job_id] + _flags(want)})
                continue
            changed, delete = _job_diff(want, have)
            for key, value in changed.items():
                findings.append('%s %s %s: %s (want %s)' % (label, job_id, key, have.get(key, 'unset'), value))
            for key in delete:
                findings.append('%s %s %s: %s (not in pbs_definitions; an apply removes it)'
                                % (label, job_id, key, have.get(key)))
            if changed or delete:
                argv = [CLI, kind, 'update', job_id] + _flags(changed)
                for key in delete:
                    argv += ['--delete', key]
                actions.append({'label': '%s %s (update)' % (label, job_id), 'argv': argv})
        for job_id in sorted(set(have_jobs) - set(want_jobs)):
            msg = '%s %s: on PBS but not in pbs_definitions (never deleted by Ansible)' % (label, job_id)
            findings.append(msg)
            report_only.append(msg)

    # Access, by name only
    access = desired.get('access') or {}
    if access:
        def names(items, key):
            return {i.get(key) for i in items if isinstance(i, Mapping) and i.get(key)}

        for what, items, key in (('user', live.get('users', []), 'userid'),
                                 ('token', live.get('tokens', []), 'tokenid')):
            want = set((access.get(what + 's') or {}).keys())
            have = names(items, key)
            for n in sorted(have - want):
                report_only.append('access %s %s: on PBS but not in pbs_definitions' % (what, n))
            for n in sorted(want - have):
                report_only.append('access %s %s: missing on PBS' % (what, n))

        def acl_key(a):
            return (str(a.get('path')), str(a.get('ugid')), str(a.get('roleid')), _norm(a.get('propagate', True)))

        want_acl = {acl_key(a) for a in access.get('acl') or [] if isinstance(a, Mapping)}
        have_acl = {acl_key(a) for a in live.get('acl', []) if isinstance(a, Mapping)}
        for a in sorted(have_acl - want_acl):
            report_only.append('access acl %s %s %s (propagate %s): on PBS but not in pbs_definitions' % a)
        for a in sorted(want_acl - have_acl):
            report_only.append('access acl %s %s %s (propagate %s): missing on PBS' % a)
        findings += [f for f in report_only if f.startswith('access ')]

    return {'in_sync': not findings, 'findings': findings, 'report_only': report_only, 'actions': actions}


class FilterModule:
    def filters(self):
        return {'pbs_definitions_plan': pbs_definitions_plan}
