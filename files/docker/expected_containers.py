#!/usr/bin/env python3
# expected_containers — which containers that SHOULD be running on one Docker host are not. Pure logic, run on the
# controller by maintain_health CHECK 14 (which probes the host). A twice-daily audit, not live monitoring: live crash
# and out-of-memory alerts come from Dozzle (homelab-docs infrastructure/monitoring.md).
#
# Input (JSON on stdin):
#   {"ps": [{"Names": "...", "State": "running"|"exited"|...}, ...],      # docker ps -a --format '{{json .}}'
#    "restart": {"<container>": "always"|"unless-stopped"|"no"|...},      # restart policies
#    "stacks": {"<stack>": <docker compose config --format json> | null}, # compose hosts, per assigned stack
#    "declared": ["<container>", ...],                                    # unRAID host_definitions unraid_containers
#    "exclude": ["<container>", ...]}                                     # never reported
#
# What SHOULD run:
#   compose host  every service of every assigned stack whose restart policy is always / unless-stopped.
#                 `docker compose config` already drops services whose profile is not active on that host.
#   unRAID host   the declared containers, plus any existing container with restart always / unless-stopped.
# A problem is: missing (no such container), or present but not running (exited / created / restarting / paused / dead).
#
# Output (stdout JSON): {"expected": N, "problems": [{"container": "...", "problem": "missing"|"<state>"}, ...]}

import json
import sys

RESTARTING = ("always", "unless-stopped")


def expected_containers(host):
    """Names that should be running on one host (lower-cased name -> display name)."""
    want = {}
    for stack, cfg in (host.get("stacks") or {}).items():
        if not isinstance(cfg, dict):
            continue
        project = cfg.get("name") or stack
        for svc, spec in (cfg.get("services") or {}).items():
            if (spec.get("restart") or "no") not in RESTARTING:
                continue
            name = spec.get("container_name") or f"{project}-{svc}-1"
            want[name.lower()] = name
    for name in host.get("declared") or []:
        want[name.lower()] = name
    for name, policy in (host.get("restart") or {}).items():
        if policy in RESTARTING:
            want.setdefault(name.lower(), name)
    return want


def problems_for(host):
    """Sorted [{container, problem}] for one host, exclusions removed."""
    present = {}
    for c in host.get("ps") or []:
        for n in (c.get("Names") or "").split(","):
            if n:
                present[n.lower()] = (c.get("State") or "unknown").lower()
    exclude = {e.lower() for e in host.get("exclude") or []}
    out = []
    for low, name in sorted(expected_containers(host).items()):
        if low in exclude:
            continue
        st = present.get(low)
        if st is None:
            out.append({"container": name, "problem": "missing"})
        elif st != "running":
            out.append({"container": name, "problem": st})
    return out


def main():
    host = json.load(sys.stdin)
    print(json.dumps({"expected": len(expected_containers(host)), "problems": problems_for(host)}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
