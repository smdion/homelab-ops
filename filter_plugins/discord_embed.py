"""Discord embed size limits, applied centrally by tasks/common/notify.yaml before every webhook post.

Discord answers 400 to the whole post (the alert is lost) when an embed breaks any of its limits (Discord developer
docs, Message resource, "Embed Limits"):
  title 256, description 4096, field name 256, field value 1024, footer text 2048, author name 256,
  at most 25 fields, an empty (or blank) field name or value, and 6000 characters over all of those together.
A long finding list (one host name per line) is exactly the alert that crossed 1024, so this filter clamps
instead of letting the post fail:
  - text over a limit is cut at a line boundary when it has lines, else mid-text, and ends in "… +N more"
    (N lines, or N chars);
  - an empty field name or value becomes "—";
  - fields past 25 are dropped and the last kept slot says how many ("…" / "+N more fields");
  - while the embed total is over 6000 the last caller field is dropped (counted in that same marker); if
    that is not enough the description is cut.
And two things for the reader: a field value that is a long one-line list becomes one bullet per part (as_lines), and
titles and field names are capitalized the same way in every alert (alert_title, alert_headings).
Lengths are counted in UTF-16 code units (what a JavaScript client counts), which is never less than the
number of characters, so the result is within the limits whichever way Discord counts.

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ embed | discord_embed_limits(extra_fields) }}
  extra_fields are appended after the caller's fields and always kept (notify.yaml's "Task log" link).
"""

import re

TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_NAME_MAX = 256
FIELD_VALUE_MAX = 1024
FOOTER_MAX = 2048
AUTHOR_MAX = 256
FIELDS_MAX = 25
TOTAL_MAX = 6000
EMPTY = '—'
WALL_MIN = 150   # a one-line list longer than this is a wall of text in Discord


def _ulen(text):
    """Length in UTF-16 code units."""
    return len(text.encode('utf-16-le')) // 2


def _cut(text, units):
    """The longest prefix of text that is at most `units` UTF-16 code units."""
    text = text[:units]
    while _ulen(text) > units:
        text = text[:-1]
    return text


def clip(text, limit):
    """text (any value; None = '') as a string of at most `limit` UTF-16 code units, marking what was cut."""
    text = '' if text is None else str(text)
    if _ulen(text) <= limit:
        return text
    lines = text.split('\n')
    if len(lines) > 1:
        for keep in range(len(lines) - 1, 0, -1):
            candidate = '\n'.join(lines[:keep]) + '\n… +%d more' % (len(lines) - keep)
            if _ulen(candidate) <= limit:
                return candidate
    # One line (or even the first line alone is too long): cut inside the text.
    # Size the suffix for the largest possible count, so the real (smaller or equal) count always fits.
    kept = _cut(text, max(limit - _ulen('… +%d more chars' % len(text)), 0))
    return _cut(kept + '… +%d more chars' % (len(text) - len(kept)), limit)


def _non_empty(text, limit):
    text = clip(text, limit)
    return text if text.strip() else EMPTY


def as_lines(text):
    """A long one-line list ("a; b; c" or "a | b | c", three parts or more) with one bullet per part.

    A text with line breaks was laid out by its caller and stays as it is, and so does anything short. A separator
    inside brackets does not split.
    """
    if not isinstance(text, str) or '\n' in text or len(text) <= WALL_MIN:
        return text
    for sep in (r'\s\|\s', r';\s'):
        parts = [p.strip() for p in re.split(sep + r'(?![^(\[]*[)\]])', text) if p.strip()]
        if len(parts) >= 3:
            return '\n'.join('• ' + p for p in parts)
    return text


def _field(field):
    field = dict(field) if isinstance(field, dict) else {'value': field}
    out = {'name': _non_empty(field.get('name'), FIELD_NAME_MAX),
           'value': _non_empty(as_lines(field.get('value')), FIELD_VALUE_MAX)}
    if 'inline' in field:
        out['inline'] = bool(field['inline'])
    return out


def _marker(dropped):
    return {'name': '…', 'value': '+%d more field%s not shown' % (dropped, '' if dropped == 1 else 's'),
            'inline': False}


