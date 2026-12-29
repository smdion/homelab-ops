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


class FilterModule(object):
    def filters(self):
        return {
            'alert_run_fields': alert_run_fields,
        }
