"""web_outage: did a lookup on an outside service fail because that service is down?

    rescue:
      - set_fact:
          maintenance_failed: "{{ maintenance_failed or not (ansible_failed_result | web_outage) }}"

True only when every failed request of an ansible.builtin.uri task (single or loop) got no answer (-1), a rate limit
(429) or a server error (5xx). Anything else (a 404, a changed reply that no longer parses, a task that is not a web
request) is a fault on our side and must keep failing the job.
"""


def web_outage(result):
    result = result or {}
    failed = [r for r in result.get('results') or [result] if r.get('failed')]
    return bool(failed) and all(_down(r) for r in failed)


def _down(result):
    status = result.get('status')
    return isinstance(status, int) and (status in (-1, 429) or status >= 500)


class FilterModule(object):
    def filters(self):
        return {'web_outage': web_outage}
