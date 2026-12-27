"""scripts/check_nested_templates.py and scripts/check_backup_coverage.py: the two static guards added after the compose
dir turned out to be missing from every stack backup (2026-12-27)."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'scripts'))
import check_backup_coverage as cov  # noqa: E402
import check_nested_templates as nest  # noqa: E402

OP, CL = '{' + '{', '}' + '}'       # joined here so that this file holds no template


@pytest.mark.parametrize('text', [
    "p: >-\n  %s a\n  + ['%s base %s/' + stack] %s" % (OP, OP, CL, CL),
    'p: "%s x if \'%s y %s\' else z %s"' % (OP, OP, CL, CL),
    "p: \"{%%- set a = '%s b %s/c' -%%}\"" % (OP, CL),
])
def test_a_template_in_a_string_of_a_template_is_found(text):
    assert len(nest.nested(text)) == 1, nest.nested(text)


def test_the_line_is_reported():
    text = "a: 1\np: >-\n  %s a\n  + ['%s base %s/'] %s" % (OP, OP, CL, CL)
    assert nest.nested(text) == [(4, OP + ' base ' + CL)]


@pytest.mark.parametrize('text', [
    "p: \"%s base ~ '/' ~ stack %s\"" % (OP, CL),
    "p: \"%s base %s/%s stack %s\"" % (OP, CL, OP, CL),                                    # two templates side by side
    "c: docker version --format '%s '%s' %s.Server%s '%s' %s'" % (OP, OP, CL, OP, CL, CL),   # escaped braces
    "c: --notes \"%s '%sguestname%s' %s\"" % (OP, OP, CL, CL),                               # vzdump fills it in
    "c: \"{%% raw %%}%s index '%s x %s' %s{%% endraw %%}\"" % (OP, OP, CL, CL),
    "# p: %s ['%s base %s/'] %s" % (OP, OP, CL, CL),
])
def test_the_forms_that_work_pass(text):
    assert nest.nested(text) == []


def _c(stack, *volumes, paths=''):
    return {'stack': stack, 'compose': {'volumes': list(volumes), 'labels': {'homelab.backup.paths': paths}}}


def test_an_undeclared_data_folder_is_reported():
    found = cov.problems({'new': _c('apps', '${APPSDIR}/new/data:/data', '/etc/localtime:/etc/localtime:ro')}, {})
    assert len(found) == 1 and found[0].startswith('new: /opt/new/data is in no backup')
    assert len(cov.problems({'new': _c('apps', 'new_volume:/data')}, {})) == 1


def test_a_folder_declared_by_a_container_of_the_same_stack_counts():
    worker = _c('auth', '${APPSDIR}/a/data:/data')
    assert cov.problems({'a': _c('auth', paths='/opt/a'), 'worker': worker}, {}) == []
    assert cov.problems({'a': _c('other', paths='/opt/a'), 'worker': worker}, {}), 'another stack: another archive'
    assert cov.problems({'a': _c('auth', paths='/opt/a/da'), 'worker': worker}, {}), 'a path prefix is not a parent'


def test_an_exemption_must_still_be_needed():
    c = {'db': _c('databases', '${APPSDIR}/db:/config')}
    assert cov.problems(c, {('db', '/opt/db'): 'dumped'}) == []
    assert cov.problems(c, {('db', '/opt/db'): 'dumped', ('old', '/opt/old'): 'gone'}) == [
        'NOT_BACKED_UP: old /opt/old is not an uncovered mount any more, remove it']


def test_the_repo_passes():
    assert nest.main() == 0
    assert cov.main() == 0
