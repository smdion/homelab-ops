#!/usr/bin/env python3
# beszel_quiet — tell the Beszel hub that a playbook is about to take something down on purpose, and that it is done.
# Run on the controller by tasks/monitoring/beszel_quiet.yaml. Two independent tools:
#
#   --address   a one-time quiet window for that system (a reboot). Beszel DROPS notifications inside a window (it does
#               not queue them), so windows are kept short and tied to one run: `open` creates a window from now to
#               now + --minutes; `close` deletes the windows this script opened. A run that dies between the two leaves
#               the window to expire on its own.
#   --monitors  the network monitors that probe the host being worked on, from other systems. `open` pauses them,
#               `close` resumes them. A window would not do: the loss alert judges the past hour, so its "recovered"
#               message comes long after the run, and a window on the probing system would hide that system's own
#               alerts. A paused monitor closes its incident silently and starts with an empty history. A run that dies
#               leaves it paused until the next run for that host or the next beszel_sync, which enables it again.
#
#   beszel_quiet.py --hub-url URL --action open  --minutes 30 --address 10.0.0.10 [--address ...]
#   beszel_quiet.py --hub-url URL --action close              --address 10.0.0.10 [--address ...]
#   beszel_quiet.py --hub-url URL --action open|close
#                   --monitors '[{"address": "10.0.0.11", "protocol": "tcp", "target": "10.0.0.10", "port": 5432}]'
#
# Systems are matched by ADDRESS (the same identity beszel_sync.py uses), monitors by (protocol, target, port) on their
# system. Only one-time windows owned by the sync user are ever deleted, and only those still open; daily windows and
# anyone else's are left alone.
# Credentials come from the environment: BESZEL_USER, BESZEL_PASSWORD. Exit 0 = done (an unknown address or monitor is
# reported, not fatal: this is best effort), 1 = hub error.

import argparse
import datetime
import json
import os
import sys
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from beszel_sync import Hub  # noqa: E402  (same directory; reuse the API client)


def pb_time(t):
    """PocketBase date format (UTC)."""
    return t.strftime("%Y-%m-%d %H:%M:%S.000Z")


def set_monitors(hub, by_addr, wanted, enabled):
    """Pause (enabled=False) or resume the wanted monitors; returns the number of hub errors."""
    existing = {(m["system"], m["protocol"], m["target"], int(m.get("port") or 0)): m
                for m in hub.list("network_monitors")}
    errors = 0
    for w in wanted:
        s = by_addr.get(w["address"])
        label = f"{w['protocol']} {w['target']}" + (f":{w['port']}" if w.get("port") else "")
        m = existing.get((s["id"], w["protocol"], w["target"], int(w.get("port") or 0))) if s else None
        if m is None:
            print(f"  SKIP   {label}: no such monitor on the hub", file=sys.stderr)
            continue
        if bool(m.get("enabled", True)) == enabled:
            continue
        st, _ = hub.call("PATCH", f"/api/collections/network_monitors/records/{m['id']}", {"enabled": enabled})
        ok = st == 200
        print(f"  {('RESUME' if enabled else 'PAUSE ') if ok else 'ERROR '} {s['name']}: {label}"
              + ("" if ok else f" (HTTP {st})"), file=sys.stderr)
        errors += 0 if ok else 1
    return errors


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hub-url", required=True)
    ap.add_argument("--action", choices=["open", "close"], required=True)
    ap.add_argument("--address", action="append", default=[])
    ap.add_argument("--monitors", type=json.loads, default=[])
    ap.add_argument("--minutes", type=int, default=30)
    args = ap.parse_args()

    hub = Hub(args.hub_url)
    errors = 0
    try:
        uid = hub.login(os.environ["BESZEL_USER"], os.environ["BESZEL_PASSWORD"])
        by_addr = {s["host"]: s for s in hub.list("systems")}
        if args.monitors:
            errors += set_monitors(hub, by_addr, args.monitors, args.action == "close")
    except (KeyError, RuntimeError, OSError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    now = datetime.datetime.now(datetime.timezone.utc)
    for addr in args.address:
        s = by_addr.get(addr)
        if s is None:
            print(f"  SKIP   {addr}: no Beszel system with this address", file=sys.stderr)
            continue
        if args.action == "open":
            body = {"user": uid, "system": s["id"], "type": "one-time",
                    "start": pb_time(now), "end": pb_time(now + datetime.timedelta(minutes=args.minutes))}
            st, res = hub.call("POST", "/api/collections/quiet_hours/records", body)
            ok = st == 200
            print(f"  {'QUIET' if ok else 'ERROR'}  {s['name']}: {args.minutes} min"
                  + ("" if ok else f" (HTTP {st})"), file=sys.stderr)
        else:
            flt = urllib.parse.quote(f"system='{s['id']}' && user='{uid}' && type='one-time' && end>'{pb_time(now)}'")
            st, res = hub.call("GET", f"/api/collections/quiet_hours/records?perPage=50&filter={flt}")
            items = res.get("items", []) if st == 200 and isinstance(res, dict) else []
            ok = st == 200
            for q in items:
                dst, _ = hub.call("DELETE", f"/api/collections/quiet_hours/records/{q['id']}")
                ok = ok and dst == 204
            print(f"  {'OPEN' if ok else 'ERROR'}  {s['name']}: closed {len(items)} window(s)"
                  + ("" if ok else f" (HTTP {st})"), file=sys.stderr)
        errors += 0 if ok else 1
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
