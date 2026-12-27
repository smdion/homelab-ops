#!/usr/bin/env python3
"""No template inside a quoted string of another template: {{ '{{ dir }}/' + name }}.

ansible-core 2.19+ does not template the inner one again, so it stays literal text and nothing fails: the path
'{{ stacks_base_path }}/infra' did not exist and was skipped, which left the compose dir out of every stack backup
until 2026-12-27, and a verify status that was the literal string made empty archives pass. Join with ~ instead:
{{ dir ~ '/' ~ name }}.

Escapes for programs with their own braces are fine: {{ '{{' }}, {% raw %}, and the ones in LITERAL.

Usage: python3 scripts/check_nested_templates.py     (exit 1 with file:line of each)
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = re.compile(r"\{%-?\s*raw\s*-?%\}.*?\{%-?\s*endraw\s*-?%\}", re.S)
# One template, its quoted strings taken whole so that braces inside a string do not end it
TEMPLATE = re.compile(r"""\{\{(?:'[^']*'|"[^"]*"|(?!\}\}).)*?\}\}|\{%(?:'[^']*'|"[^"]*"|(?!%\}).)*?%\}""", re.S)
STRING = re.compile(r"""'[^']*'|"[^"]*\"""")
INNER = re.compile(r"\{\{-?\s*[A-Za-z_(\[].*?\}\}", re.S)
LITERAL = {"{{guestname}}"}       # Proxmox backup notes: filled in by vzdump


def nested(text):
    """[(line number, the inner template)] of one file."""
    text = RAW.sub(lambda m: "\n" * m.group(0).count("\n"), text)
    text = "\n".join("" if line.lstrip().startswith("#") else line for line in text.split("\n"))
    out = []
    for template in TEMPLATE.finditer(text):
        body_start = template.start() + 2
        for string in STRING.finditer(text, body_start, template.end() - 2):
            for inner in INNER.finditer(string.group(0)):
                if inner.group(0) not in LITERAL:
                    out.append((text.count("\n", 0, string.start() + inner.start()) + 1, inner.group(0)))
    return out


def main():
    files = subprocess.run(["git", "ls-files", "*.yaml", "*.yml", "*.j2"], cwd=ROOT, capture_output=True, text=True,
                           check=True).stdout.split()
    problems = ["%s:%d: %s inside a quoted string stays literal text; join with ~" % (rel, line, inner)
                for rel in files if (ROOT / rel).is_file() for line, inner in nested((ROOT / rel).read_text())]
    print("\n".join(problems) if problems else "nested templates: none in %d files" % len(files))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
