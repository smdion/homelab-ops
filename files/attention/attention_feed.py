#!/usr/bin/env python3
"""attention_feed — the Needs Attention feed (attention.json) for Homepage, regenerated every minute.

Runs in the attention-feed-writer container (homepage stack). Every INTERVAL seconds it reads the logging DB's v_attention
view and writes OUT atomically (temp file + os.replace); the attention-feed nginx container serves that directory, so
Homepage's counts tile (header) and Open Items list read http://attention-feed/attention.json.

Jobs clear their own items in the DB (tasks/common/clear_attention.yaml), so Grafana, which reads the view live, updates
at once; this keeps Homepage within a minute of it instead of up to 12 h (the health run's own write).

The JSON is EXACTLY what tasks/health/report_attention_feed.yaml builds (maintain_health Play 3 still writes it as a
twice-daily fallback): same SELECT and ORDER BY, same item fields, same to_nice_json layout. tests/unit/test_attention_feed.py
renders that task's Jinja on the same rows and compares, so change both together.

On a DB error the last good file is left untouched (logged to stderr): its `generated` time shows its age on Homepage,
and the container's healthcheck (file older than ~3 x INTERVAL) turns unhealthy.

Env: DB_HOST, DB_PORT (default 3306), DB_USER, DB_PASSWORD, DB_NAME, INTERVAL (default 60), OUT (default
/data/attention.json). Needs PyMySQL (the driver ansible.mariadb.mariadb_query uses for the health task), installed
hash-pinned at container start from files/attention/attention_feed.requirements.txt.
"""
import datetime
import json
import os
import sys
import tempfile
import time

INTERVAL = int(os.environ.get('INTERVAL', '60'))
OUT = os.environ.get('OUT', '/data/attention.json')

# Same SELECT and ORDER BY as tasks/health/report_attention_feed.yaml (the test compares them). No query args, so the
# driver does no %-substitution: single % in DATE_FORMAT.
QUERY = (
    "SELECT severity, source, hostname, host, item, title, value, detail, "
    "DATE_FORMAT(checked, '%Y-%m-%dT%H:%i:%sZ') AS checked "
    "FROM v_attention "
    "ORDER BY severity = 'critical' DESC, source, host, item"
)

INFO_LENGTH = 130   # Jinja truncate(130, true, '…') with its default leeway of 5
INFO_LEEWAY = 5
INFO_END = '…'


def truncate(s):
    """Jinja's truncate(INFO_LENGTH, killwords=true, end='…') with the default leeway."""
    if len(s) <= INFO_LENGTH + INFO_LEEWAY:
        return s
    return s[:INFO_LENGTH - len(INFO_END)] + INFO_END


def fetch_rows():
    """v_attention as a list of dicts (column -> value), like mariadb_query's query_result[0]."""
    import pymysql                           # imported here so the build/write logic is testable without the driver
    import pymysql.cursors
    con = pymysql.connect(host=os.environ['DB_HOST'], port=int(os.environ.get('DB_PORT') or 3306),
                          user=os.environ['DB_USER'], password=os.environ['DB_PASSWORD'],
                          database=os.environ['DB_NAME'], charset='utf8mb4', connect_timeout=10, read_timeout=30,
                          cursorclass=pymysql.cursors.DictCursor)
    try:
        with con.cursor() as cur:
            cur.execute(QUERY)
            return list(cur.fetchall())
    finally:
        con.close()


def build(rows, now=None):
    """The feed document, as report_attention_feed.yaml's "Build the feed" expression builds it."""
    now = now or datetime.datetime.now(datetime.timezone.utc)
    items = []
    for r in rows:
        item = dict(r)
        item['title'] = ('❌ ' if r.get('severity') == 'critical' else '⚠️ ') + str(r.get('title'))
        item['value'] = r.get('value') or ''
        item['info'] = truncate(str(r.get('detail') or r.get('value') or ''))
        items.append(item)
    if not items:
        items.append({'title': '✅ nothing needs attention', 'value': '', 'severity': 'ok'})
    return {'generated': now.strftime('%Y-%m-%dT%H:%M:%SZ'),
            'total': len(rows),
            'critical': sum(1 for r in rows if r.get('severity') == 'critical'),
            'warning': sum(1 for r in rows if r.get('severity') == 'warning'),
            'items': items}


def render(doc):
    """Ansible's to_nice_json (indent 4, sorted keys, ASCII escapes) plus the trailing newline the copy task adds."""
    return json.dumps(doc, indent=4, sort_keys=True, separators=(',', ': ')) + '\n'


def write(doc, out=None):
    """Replace ``out`` atomically: readers see the old file or the new one, never a partial write."""
    out = out or OUT
    fd, tmp = tempfile.mkstemp(prefix='.attention.', suffix='.tmp', dir=os.path.dirname(out) or '.')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(render(doc))
        os.chmod(tmp, 0o644)                 # nginx reads it (mkstemp creates 0600)
        os.replace(tmp, out)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def cycle(fetch=fetch_rows, out=None):
    """One refresh. True when written; on a DB error the previous file stays as it was."""
    try:
        rows = fetch()
    except Exception as e:                   # any driver/network/SQL error: keep the last good file
        print(f'attention_feed: DB error, keeping the last attention.json: {type(e).__name__}: {e}',
              file=sys.stderr, flush=True)
        return False
    write(build(rows), out)
    return True


def main():
    while True:
        try:
            cycle()
        except OSError as e:                 # the write failed (disk, permissions): try again next round
            print(f'attention_feed: write failed: {e}', file=sys.stderr, flush=True)
        time.sleep(INTERVAL)


if __name__ == '__main__':
    main()
