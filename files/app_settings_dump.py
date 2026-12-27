#!/usr/bin/env python3
"""Print an app's settings from its own files as JSON: {section: value}. Read-only; `yaml` needs PyYAML on the host.

Usage (as root on the app's host): app_settings_dump.py '{"sources": [...], "sections": ["main", ...]}'

A source is {kind, path}:
  json      a settings file: its top-level keys are the sections
  yaml      a settings file: its top-level keys are the sections; single values at the top are together in "top"
  lines     {kind, path, section}: a file of "name value" lines (# is a comment) as one section; every value a string,
            or a list of them when the name is there more than once
  ini       a config.ini: its [sections], every value a string
  sqlite    a database: its tables, a list of rows, or the row itself when a table has one row without a name
  postgres  {kind, container, database, query}: a query in a container that returns one JSON object

Only the sections asked for are read. THE OUTPUT HOLDS THE APP'S SECRETS: run it with no_log
(tasks/monitoring/media_settings_check.yaml).
"""
import configparser
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path


def read_json(src, sections):
    return json.loads(Path(src["path"]).read_text(encoding="utf-8"))


def read_yaml(src, sections):
    import yaml  # here, so the hosts without PyYAML can still use the other kinds

    data = yaml.safe_load(Path(src["path"]).read_text(encoding="utf-8")) or {}
    out = {name: value for name, value in data.items() if isinstance(value, (dict, list))}
    out["top"] = {name: value for name, value in data.items() if name not in out}
    return out


def read_lines(src, sections):
    found = {}
    for line in Path(src["path"]).read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            name, _, value = line.strip().partition(" ")
            found.setdefault(name, []).append(value.strip())
    return {src["section"]: {name: values if len(values) > 1 else values[0] for name, values in found.items()}}


def read_ini(src, sections):
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    with open(src["path"], encoding="utf-8") as f:
        parser.read_file(f)
    return {name: dict(parser[name]) for name in parser.sections()}


def read_sqlite(src, sections):
    out = {}
    with closing(sqlite3.connect("file:%s?mode=ro" % src["path"], uri=True, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("select name from sqlite_master where type = 'table'")}
        for table in tables & set(sections):
            rows = [dict(row) for row in db.execute('select * from "%s"' % table)]
            named = any("name" in key for key in (rows[0] if rows else {}))
            out[table] = rows[0] if len(rows) == 1 and not named else rows
    return out


def read_postgres(src, sections):
    return json.loads(subprocess.run(
        ["docker", "exec", src["container"], "psql", "-U", "postgres", "-d", src["database"], "-At", "-c", src["query"]],
        check=True, capture_output=True, text=True, timeout=30).stdout)


READERS = {"json": read_json, "yaml": read_yaml, "lines": read_lines, "ini": read_ini, "sqlite": read_sqlite,
           "postgres": read_postgres}


def dump(request):
    out = {}
    for src in request["sources"]:
        found = READERS[src["kind"]](src, request["sections"])
        out.update({name: found[name] for name in request["sections"] if name in found})
    return out


if __name__ == "__main__":
    print(json.dumps(dump(json.loads(sys.argv[1])), default=str))
