#!/usr/bin/env python3
"""Show what the playbooks get from vars/definitions/hosts.yaml and vars/definitions/stacks/ (filter_plugins/definitions.py).

    python3 scripts/show_definitions.py                                the names
    python3 scripts/show_definitions.py vm_definitions                 one of them
    python3 scripts/show_definitions.py container_definitions mealie   one entry of it

Nothing is written: an edit of a source file counts by itself. Jinja stays as it is, so no secret is shown.
"""
import argparse
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'filter_plugins'))
import definitions  # noqa: E402


class _Dumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True

    def increase_indent(self, flow=False, indentless=False):
        return super().increase_indent(flow, False)


_Dumper.add_representer(str, lambda dumper, text: dumper.represent_scalar(
    'tag:yaml.org,2002:str', text, style='|' if '\n' in text else None))


def text(data):
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, default_flow_style=False, allow_unicode=True, width=4096)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('name', nargs='?', choices=definitions.NAMES)
    ap.add_argument('entry', nargs='?')
    args = ap.parse_args(argv)
    if not args.name:
        print('\n'.join(definitions.NAMES))
        return 0
    value = definitions.load()[args.name]
    if args.entry:
        if not isinstance(value, dict) or args.entry not in value:
            print('%s has no entry %s' % (args.name, args.entry), file=sys.stderr)
            return 1
        value = {args.entry: value[args.entry]}
    print(text({args.name: value}), end='')
    return 0


if __name__ == '__main__':
    sys.exit(main())
