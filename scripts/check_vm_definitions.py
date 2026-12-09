#!/usr/bin/env python3
"""Fail if vars/definitions/vm_definitions.yaml breaks the VM identity rules. Static: needs no vault.

Checks (homelab-docs infrastructure/vmid-scheme.md):
  * unique VMID, vm_name, MAC and IP across definitions (values that are Jinja templates, e.g. vault IPs, are skipped)
  * IP scheme: on the production LAN (no vm_vlan_tag) a literal IP's last octet is the VMID hundreds digit then
    its ones digit (400 -> .40, 402 -> .42, 902 -> .92)
  * MAC scheme: 02:00:00:00:XX:YY encodes the VMID, in either of the two encodings in use:
      decimal  XX = VMID hundreds, YY = VMID mod 100   (200 -> 02:00, 700 -> 07:00, 403 -> 04:03)
      hex      XXYY = the VMID as 4 hex digits         (900 -> 03:84, 902 -> 03:86)
    MAC_EXCEPTIONS lists the VMs that keep another MAC, each with its reason
  * inventory: each entry has exactly one of inventory_groups (non-empty list) or unmanaged (non-empty reason),
    the static half of maintain_health CHECK 36 (tasks/monitoring/inventory_coverage.yaml checks the live inventory)
  * Beszel: every `beszel: { agent: none }` in vm_definitions and host_definitions carries a non-empty reason
  * a definition is not both `parked: true` and in inventory group on_demand (left alone vs started for updates)
  * backup: every VM (and every LXC guest in host_definitions) states its backup decision, like beszel:
    { pbs: pool } | { pbs: { schedule, storage } } | { none: "<reason>" }; a Sentinel guest cannot use `pool`

Usage: python3 scripts/check_vm_definitions.py     (exit 1 with a list when something is wrong)
"""
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VM_FILE = os.path.join(ROOT, "vars/definitions/vm_definitions.yaml")
HOST_FILE = os.path.join(ROOT, "vars/definitions/host_definitions.yaml")

MAC_EXCEPTIONS = {
    "core": "pre-re-scheme MAC kept: UniFi records are keyed by it (vmid-scheme.md, exception)",
    "apps": "pre-re-scheme MAC kept: UniFi records are keyed by it (vmid-scheme.md, exception)",
    "dev": "pre-re-scheme MAC kept: UniFi records are keyed by it (vmid-scheme.md, exception)",
    "freshjams": "hand-built VM with a Proxmox-generated MAC (unmanaged)",
}
MAC_RE = re.compile(r"^02:00:00:00:([0-9a-f]{2}):([0-9a-f]{2})$")


class _Loader(yaml.SafeLoader):
    pass


_Loader.add_constructor("!vault", lambda loader, node: "<vault>")


def _load(path, key):
    with open(path) as f:
        data = yaml.load(f, Loader=_Loader) or {}
    return data.get(key) or {}


def _literal(value):
    """The value as a string, or None when it is missing or a Jinja template."""
    if value is None:
        return None
    s = str(value).strip()
    return None if not s or "{{" in s or "{%" in s else s


def _mac_ok(vmid, mac):
    m = MAC_RE.match(mac.lower())
    if not m:
        return False
    xx, yy = m.groups()
    decimal = xx == f"{vmid // 100:02d}" and yy == f"{vmid % 100:02d}"
    hexed = (xx + yy) == f"{vmid:04x}"
    return decimal or hexed


def _backup_problems(label, d):
    """A guest must state its backup: {pbs: pool} | {pbs: {schedule, storage}} | {none: "<reason>"}."""
    b = d.get("backup")
    if not isinstance(b, dict) or len(b) != 1 or not ({"pbs", "none"} & set(b)):
        return [f"{label}: needs a backup decision: backup: {{ pbs: pool }}, {{ pbs: {{ schedule, storage }} }} "
                f"or {{ none: <reason> }}"]
    if "none" in b:
        return [] if str(b["none"] or "").strip() else [f"{label}: backup none needs a reason"]
    pbs = b["pbs"]
    if pbs == "pool":
        lxc = d.get("lxc") if isinstance(d.get("lxc"), dict) else {}
        node = str(d.get("pve_target_node") or lxc.get("node") or "")
        if node == "sentinel":
            return [f"{label}: backup pbs: pool, but Sentinel is standalone (no cluster pool jobs): use a node job or none"]
        return []
    if isinstance(pbs, dict) and pbs.get("schedule") and pbs.get("storage"):
        return []
    return [f"{label}: backup pbs must be `pool` or {{ schedule, storage }}"]


