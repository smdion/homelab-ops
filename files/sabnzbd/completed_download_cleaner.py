#!/usr/bin/env python3
"""Clean up leftover completed-download folders that Sonarr/Radarr/Cleanuparr
have already finished with, but SABnzbd never deletes on its own.

Deployed by deploy_unraid_user_scripts.yaml to liberty (/mnt/user/appdata/scripts/) and run by the
"completed-download-cleaner" User Scripts entry (daily, 03:00, schedule set in the plugin).
No secrets in this file: the Sonarr/Radarr API keys and the Discord webhook come from
completed_download_cleaner.json next to it (mode 0600, rendered from the vault by the playbook).

Root cause: SABnzbd's history retention only prunes its history *list*, never
the physical files (confirmed via community research). Sonarr/Radarr's native
"Remove Completed"/"Remove Failed" download-client handling only covers
successful imports and genuine download failures -- a completed download that
gets REJECTED at import time (e.g. "Not a Custom Format upgrade") falls
through every native cleanup path. The files just sit on disk forever, and
Sonarr's periodic folder rescan keeps rediscovering them, causing the same
release to loop through Cleanuparr's strike system indefinitely.

Safety model (mirrors Cleanuparr's own Orphaned Files feature, which does
this for torrent clients but has no Usenet support at all): a folder is only
a deletion candidate if its release name is NOT present in Sonarr's or
Radarr's current queue. If Sonarr/Radarr are still tracking it (e.g. genuinely
still downloading, or sitting there needing a manual import), it is never
touched, regardless of age. Only once *both* apps have completely finished with
an entry (imported, or Cleanuparr already struck+removed+blocklisted it) does it
become eligible, and even then only after min_age_hours to avoid racing an
in-progress decision.

Usage:
  completed_download_cleaner.py [--config PATH] [--dry-run]
  --dry-run   list what would be deleted; delete nothing and post nothing
"""
import argparse
import json
import shutil
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_CONFIG = Path(__file__).with_name("completed_download_cleaner.json")
LIST_MAX = 15            # names listed in the Discord embed
FIELD_MAX = 1024         # Discord embed field value limit


def get(url, key, path):
    req = urllib.request.Request(f"{url}/api/v3/{path}", headers={"X-Api-Key": key})
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def queue_titles(url, key):
    records = get(url, key, "queue?pageSize=1000").get("records", [])
    return {r["title"] for r in records if r.get("title")}


def find_leftovers(complete_dir, active, min_age_hours, now):
    """(candidates, skipped_active, skipped_young); candidates are (path, size_bytes)."""
    candidates, skipped_active, skipped_young = [], 0, 0
    cutoff_seconds = min_age_hours * 3600
    for entry in sorted(complete_dir.iterdir()):
        if entry.name in active:
            skipped_active += 1
            continue
        if now - entry.stat().st_mtime < cutoff_seconds:
            skipped_young += 1
            continue
        size = (sum(f.stat().st_size for f in entry.rglob("*") if f.is_file())
                if entry.is_dir() else entry.stat().st_size)
        candidates.append((entry, size))
    return candidates, skipped_active, skipped_young


def build_embed(style, deleted):
    """An embed shaped like tasks/common/notify.yaml's ("{name} {operation}" title, "Status — detail"
    description, host as author); colors and images come from group_vars via the config's "discord"."""
    total_gb = sum(s for _, s in deleted) / 1e9
    lines = "\n".join(f"- {n}" for n, _ in deleted[:LIST_MAX])
    if len(deleted) > LIST_MAX:
        lines += f"\n...and {len(deleted) - LIST_MAX} more"
    if len(lines) > FIELD_MAX:
        lines = lines[:FIELD_MAX - 1] + "…"
    icon = style.get("icon", "")
    return {
        "title": "Downloads Cleanup",
        "description": (f"Successful — removed {len(deleted)} leftover download folder(s) ({total_gb:.1f} GB) "
                        "no longer referenced by Sonarr/Radarr's queue"),
        "color": int(style.get("color_success", 32768)),
        "fields": [{"name": "Removed", "value": lines or "-", "inline": False}],
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "author": {"name": style.get("author", "liberty"), "icon_url": icon},
        "thumbnail": {"url": style.get("thumbnail", "")},
    }


def discord_notify(style, deleted):
    if not style.get("webhook_id") or not style.get("webhook_token"):
        return
    url = f"https://discord.com/api/webhooks/{style['webhook_id']}/{style['webhook_token']}"
    payload = {"username": "Ansible Bot", "avatar_url": style.get("icon", ""), "embeds": [build_embed(style, deleted)]}
    try:
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                     headers={"Content-Type": "application/json",
                                              "User-Agent": "completed-download-cleaner"})
        urllib.request.urlopen(req, timeout=10).read()
    except Exception as e:
        print(f"WARNING: discord notify failed: {e}")


def main(argv=None):
    ap = argparse.ArgumentParser(description="Remove completed downloads Sonarr/Radarr no longer track.")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--dry-run", action="store_true", help="list only; delete nothing, post nothing")
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text())

    active = (queue_titles(cfg["sonarr_url"], cfg["sonarr_key"])
              | queue_titles(cfg["radarr_url"], cfg["radarr_key"]))
    complete_dir = Path(cfg["complete_dir"])
    if not complete_dir.is_dir():
        print(f"ERROR: {complete_dir} not found")
        return 1

    candidates, skipped_active, skipped_young = find_leftovers(
        complete_dir, active, float(cfg.get("min_age_hours", 6)), datetime.now(timezone.utc).timestamp())

    deleted = []
    for entry, size in candidates:
        if not args.dry_run:
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink()
        deleted.append((entry.name, size))

    verb = "Would delete" if args.dry_run else "Deleted"
    print(f"{verb} {len(deleted)} leftover entries, skipped {skipped_active} still-active, {skipped_young} too young")
    for name, size in deleted:
        print(f"  {name} ({size / 1e9:.1f} GB)")

    if deleted and not args.dry_run:
        discord_notify(cfg.get("discord") or {}, deleted)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
