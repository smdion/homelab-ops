"""What an alert says about the run itself: which step failed and why, and what changed.

tasks/common/notify.yaml passes every embed through alert_run_fields with the record that callback_plugins/change_log.py
keeps (what happened on the host since its last alert). So a playbook that only knows "it failed" still sends the step and
the error, and no alert has to say "check the logs".

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ fields | alert_run_fields(record, status, text, show_changes) }}
  record        {"changes": [...], "failures": [{"task", "reason"}, ...]} of the host, or {} without the callback
  status        discord_status: failures are shown for failed and partial
  text          the rest of the alert: an error that is already in there is not repeated, only its step is named
  show_changes  also list the steps that changed something (or say that nothing had to change)

What exactly changed, for the alerts that know more than the step names:
    {{ entries | alert_lines }}                  one bullet per entry, cut to what a Discord field holds
    {{ apt_result.stdout | apt_upgraded }}       ["curl 8.5.0-2 → 8.5.0-3", "linux-image-6.8.0-90 new", ...]
    {{ update_results | update_lines }}          ["swag: 3.1.0 → 3.2.0", ...] of the containers or plugins that were updated
    {{ update_results | held_lines(3) }}        ["swag: 3.2.0 waits, 3.1.0 stays: it is less than 3 days old", ...]
    {{ compose_actions | container_changes(restarted) }}   ["swag replaced", "redis started", ...]
    {{ deploy_report | stack_deploy_lines }}     one line per stack: its container changes, then the stacks without any
"""

import re

FAILURES_MAX = 6
VALUE_MAX = 1000


def _plain(name):
    """A task name without the role in front ("base : Write the SSH hardening")."""
    return re.sub(r'^\S+ : ', '', str(name)).strip()


def _squash(text):
    return re.sub(r'\s+', ' ', str(text))


def _lines(entries):
    """One bullet per entry, as many as fit; the rest is counted."""
    out = []
    for i, entry in enumerate(entries):
        line = '• ' + entry
        if len('\n'.join(out + [line])) > VALUE_MAX - 20:
            return '\n'.join(out + ['… +%d more' % (len(entries) - i)])
        out.append(line)
    return '\n'.join(out)


def alert_run_fields(fields, record=None, status='', text='', show_changes=False):
    fields = list(fields or [])
    record = record or {}
    known = _squash(text) + ' ' + ' '.join(_squash(f.get('value', '')) for f in fields if isinstance(f, dict))
    failures = record.get('failures') or []
    if status in ('failed', 'partial') and failures:
        shown = []
        for f in failures[-FAILURES_MAX:]:          # the last ones: what ended the run
            step, reason = _plain(f.get('task', '')), _squash(f.get('reason', ''))
            shown.append('**%s**' % step + ('' if reason[:60] in known else ': ' + reason))
        if len(failures) > FAILURES_MAX:
            shown.insert(0, '%d earlier failure(s), see the task log' % (len(failures) - FAILURES_MAX))
        fields.append({'name': '🛑 What failed', 'value': _lines(shown) if len(shown) > 1 else shown[0],
                       'inline': False})
    if show_changes:
        changes = [_plain(c) for c in record.get('changes') or []]
        done = 'What changed' if status not in ('failed', 'partial') else 'Changed before it stopped'
        fields.append({'name': '%s (%d)' % (done, len(changes)) if changes else done,
                       'value': _lines(changes) if changes else 'Nothing, everything was already as defined'
                       if status not in ('failed', 'partial') else 'Nothing', 'inline': False})
    return fields


def apt_upgraded(stdout):
    """The packages an apt run unpacked, with their old and new version (from the output of the apt module)."""
    out = []
    for name, new, old in re.findall(r'^Unpacking (\S+) \(([^)]+)\)(?: over \(([^)]+)\))? \.\.\.', str(stdout or ''), re.M):
        out.append('%s %s → %s' % (name.split(':')[0], old, new) if old else '%s %s (new)' % (name.split(':')[0], new))
    return list(dict.fromkeys(out))     # one line for a package installed for two architectures


def update_lines(results):
    """What an update changed, per container (old_tag, tag) or plugin (old_version, new_version)."""
    out = []
    for r in results or []:
        if not r.get('updated'):
            continue
        new = r.get('new_version') or r.get('tag') or 'unknown version'
        old = r.get('old_version') or r.get('old_tag') or ''
        # A moving tag ("latest", "16") keeps its name: then only the build is new.
        out.append('%s: %s → %s' % (r['name'], old, new) if old and old != new else '%s: new build of %s' % (r['name'], new))
    return out


def held_lines(results, days):
    """The new images an update did not install (files/docker/update_common.sh), and why."""
    out = []
    for r in results or []:
        if not r.get('held'):
            continue
        reason = r.get('hold_reason') or ''
        old, new = r.get('tag') or 'unknown version', r.get('held_tag') or ''
        what = '%s waits, %s stays' % (new, old) if new and new != old else 'a new build of %s waits' % old
        why = 'it is less than %s days old' % days if reason.startswith('too_new') else 'nobody says how old it is'
        out.append('%s: %s: %s' % (r['name'], what, why)
                   + ('. Its tag could not be put back: the next deploy or restart installs it' if reason.endswith('_retag_failed')
                      else ''))
    return out


# What docker compose did to a container, strongest first: a replaced one is also started.
_CONTAINER_WORDS = [('recreat', 'replaced'), ('creat', 'created'), ('remov', 'removed'), ('restart', 'restarted'),
                    ('start', 'started')]


def container_changes(actions, restarted=None):
    """The containers a deploy touched. actions: the result of community.docker.docker_compose_v2; restarted: names."""
    rank = {}
    found = [(a.get('id', '?'), str(a.get('status', '')).lower()) for a in actions or [] if a.get('what') == 'container']
    for name, status in found + [(n, 'restart') for n in restarted or []]:
        for i, (start, _word) in enumerate(_CONTAINER_WORDS):
            if status.startswith(start):
                rank[name] = min(i, rank.get(name, i))
                break
    return ['%s %s' % (name, _CONTAINER_WORDS[i][1]) for name, i in rank.items()]


def stack_deploy_lines(report):
    """report: [{"stack", "changes": [...]}, ...] (roles/docker_stacks, docker_stacks_deploy_report)."""
    report = report or []
    out = ['%s: %s' % (r['stack'], ', '.join(r['changes'])) for r in report if r['changes']]
    same = [r['stack'] for r in report if not r['changes']]
    return out + (['no container changed: ' + ', '.join(same)] if same else [])


class FilterModule(object):
    def filters(self):
        return {
            'alert_run_fields': alert_run_fields,
            'alert_lines': _lines,
            'apt_upgraded': apt_upgraded,
            'update_lines': update_lines,
            'held_lines': held_lines,
            'container_changes': container_changes,
            'stack_deploy_lines': stack_deploy_lines,
        }
