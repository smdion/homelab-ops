#!/usr/bin/env python3
"""Detect host-port conflicts across stacks assigned to the same VM role.

Builds a role -> stacks -> containers -> ports mapping from the definitions, then reports any host-port collisions within a role.

Containers with Docker Compose profiles are tracked separately — two containers
with non-overlapping profiles never conflict even if they bind the same host port.

Usage:
  python3 scripts/validate_port_conflicts.py                  # human-readable table
  python3 scripts/validate_port_conflicts.py --format json    # JSON output
  python3 scripts/validate_port_conflicts.py --format quiet   # exit code only

Exit codes:
  0 — no conflicts
  1 — conflicts found
  2 — load/parse error
"""

import argparse
import json
import sys
from pathlib import Path

import yaml

# The compose port parser lives in filter_plugins/service_catalog.py (pure Python, no Ansible imports).
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "filter_plugins"))
import definitions  # noqa: E402
from service_catalog import split_port_mapping  # noqa: E402


# ---------------------------------------------------------------------------
# Port parsing
# ---------------------------------------------------------------------------

def _parse_host_port(mapping: str) -> tuple[str, str] | None:
    """Parse a compose port mapping and return (host_port, protocol).

    Accepted formats (split by service_catalog.split_port_mapping, the one parser
    for this format, remediation #26):
      "host:container"          -> (host, "tcp")
      "host:container/udp"      -> (host, "udp")
      "ip:host:container[/p]"   -> (host, p): the bind address is not the port

    Returns None if the mapping contains a Jinja expression, publishes
    no fixed host port (a bare container port, or "ip::container"), or is
    otherwise unparseable.
    """
    if "{{" in str(mapping):
        return None
    host_port, _container, protocol = split_port_mapping(mapping)
    if not host_port:
        return None
    return (host_port, protocol)


# ---------------------------------------------------------------------------
# Role -> stack -> container collection
# ---------------------------------------------------------------------------

def _build_role_stacks(vm_defs: dict, host_defs: dict) -> dict[str, list[str]]:
    """Derive stack_roles: role name -> ordered stack list."""
    roles = {}
    for name, spec in {**vm_defs, **host_defs}.items():
        stacks = spec.get("stacks")
        if stacks:
            roles[name] = list(stacks)
    return roles


def _collect_port_bindings(container_defs: dict) -> dict[str, list[dict]]:
    """Build stack -> list of {container, host_port, protocol, profiles}.

    Only containers with compose.ports are included.
    """
    stack_ports: dict[str, list[dict]] = {}
    for cname, cspec in container_defs.items():
        stack = cspec.get("stack")
        compose = cspec.get("compose")
        if not stack or not compose:
            continue

        ports = compose.get("ports", [])
        profiles = compose.get("profiles", [])
        network_mode = compose.get("network_mode", "")

        # Containers with network_mode: "service:X" share the network
        # namespace of another container — their ports are actually bound
        # on the parent's network.  We still track them because the host
        # port is consumed on the same host, but we note the parent so
        # the conflict message is clear.
        for port_str in ports:
            parsed = _parse_host_port(port_str)
            if parsed is None:
                continue
            host_port, proto = parsed
            stack_ports.setdefault(stack, []).append({
                "container": cname,
                "host_port": host_port,
                "protocol": proto,
                "profiles": list(profiles),
                "network_mode": network_mode,
            })

    return stack_ports


# ---------------------------------------------------------------------------
# Conflict detection
# ---------------------------------------------------------------------------

def _is_active(profiles: list[str], active_profiles: list[str] | None) -> bool:
    """Return True if a binding's profiles are active for a given role.

    - No profiles ([]) means the service always runs -> always active.
    - active_profiles is None when the stack has no role_profiles entry for
      this role — conservatively assume active (preserves prior behaviour).
    - Otherwise the binding is active only if it shares a profile with the
      role's active set.
    """
    if not profiles:
        return True
    if active_profiles is None:
        return True
    return bool(set(profiles) & set(active_profiles))


def detect_conflicts(
    container_defs: dict,
    vm_defs: dict,
    host_defs: dict,
    stack_defs: dict | None = None,
) -> list[dict]:
    """Return a list of conflict records.

    Each record: {
        "role": str,
        "host_port": str,
        "protocol": str,
        "containers": [{"name": str, "stack": str, "profiles": list}, ...]
    }
    """
    stack_defs = stack_defs or {}
    role_stacks = _build_role_stacks(vm_defs, host_defs)
    stack_ports = _collect_port_bindings(container_defs)

    conflicts = []
    for role, stacks in sorted(role_stacks.items()):
        # Collect all port bindings for this role, dropping bindings whose
        # profile isn't active for this role (per stack_definitions.role_profiles)
        # Key: (host_port, protocol) -> list of binding dicts
        port_map: dict[tuple[str, str], list[dict]] = {}
        for stack in stacks:
            active_profiles = stack_defs.get(stack, {}).get("role_profiles", {}).get(role)
            for binding in stack_ports.get(stack, []):
                if not _is_active(binding["profiles"], active_profiles):
                    continue
                key = (binding["host_port"], binding["protocol"])
                entry = {
                    "name": binding["container"],
                    "stack": stack,
                    "profiles": binding["profiles"],
                }
                port_map.setdefault(key, []).append(entry)

        # Any port with 2+ bindings that are simultaneously active is a conflict.
        for (host_port, proto), bindings in sorted(port_map.items()):
            if len(bindings) < 2:
                continue

            conflicts.append({
                "role": role,
                "host_port": host_port,
                "protocol": proto,
                "containers": bindings,
            })

    return conflicts


# ---------------------------------------------------------------------------
# Output formatting
# ---------------------------------------------------------------------------

def _format_table(conflicts: list[dict]) -> str:
    """Human-readable conflict report."""
    if not conflicts:
        return "No port conflicts detected."

    lines = []
    lines.append(f"CONFLICTS FOUND: {len(conflicts)}")
    lines.append("")
    for c in conflicts:
        port_label = f"{c['host_port']}/{c['protocol']}"
        lines.append(f"  Role: {c['role']}  Port: {port_label}")
        for ct in c["containers"]:
            prof = f"  profiles={ct['profiles']}" if ct["profiles"] else ""
            lines.append(f"    - {ct['name']} (stack: {ct['stack']}{prof})")
        lines.append("")
    return "\n".join(lines)


def _format_json(conflicts: list[dict]) -> str:
    return json.dumps(conflicts, indent=2)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Detect host-port conflicts across stacks on the same VM role."
    )
    parser.add_argument(
        "--format", choices=["table", "json", "quiet"], default="table",
        help="Output format (default: table)",
    )
    parser.add_argument(
        "--root", type=Path, default=definitions.ROOT,
        help="The repo whose definitions are read (default: this one)",
    )
    args = parser.parse_args()

    try:
        defs = definitions.load(args.root)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"ERROR: Failed to load definitions: {exc}", file=sys.stderr)
        return 2

    conflicts = detect_conflicts(defs["container_definitions"], defs["vm_definitions"], defs["host_definitions"],
                                 defs["stack_definitions"])

    if args.format == "table":
        print(_format_table(conflicts))
    elif args.format == "json":
        print(_format_json(conflicts))
    # quiet: no output

    return 1 if conflicts else 0


if __name__ == "__main__":
    sys.exit(main())
