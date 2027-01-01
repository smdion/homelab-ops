"""filter_plugins/ansible_warnings.py: classify the warnings of recent Semaphore runs (maintain_ansible CHECK 1).

New logic (the old check matched [DEPRECATION WARNING] only). The rows are shaped like the CHECK 1 query result:
{template_name, task_id, line}, with the raw output line, ANSI colour codes included.
"""

import ansible_warnings as aw
import yaml
from conftest import ROOT, render

ANSI = '\x1b[1;35m'
RESET = '\x1b[0m'
MARIADB = ('MariaDB has been detected: its support will be dropped in 6.0.0. For MariaDB automation, please use the '
           'ansible.mariadb collection instead.')


def row(template, task, text, tag='WARNING', ok=None):
    """ok: the template's latest successful task (None = the run that printed the warning is still its latest)."""
    return {'template_name': template, 'task_id': task, 'latest_ok_id': ok or task, 'line': '%s[%s]: %s%s' % (ANSI, tag, text, RESET)}


def config():
    """The real settings from group_vars/all/42_semaphore.yaml."""
    cfg = yaml.safe_load((ROOT / 'group_vars' / 'all' / '42_semaphore.yaml').read_text())
    return (cfg['ansible_health_warning_future_patterns'], cfg['ansible_health_warning_benign'],
            cfg['ansible_health_warning_notes'], cfg['ansible_health_warning_unfixable'])


def report(rows):
    return aw.ansible_warnings_report(rows, *config())


def test_line_strips_ansi_and_keeps_only_warnings():
    assert aw.ansible_warning_line(ANSI + '[WARNING]: something odd' + RESET) == ('WARNING', 'something odd')
    assert aw.ansible_warning_line('[DEPRECATION WARNING]: x is deprecated.') == ('DEPRECATION WARNING',
                                                                                 'x is deprecated.')
    # A debug print that quotes a warning is not one: the tag must start the line.
    assert aw.ansible_warning_line('ok: [localhost] => {"msg": "[WARNING]: quoted"}') is None
    assert aw.ansible_warning_line('TASK [Query warnings] ****') is None
    assert aw.ansible_warning_line(None) is None


def test_host_and_address_placeholders_merge_one_warning():
    rows = [row('A', 1, 'Platform linux on host core.example is using the discovered Python at /usr/bin/python3'),
            row('A', 2, 'Platform linux on host apps.example is using the discovered Python at /usr/bin/python3'),
            row('B', 3, 'cannot reach 10.1.2.3 now')]
    r = report(rows)
    texts = [e['text'] for e in r['other']]
    assert 'Platform linux on host <host> is using the discovered Python at /usr/bin/python3' in texts
    assert 'cannot reach <ip> now' in texts
    assert len(r['other']) == 2


def test_mariadb_notice_is_actionable_with_its_note_and_templates():
    rows = [row('Maintain — Health [Check]', 10, MARIADB), row('Maintain — Health [Check]', 11, MARIADB),
            row('Backup — Docker Stacks [Combined]', 12, MARIADB), row('Backup — Docker Stacks [Combined]', 12, MARIADB)]
    r = report(rows)
    assert r['other'] == [] and r['benign'] == []
    (entry,) = r['actionable']
    assert entry['text'] == MARIADB
    assert 'ansible.mysql' in entry['note'] and 'ansible.mariadb' in entry['note']
    # Runs are distinct tasks: the duplicate line of task 12 counts once.
    assert entry['runs'] == 3
    assert entry['templates'] == [{'name': 'Maintain — Health [Check]', 'runs': 2},
                                  {'name': 'Backup — Docker Stacks [Combined]', 'runs': 1}]


def test_every_deprecation_warning_is_actionable():
    r = report([row('A', 1, 'The foo option is weird.', tag='DEPRECATION WARNING')])
    assert [e['text'] for e in r['actionable']] == ['The foo option is weird.']


def test_future_breakage_wording_is_actionable():
    for text in ('Module x will be removed in a future release', 'Feature y is no longer supported on z',
                 'Option q was removed in 3.0', 'Python 3.8 is end-of-life for this collection'):
        assert [e['text'] for e in report([row('A', 1, text)])['actionable']] == [text], text


def test_known_benign_live_warnings_are_listed_with_reason_not_counted():
    rows = [row('Manage — Vault', 1, 'Found variable using reserved name: action'),
            row('Build — Ubuntu [VM]', 2, 'Could not match supplied host pattern, ignoring: build_target'),
            row('Build — Ubuntu [iVentoy]', 3,
                'Module remote_tmp /root/.ansible/tmp did not exist and was created with a mode of 0700, this may '
                'cause issues when running as another user.'),
            row('Maintain — Servers [Cleanup]', 4,
                "Skipped '/tmp/backup' path due to this access issue: '/tmp/backup' is not a directory"),
            row('Deploy — App [Config]', 5,
                'failed to look up user with uid 911. Create user up to this point in real play'),
            row('Build — Ubuntu [VM]', 2,
                "Skipped '/home/amp/.ampdata/instances' path due to this access issue: '/home/amp/.ampdata/instances' is not "
                "a directory")]
    r = report(rows)
    assert r['actionable'] == [] and r['other'] == []
    assert len(r['benign']) == 6
    assert all(e['reason'] for e in r['benign'])


