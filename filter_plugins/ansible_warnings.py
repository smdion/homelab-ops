"""Ansible warning filters: classify the [WARNING] / [DEPRECATION WARNING] lines of recent Semaphore runs.

Used by maintain_ansible.yaml CHECK 1 (Maintain — Ansible [Health]). Its query returns one row per (template, task,
output line) whose output contains a warning tag; these filters strip the ANSI colour codes, keep the lines that ARE
a warning (the tag starts the line, so a debug print that merely quotes one is ignored), group them by text and
classify each group:

  unfixable   matches ansible_health_warning_unfixable: upstream, nothing to do here (listed, not counted)
  benign      matches ansible_health_warning_benign: known and harmless, each with its reason (listed, not counted)
  actionable  any [DEPRECATION WARNING], or a [WARNING] whose wording announces future breakage
              (ansible_health_warning_future_patterns, e.g. "support will be dropped"): counted, drives the status
  other       every remaining [WARNING]: counted, listed for review

Collections often announce breakage with a plain [WARNING] (ansible.mysql: "MariaDB has been detected: its support
will be dropped in 6.0.0"), which a match on [DEPRECATION WARNING] alone never saw.
Unit-tested in tests/filter_plugins/test_ansible_warnings.py.

Usage (Ansible):
    {{ rows | ansible_warnings_report(future_patterns, benign, notes, unfixable) }}
    {{ report.actionable | ansible_warnings_lines }}
"""

import re
from collections.abc import Mapping

_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]')
_TAG_RE = re.compile(r'^\[(DEPRECATION WARNING|WARNING)\]:\s*(.*\S)\s*$')
_IPV4_RE = re.compile(r'\b\d{1,3}(?:\.\d{1,3}){3}\b')
_ON_HOST_RE = re.compile(r'\bon host \S+')


def ansible_warning_line(line):
    """(kind, text) for an output line that is a warning, else None. kind is 'WARNING' or 'DEPRECATION WARNING'.

    Host names and addresses are replaced by placeholders, so one warning raised on many hosts is one entry.
    """
    clean = _ANSI_RE.sub('', str(line or '')).strip()
    m = _TAG_RE.match(clean)
    if not m:
        return None
    text = _ON_HOST_RE.sub('on host <host>', m.group(2))
    return m.group(1), _IPV4_RE.sub('<ip>', text)


def _first(entries, text, key):
    """The first entry (a mapping with 'pattern' and key) whose pattern matches text, case-insensitive."""
    for entry in entries or []:
        if isinstance(entry, Mapping) and re.search(str(entry.get('pattern', '')), text, re.IGNORECASE):
            return str(entry.get(key, ''))
    return None


def ansible_warnings_report(rows, future_patterns=None, benign=None, notes=None, unfixable=None):
    """Group and classify the warning rows.

    rows:             [{template_name, task_id, line}] (the CHECK 1 query; output lines that are not a warning are
                      skipped)
    future_patterns:  regexes; a [WARNING] matching one announces future breakage (actionable)
    benign:           [{pattern, reason}] known harmless warnings
    notes:            [{pattern, note}] context shown next to a matching warning (e.g. what protects us today)
    unfixable:        regexes for upstream warnings nothing here can fix

    Returns {actionable, other, benign, unfixable}: lists of {kind, text, note, reason, runs, templates}, where
    templates is [{name, runs}] (runs = distinct tasks that printed it), most runs first.
    """
    groups = {}
    for row in rows or []:
        if not isinstance(row, Mapping):
            continue
        parsed = ansible_warning_line(row.get('line'))
        if parsed is None:
            continue
        kind, text = parsed
        group = groups.setdefault(text, {'kind': kind, 'text': text, 'tasks': {}})
        if kind == 'DEPRECATION WARNING':
            group['kind'] = kind
        group['tasks'].setdefault(str(row.get('template_name', '?')), set()).add(row.get('task_id'))

    report = {'actionable': [], 'other': [], 'benign': [], 'unfixable': []}
    for text, group in groups.items():
        templates = sorted(({'name': name, 'runs': len(tasks)} for name, tasks in group['tasks'].items()),
                           key=lambda t: (-t['runs'], t['name']))
        entry = {
            'kind': group['kind'],
            'text': text,
            'note': _first(notes, text, 'note') or '',
            'reason': '',
            'runs': sum(t['runs'] for t in templates),
            'templates': templates,
        }
        reason = _first(benign, text, 'reason')
        if any(re.search(str(p), text, re.IGNORECASE) for p in unfixable or []):
            bucket = 'unfixable'
        elif reason is not None:
            entry['reason'] = reason
            bucket = 'benign'
        elif group['kind'] == 'DEPRECATION WARNING' or any(
                re.search(str(p), text, re.IGNORECASE) for p in future_patterns or []):
            bucket = 'actionable'
        else:
            bucket = 'other'
        report[bucket].append(entry)
    for bucket in report.values():
        bucket.sort(key=lambda e: (-e['runs'], e['text']))
    return report


def ansible_warnings_lines(entries, max_templates=3, max_text=220):
    """Discord field text: one bullet per warning, its note or reason, and where it appears.

    "• <text> — <note>\n  <Template> ×<runs>, <Template>, +<n> more"
    """
    lines = []
    for entry in entries or []:
        text = str(entry.get('text', ''))
        if len(text) > max_text:
            text = text[:max_text - 1] + '…'
        extra = entry.get('note') or entry.get('reason') or ''
        lines.append('• ' + text + (' — ' + extra if extra else ''))
        templates = entry.get('templates') or []
        where = ', '.join(t['name'] + (' ×%d' % t['runs'] if t['runs'] > 1 else '')
                          for t in templates[:max_templates])
        if len(templates) > max_templates:
            where += ', +%d more' % (len(templates) - max_templates)
        if where:
            lines.append('  ' + where)
    return '\n'.join(lines)


class FilterModule:
    """Ansible warning classification for maintain_ansible CHECK 1."""

    def filters(self):
        return {
            'ansible_warning_line': ansible_warning_line,
            'ansible_warnings_report': ansible_warnings_report,
            'ansible_warnings_lines': ansible_warnings_lines,
        }