def main():
    vms = _load(VM_FILE, "vm_definitions")
    hosts = _load(HOST_FILE, "host_definitions")
    problems = []
    seen = {"VMID": {}, "vm_name": {}, "MAC": {}, "IP": {}}

    def unique(kind, value, name):
        if value is None:
            return
        other = seen[kind].setdefault(value, name)
        if other != name:
            problems.append(f"{name}: {kind} {value} is also used by {other}")

    for name, d in vms.items():
        if not isinstance(d, dict):
            continue
        vmid_s = _literal(d.get("vm_id"))
        vmid = int(vmid_s) if vmid_s and vmid_s.isdigit() else None
        mac = _literal(d.get("vm_mac"))
        ip = _literal(d.get("vm_ip"))
        unique("VMID", vmid, name)
        unique("vm_name", _literal(d.get("vm_name")), name)
        unique("MAC", mac.lower() if mac else None, name)
        unique("IP", ip, name)

        # IP scheme (production LAN, literal IPs only)
        if vmid is not None and ip and "vm_vlan_tag" not in d and vmid < 1000:
            want = (vmid // 100) * 10 + vmid % 10
            if ip.rsplit(".", 1)[-1] != str(want):
                problems.append(f"{name}: IP {ip} does not follow the VMID scheme (VMID {vmid} -> .{want})")

        # MAC scheme
        if vmid is not None and mac and name not in MAC_EXCEPTIONS and not _mac_ok(vmid, mac):
            h = f"{vmid:04x}"
            problems.append(
                f"{name}: MAC {mac} does not encode VMID {vmid} (decimal "
                f"02:00:00:00:{vmid // 100:02d}:{vmid % 100:02d} or hex 02:00:00:00:{h[:2]}:{h[2:]})"
            )

        # Inventory declaration
        groups = d.get("inventory_groups")
        unmanaged = d.get("unmanaged")
        if "vm_id" in d:
            if groups is not None and unmanaged is not None:
                problems.append(f"{name}: has both inventory_groups and unmanaged (pick one)")
            elif groups is None and unmanaged is None:
                problems.append(f"{name}: needs inventory_groups: [...] or unmanaged: <reason>")
            elif groups is not None and (not isinstance(groups, list) or not groups):
                problems.append(f"{name}: inventory_groups must be a non-empty list")
            elif unmanaged is not None and not str(unmanaged).strip():
                problems.append(f"{name}: unmanaged needs a reason")

        # Backup decision (every VM)
        if "vm_id" in d:
            problems.extend(_backup_problems(f"vm_definitions.{name}", d))

    # Beszel: agent none needs a reason. Parked and on_demand exclude each other (on_demand = started for its updates,
    # parked = left alone; tasks/pve/parked_hosts.yaml).
    for src, defs in (("vm_definitions", vms), ("host_definitions", hosts)):
        for name, d in defs.items():
            b = d.get("beszel") if isinstance(d, dict) else None
            if isinstance(b, dict) and b.get("agent") == "none" and not str(b.get("reason") or "").strip():
                problems.append(f"{src}.{name}: beszel agent none needs a reason (beszel: {{ agent: none, reason: ... }})")
            if isinstance(d, dict) and d.get("parked") is True and "on_demand" in (d.get("inventory_groups") or []):
                problems.append(f"{src}.{name}: both parked and on_demand (pick one)")

    # Backup decision for LXC guests too (host_definitions entries with an lxc: block)
    for name, d in hosts.items():
        if isinstance(d, dict) and isinstance(d.get("lxc"), dict):
            problems.extend(_backup_problems(f"host_definitions.{name}", d))

    if problems:
        print("vm_definitions problems:")
        for p in problems:
            print(f"  {p}")
        return 1
    print(f"ok: {sum(1 for d in vms.values() if isinstance(d, dict))} VM definition(s): "
          f"unique VMID/name/MAC/IP, IP + MAC scheme, inventory declared, beszel none reasons, backup decisions")
    return 0


if __name__ == "__main__":
    sys.exit(main())