def test_benign_patterns_stay_narrow():
    """Another reserved name, or another empty group, is still a warning to review."""
    rows = [row('X', 1, 'Found variable using reserved name: environment'),
            row('X', 1, 'Could not match supplied host pattern, ignoring: apps'),
            row('X', 1, "Skipped '/backup' path due to this access issue: '/backup' is not a directory")]
    r = report(rows)
    assert len(r['other']) == 3 and r['benign'] == []


def test_live_other_warnings_need_review():
    rows = [row('Backup — Docker Stacks [Combined]', 1,
                'Docker compose: unknown None: The "EMAIL" variable is not set. Defaulting to a blank string.'),
            row('Apply — Role [All]', 2, 'Encountered 1 template error.')]   # a skipped loop's name: benign
    r = report(rows)
    assert len(r['other']) == 1 and len(r['benign']) == 1 and r['actionable'] == []


def test_upstream_unfixable_is_separate_even_though_deprecation():
    text = "Importing 'to_native' from 'ansible.module_utils._text' is deprecated."
    r = report([row('A', 1, text, tag='DEPRECATION WARNING')])
    assert r['actionable'] == []
    assert [e['text'] for e in r['unfixable']] == [text]


def test_open_until_most_of_its_templates_ran_clean():
    def bucket(*rows):
        return [b for b, entries in report(rows).items() if entries]

    # Its one template ran again without it: fixed. Still the latest run, or no successful run since: open.
    assert bucket(row('A', 1, 'odd', ok=2)) == ['fixed']
    assert bucket(row('A', 1, 'odd')) == ['other']
    assert bucket({**row('A', 5, 'odd'), 'latest_ok_id': None}) == ['other']
    # A shared cause: B and C ran clean after the last appearance, D has not run for months.
    shared = [row('A', 9, MARIADB, ok=20), row('B', 8, MARIADB, ok=21), row('C', 3, MARIADB, ok=22), row('D', 2, MARIADB)]
    assert bucket(*shared) == ['fixed']
    # One clean run among several proves nothing, and half is not most.
    assert bucket(row('A', 9, MARIADB, ok=20), row('D', 2, MARIADB)) == ['actionable']
    # Printed once more, after the others ran clean: open again.
    assert bucket(*shared, row('D', 30, MARIADB)) == ['actionable']


def test_lines_render_note_and_template_list():
    entries = [{'text': 'T', 'note': 'N', 'reason': '', 'runs': 9,
                'templates': [{'name': 'A', 'runs': 5}, {'name': 'B', 'runs': 2}, {'name': 'C', 'runs': 1},
                              {'name': 'D', 'runs': 1}]}]
    assert aw.ansible_warnings_lines(entries) == '• T — N\n  A ×5, B ×2, C, +1 more'
    assert aw.ansible_warnings_lines([]) == ''
    long = [{'text': 'x' * 300, 'templates': []}]
    assert aw.ansible_warnings_lines(long, max_text=10) == '• ' + 'x' * 9 + '…'


def test_call_site_renders_in_ansible():
    """The expressions maintain_ansible.yaml uses, through Ansible's templar."""
    future, benign, notes, unfixable = config()
    got = render("{{ rows | ansible_warnings_report(f, b, n, u) }}",
                 {'rows': [row('A', 1, MARIADB), row('B', 2, 'odd thing')],
                  'f': future, 'b': benign, 'n': notes, 'u': unfixable})
    assert [e['text'] for e in got['actionable']] == [MARIADB]
    assert [e['text'] for e in got['other']] == ['odd thing']
    text = render("{{ r.actionable | ansible_warnings_lines }}", {'r': got})
    assert text.startswith('• MariaDB has been detected')


def test_playbook_uses_the_filters():
    text = (ROOT / 'tasks/ansible/ansible_warnings.yaml').read_text()
    assert 'ansible_warnings_report(ansible_health_warning_future_patterns' in text
    query = text.split('SELECT pt.name AS template_name')[1].split('register: _warn_raw')[0]
    # No positional_args, so a % is a plain % (doubled it would match nothing); no time limit
    assert "LIKE '%[WARNING]%'" in query and '%%' not in query and 'positional_args' not in query
    assert 'AS latest_ok_id' in query and 'INTERVAL' not in query
