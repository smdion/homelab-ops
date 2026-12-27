"""filter_plugins/web_outage.py: an outage elsewhere is not a failure here, every other error is."""

import pytest
from web_outage import web_outage


def reply(status, failed=True):
    return {'failed': failed, 'status': status, 'url': 'https://example.com/'}


@pytest.mark.parametrize('status', [-1, 429, 500, 503])
def test_service_down(status):
    assert web_outage(reply(status))


@pytest.mark.parametrize('result', [
    reply(404), reply(401), reply(200),
    {'failed': True, 'msg': 'the reply no longer parses'},       # set_fact after a good request
    {'failed': True, 'rc': 1}, {}, None,
])
def test_our_own_fault(result):
    assert not web_outage(result)


def test_loop_counts_only_the_failed_items():
    assert web_outage({'failed': True, 'results': [reply(200, failed=False), reply(503)]})
    assert not web_outage({'failed': True, 'results': [reply(503), reply(404)]})
