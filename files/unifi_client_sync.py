#!/usr/bin/env python3
# unifi_client_sync — make the UniFi Network client records (fixed IP + local DNS record) of the IaC VMs match the
# definitions. Run on the controller by tasks/monitoring/unifi_client_sync.yaml. Design: homelab-docs runbooks/add-services.md.
#
# UniFi keys a client by MAC. For every VM with a static vm_mac + vm_ip, the record should carry:
#   name                      unifi.name, else "Inf-<Title-cased vm_name>" (the live convention: Inf-Amp, Inf-Core+VIP)
#   use_fixedip / fixed_ip    true / vm_ip
#   network_id                the network whose subnet contains vm_ip (rest/networkconf) — written on create, and on
#                             update only when the record has none while fixed IP is being switched on
#   local_dns_record_enabled  true
#   local_dns_record          the VM's FQDN (vm_hostname)
#
#   desired.json  [{"key", "mac", "ip", "name", "dns", "skip", "unmanaged"}, ...]
#                 skip = unifi.manage: false (SKIP); unmanaged = a host_definitions entry with no pinned MAC (UNMANAGED)
#
#   default    report only — prints CREATE / UPDATE / OK / CONFLICT / SKIP per VM, writes nothing
#   --apply    POST a new record (CREATE) or PUT only the drifted fields of an existing one (UPDATE)
#   --clear    (retire) the desired entries' records lose fixed IP + DNS record: use_fixedip=false,
#              local_dns_record_enabled=false, local_dns_record="" — reported as CLEAR / ABSENT / OK; with --apply, written
#
# Safety: a VM whose fixed IP or DNS name is already held by a DIFFERENT MAC is reported as CONFLICT and never written
# (e.g. a definition with a stale MAC must not create a duplicate reservation). Fix the definition or the record by hand.
#
# Legacy controller API with an API key: X-API-Key from the environment (UNIFI_API_KEY, never argv), base URL
# https://<console>/proxy/network/api/s/<site>. Output: a human report on stderr and one JSON document on stdout.
# Exit 0 = in sync or fully applied, 2 = drift or conflict (report mode, or a conflict left after --apply), 1 = error.

import argparse
import ipaddress
import json
import os
import ssl
import sys
import urllib.error
import urllib.request

COMPARED = ("name", "use_fixedip", "fixed_ip", "local_dns_record_enabled", "local_dns_record")


