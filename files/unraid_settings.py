#!/usr/bin/env python3
"""unraid_settings: the named settings, notification agents, Scrutiny settings and User Scripts of this unRAID host.

Run on the host by tasks/monitoring/unraid_settings_check.yaml (ansible.builtin.script); compared on the controller by
filter_plugins/unraid_settings.py. Read only.

Input (argument 1, JSON): {"files": {"<path>": ["KEY" or "section.KEY", ...]}, "scrutiny": ["<metric>", ...]}
Only those keys are printed, because the same files hold passwords. A script's content is printed as a sha256.

Output (stdout JSON): {"files": {"<path>": {"KEY": "value" | null}}, "agents": [...], "scrutiny": {...},
  "user_scripts": {"<name>": {"frequency": "...", "cron": "..." | null, "sha256": "..."}}}
cron is what the plugin's cron file really runs for that script, not what its settings page remembers.
"""
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path

PLUGINS = Path("/boot/config/plugins")
SCRUTINY = "http://localhost:8089/api/settings"
CRON_LINE = re.compile(r"^(\S+ \S+ \S+ \S+ \S+) .*startCustom\.php (.+)/script(?: |$)")


def parse_cfg(text):
    """KEY="value" lines; keys below a [section] line become section.KEY."""
    out, section = {}, ""
    for line in text.splitlines():
        line = line.strip()
        header = re.match(r"^\[(.+)\]$", line)
        if header:
            section = header.group(1) + "."
        elif "=" in line and not line.startswith(("#", ";")):
            key, value = line.split("=", 1)
            out[section + key.strip()] = value.strip().strip('"')
    return out


def user_scripts(base):
    """The plugin's entries. An entry left in schedule.json after its script was deleted is not one."""
    schedule_file, cron_file = base / "schedule.json", base / "customSchedule.cron"
    schedule = json.loads(schedule_file.read_text()) if schedule_file.exists() else {}
    frequency = {Path(path).parent.name: entry.get("frequency") for path, entry in schedule.items()}
    cron = {}
    for line in cron_file.read_text().splitlines() if cron_file.exists() else []:
        match = CRON_LINE.match(line)
        if match:
            cron[Path(match.group(2)).name] = match.group(1)
    return {script.parent.name: {
        "frequency": frequency.get(script.parent.name) or "disabled",
        "cron": cron.get(script.parent.name),
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    } for script in sorted((base / "scripts").glob("*/script"))}


def main():
    want = json.loads(sys.argv[1])
    files = {}
    for path, keys in want["files"].items():
        live = parse_cfg(Path(path).read_text(errors="replace"))
        files[path] = {k: live.get(k) for k in keys}
    with urllib.request.urlopen(SCRUTINY, timeout=15) as response:
        metrics = json.load(response)["settings"]["metrics"]
    print(json.dumps({
        "files": files,
        "agents": sorted(p.name for p in (PLUGINS / "dynamix/notifications/agents").glob("*")),
        "scrutiny": {k: metrics.get(k) for k in want["scrutiny"]},
        "user_scripts": user_scripts(PLUGINS / "user.scripts"),
    }))
    return 0


if __name__ == "__main__":
    sys.exit(main())