def embed_total(embed):
    """The characters Discord counts toward the 6000 total of one embed."""
    total = _ulen(str(embed.get('title') or '')) + _ulen(str(embed.get('description') or ''))
    total += _ulen(str((embed.get('footer') or {}).get('text') or ''))
    total += _ulen(str((embed.get('author') or {}).get('name') or ''))
    for f in embed.get('fields') or []:
        total += _ulen(str(f.get('name') or '')) + _ulen(str(f.get('value') or ''))
    return total


def discord_embed_limits(embed, extra_fields=None):
    """A copy of `embed` (one Discord embed dict) clamped to Discord's limits; extra_fields are appended last
    and never dropped."""
    out = dict(embed)
    if 'title' in out and out['title'] is not None:
        out['title'] = clip(out['title'], TITLE_MAX)
    if 'description' in out and out['description'] is not None:
        out['description'] = clip(out['description'], DESCRIPTION_MAX)
    if isinstance(out.get('author'), dict) and 'name' in out['author']:
        out['author'] = dict(out['author'], name=_non_empty(out['author']['name'], AUTHOR_MAX))
    if isinstance(out.get('footer'), dict) and 'text' in out['footer']:
        out['footer'] = dict(out['footer'], text=_non_empty(out['footer']['text'], FOOTER_MAX))

    fields = [_field(f) for f in (out.get('fields') or [])]
    extra = [_field(f) for f in (extra_fields or [])][:FIELDS_MAX]
    room = FIELDS_MAX - len(extra)
    dropped = 0
    if len(fields) > room:
        keep = max(room - 1, 0)
        dropped = len(fields) - keep
        fields = fields[:keep]

    def assemble():
        return fields + ([_marker(dropped)] if dropped and room > 0 else []) + extra

    out['fields'] = assemble()
    while embed_total(out) > TOTAL_MAX and fields:
        fields.pop()
        dropped += 1
        out['fields'] = assemble()
    over = embed_total(out) - TOTAL_MAX
    if over > 0 and out.get('description'):
        out['description'] = clip(out['description'], max(_ulen(out['description']) - over, 1))
        over = embed_total(out) - TOTAL_MAX
    if over > 0 and isinstance(out.get('footer'), dict) and out['footer'].get('text'):
        out['footer'] = dict(out['footer'], text=_non_empty(
            out['footer']['text'], max(_ulen(out['footer']['text']) - over, 1)))
    return out


# Names that are not written with just a capital in front. Hosts are spelled as in Guacamole (hosts.yaml).
_SPELLING = {n.lower(): n for n in (
    'AMP', 'ansible-core', 'B2', 'BGW-Syslog', 'DB', 'DR', 'FreshJams', 'HomeOne', 'iVentoy', 'LXC', 'MariaDB', 'NAS', 'NPM',
    'PBS', 'PDM', 'PiKVM', 'PVE', 'SSH', 'SWAG', 'UniFi', 'unRAID', 'VM', 'VPS')}
_SMALL_WORDS = {'a', 'an', 'and', 'at', 'by', 'for', 'from', 'in', 'of', 'on', 'or', 'the', 'to', 'vs', 'with'}


def _capital(word):
    if word.lower() in _SPELLING:
        return _SPELLING[word.lower()]
    return word if word != word.lower() else word[:1].upper() + word[1:]


def alert_title(text):
    """The title of an alert with a capital on every word: "core Host Setup" -> "Core Host Setup", "amp" -> "AMP"."""
    words = str(text).split(' ')
    return ' '.join(w if i and w in _SMALL_WORDS else _capital(w) for i, w in enumerate(words))


def alert_headings(fields):
    """The fields with a capital on the first word of each name, after its emoji: "✅ zipline" -> "✅ Zipline"."""
    out = []
    for field in fields:
        words = str(field.get('name') or '').split(' ')
        first = next((i for i, w in enumerate(words) if w[:1].isalpha()), None)
        if first is not None:
            words[first] = _capital(words[first])
        out.append(dict(field, name=' '.join(words)))
    return out


class FilterModule(object):
    def filters(self):
        return {
            'alert_title': alert_title,
            'alert_headings': alert_headings,
            'discord_embed_limits': discord_embed_limits,
        }