def call(base, key, method, path, body=None):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # the console's self-signed certificate (same as validate_certs: false elsewhere)
    req = urllib.request.Request(
        base.rstrip("/") + "/" + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"X-API-Key": key, "Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=20) as r:
            doc = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors="replace")[:300]
        raise RuntimeError(f"{method} {path}: HTTP {e.code} {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"{method} {path}: {e.reason}") from None
    meta = doc.get("meta", {})
    if meta.get("rc") not in (None, "ok"):
        raise RuntimeError(f"{method} {path}: {meta.get('msg', meta)}")
    return doc.get("data", [])


def network_for(ip, networks):
    addr = ipaddress.ip_address(ip)
    for n in networks:
        subnet = n.get("ip_subnet")
        if not subnet or n.get("purpose") in ("wan", "vpn-client", "remote-user-vpn"):
            continue
        try:
            if addr in ipaddress.ip_network(subnet, strict=False):
                return n
        except ValueError:
            continue
    return None


def plan(desired, users, networks, clear):
    by_mac = {(u.get("mac") or "").lower(): u for u in users}
    items = []
    for d in desired:
        mac = d["mac"].lower()
        rec = by_mac.get(mac)
        item = {"key": d["key"], "mac": mac, "name": d.get("name"), "action": "OK", "changes": {}}
        if d.get("unmanaged"):
            # host_definitions entry without a pinned MAC (e.g. a host installed from an ISO) — listed, never touched
            item.update(action="UNMANAGED", detail="not managed: no pinned MAC")
            items.append(item)
            continue
        if d.get("skip"):
            # unifi.manage: false — listed for visibility, never compared, written or cleared (not drift)
            item.update(action="SKIP", detail="unifi.manage: false")
            items.append(item)
            continue
        if clear:
            if rec is None:
                item["action"] = "ABSENT"
            else:
                want = {"use_fixedip": False, "local_dns_record_enabled": False, "local_dns_record": ""}
                ch = {k: v for k, v in want.items() if (rec.get(k) or ("" if k == "local_dns_record" else False)) != v}
                if ch:
                    item.update(action="CLEAR", id=rec["_id"], changes=ch, current={k: rec.get(k) for k in ch})
            items.append(item)
            continue

        # Someone else already holds this IP or DNS name?
        others = [u for u in users if (u.get("mac") or "").lower() != mac]
        clash = [u for u in others if u.get("use_fixedip") and u.get("fixed_ip") == d["ip"]]
        clash += [u for u in others if u.get("local_dns_record_enabled") and (u.get("local_dns_record") or "").lower() == d["dns"].lower()]
        if clash:
            item.update(action="CONFLICT", detail="held by " + ", ".join(
                sorted({f"{u.get('name') or '?'} ({(u.get('mac') or '?').lower()})" for u in clash})))
            items.append(item)
            continue

        net = network_for(d["ip"], networks)
        if net is None:
            item.update(action="CONFLICT", detail=f"no UniFi network contains {d['ip']}")
            items.append(item)
            continue
        want = {"name": d["name"], "use_fixedip": True, "fixed_ip": d["ip"],
                "local_dns_record_enabled": True, "local_dns_record": d["dns"]}
        if rec is None:
            item.update(action="CREATE", changes={"mac": mac, **want, "network_id": net["_id"]}, network=net.get("name"))
        else:
            ch = {k: v for k, v in want.items() if rec.get(k) != v}
            # network_id: live records often carry none (UniFi derives it); only fill it when switching fixed IP on
            if ch.get("use_fixedip") and not rec.get("network_id"):
                ch["network_id"] = net["_id"]
            elif rec.get("network_id") and rec.get("network_id") != net["_id"]:
                ch["network_id"] = net["_id"]
            if ch:
                item.update(action="UPDATE", id=rec["_id"], changes=ch,
                            current={k: rec.get(k) for k in ch if k != "network_id"})
        items.append(item)
    return items


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--url", required=True, help="https://<console>/proxy/network/api/s/<site>")
    ap.add_argument("--desired", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--clear", action="store_true")
    a = ap.parse_args()
    key = os.environ.get("UNIFI_API_KEY", "")
    if not key:
        print("ERROR: UNIFI_API_KEY is not set", file=sys.stderr)
        return 1
    try:
        desired = json.load(open(a.desired))
        users = call(a.url, key, "GET", "rest/user")
        networks = [] if a.clear else call(a.url, key, "GET", "rest/networkconf")
        items = plan(desired, users, networks, a.clear)
        applied = []
        if a.apply:
            for it in items:
                if it["action"] == "CREATE":
                    call(a.url, key, "POST", "rest/user", it["changes"])
                elif it["action"] in ("UPDATE", "CLEAR"):
                    call(a.url, key, "PUT", f"rest/user/{it['id']}", it["changes"])
                else:
                    continue
                applied.append(it["key"])
    except Exception as e:  # noqa: BLE001 — one clear error line for the playbook
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    counts = {}
    for it in items:
        counts[it["action"]] = counts.get(it["action"], 0) + 1
        what = ""
        if it["action"] == "CREATE":
            what = f" -> {it['changes']['name']} {it['changes']['fixed_ip']} {it['changes']['local_dns_record']} on {it.get('network')}"
        elif it["action"] in ("UPDATE", "CLEAR"):
            what = " " + ", ".join(f"{k}: {it.get('current', {}).get(k)!r} -> {v!r}" for k, v in it["changes"].items())
        elif it["action"] in ("CONFLICT", "SKIP", "UNMANAGED"):
            what = " " + it["detail"]
        done = " (applied)" if it["key"] in applied else ""
        print(f"{it['action']:8} {it['key']} [{it['mac']}]{what}{done}", file=sys.stderr)
    drift = [it["key"] for it in items if it["action"] in ("CREATE", "UPDATE", "CLEAR", "CONFLICT") and it["key"] not in applied]
    print(json.dumps({"mode": ("apply" if a.apply else "report") + ("+clear" if a.clear else ""),
                      "counts": counts, "applied": applied, "drift": drift, "items": items}))
    return 2 if drift else 0


if __name__ == "__main__":
    sys.exit(main())
