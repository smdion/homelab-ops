#!/usr/bin/env python3
"""Sync Alton Brown's "Cooks Food" YouTube series into Sonarr.

No Usenet or torrent indexer will ever have this content: it is on YouTube only. This puts it into Sonarr's library
directly, for one channel (not the ~50 channels of the fast_check.py archive pipeline). Sonarr's own `hasFile` is the
only checkpoint: an episode is needed when Sonarr knows it and has no file for it, checked fresh every run, so there is
no archive or state file that could drift.

Runs on the liberty HOST, deployed by the alton_brown User Scripts job (vars/configs/user_scripts/alton_brown.yaml) and
run by its entry once a day. yt-dlp runs inside the metube container, which has the working cookies and extractor
settings (plain yt-dlp hits YouTube's bot check). The finished file is moved over the host's /mnt/remotes mount into
Sonarr's library, and a Sonarr rescan picks it up.

No secrets in this file: the Sonarr key, the Discord webhook and the paths come from alton_brown_sync.json next to it
(0600, rendered from the vault by the job).

Discord (files/pia/discord_post.py): episodes added, an episode that failed, and a run that could not finish, such as
expired YouTube cookies or Sonarr not answering. Nothing else watches this script, so a failed run must say so itself.

Usage:
  alton_brown_sync.py [--config PATH] [--dry-run]
  --dry-run   list the episodes it would download; download nothing and post nothing
"""
import argparse
import json
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path

import discord_post  # files/pia/discord_post.py, deployed next to this script

DEFAULT_CONFIG = Path(__file__).with_name("alton_brown_sync.json")

# Requires the series title prefix, not just "Episode N": the channel also posts an unrelated "QQ" series with
# "Episode N" titles ("QQ Episode 16: ..."), which would land on the same episode number and overwrite the real file.
EPISODE_TITLE_RE = re.compile(r"Alton Brown Cooks Food\s*\|\s*Episode\s+(\d+)", re.IGNORECASE)


def sonarr(cfg, path, body=None):
    """GET, or POST when there is a body."""
    req = urllib.request.Request(
        f"{cfg['sonarr_url']}/api/v3/{path}", data=None if body is None else json.dumps(body).encode(),
        headers={"X-Api-Key": cfg["sonarr_key"], "Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=30).read())


def notify(cfg, status, detail, fields=()):
    error = discord_post.post(cfg.get("discord"), "Series Sync", status, detail, fields, "alton_brown_sync")
    if error:
        print(f"WARNING: discord notify failed: {error}")


def metube(*args, timeout):
    """Run a command in the metube container. Raises with the last line it printed when it fails."""
    out = subprocess.run(["docker", "exec", "metube", *args], capture_output=True, text=True, timeout=timeout)
    if out.returncode != 0:
        said = (out.stderr or out.stdout or "").strip().splitlines()
        raise RuntimeError(f"{args[0]} failed (exit {out.returncode}): {said[-1] if said else 'no output'}")
    return out.stdout


def list_channel_videos(cfg):
    data = json.loads(metube("yt-dlp", "--flat-playlist", "-J", cfg["source_url"], timeout=120))
    videos = []
    for entry in data.get("entries", []):
        m = EPISODE_TITLE_RE.search(entry.get("title") or "")
        if m:
            videos.append({"season": 1, "episode": int(m.group(1)),
                           "url": f"https://www.youtube.com/watch?v={entry['id']}"})
    return videos


def build_needed(sonarr_episodes, videos):
    """The videos whose episode Sonarr knows and has no file for."""
    known = {(e["seasonNumber"], e["episodeNumber"]): e for e in sonarr_episodes}
    needed = []
    for v in videos:
        ep = known.get((v["season"], v["episode"]))
        if ep and not ep.get("hasFile"):
            needed.append({"url": v["url"], "sonarr_episode": ep})
    return needed


def download(cfg, url):
    """Download one video in the container. Returns its path on the host."""
    out = metube(
        "yt-dlp", "-i", "-q",
        "--cookies", cfg["cookies_path"],
        "--extractor-args", "youtube:player-client=default,-tv,web_safari,web_embedded",
        "--merge-output-format", "mp4",
        "-o", f"{cfg['staging_container_dir']}/%(id)s.%(ext)s",
        "--print", "after_move:filepath",
        url, timeout=1800,
    ).strip()
    if not out:
        raise RuntimeError("yt-dlp named no output file")
    path = Path(cfg["staging_host_dir"]) / Path(out.splitlines()[-1]).name
    if not path.exists():
        raise RuntimeError(f"downloaded, but {path} is not there")
    return path


def sanitize(name):
    return re.sub(r'[\\/:*?"<>|]', "-", name)


def place(cfg, source, ep):
    """Move a finished download into Sonarr's library. Returns its new path."""
    season, number = ep["seasonNumber"], ep["episodeNumber"]
    folder = Path(cfg["tv_root"]) / cfg["series_folder"] / f"Season {season:02d}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / (f"{cfg['series_folder']} - S{season:02d}E{number:02d} - "
                       f"{sanitize(ep.get('title', 'Episode'))}{source.suffix}")
    # The staging directory and the library are different filesystems, which rename() cannot cross; shutil.move() copies
    # and deletes instead.
    shutil.move(str(source), str(target))
    return target


def sync(cfg, dry_run):
    if not Path(cfg["tv_root"]).is_dir():
        raise RuntimeError(f"{cfg['tv_root']} is not there: is the share mounted?")
    videos = list_channel_videos(cfg)
    print(f"{len(videos)} numbered episodes found in channel uploads")
    needed = build_needed(sonarr(cfg, f"episode?seriesId={cfg['series_id']}"), videos + cfg["manual_overrides"])
    print(f"{len(needed)} episode(s) needed (missing in Sonarr)")

    if needed and not dry_run:
        # Made in the container, not on the host, so that it belongs to the container's user, who has to write to it.
        metube("mkdir", "-p", cfg["staging_container_dir"], timeout=10)

    added, failed = [], []
    for item in needed:
        ep = item["sonarr_episode"]
        label = f"S{ep['seasonNumber']:02d}E{ep['episodeNumber']:02d} - {ep.get('title', 'Episode')}"
        if dry_run:
            print(f"Would download {label} from {item['url']}")
            continue
        print(f"Downloading {label} ...")
        try:
            print(f"  placed: {place(cfg, download(cfg, item['url']), ep)}")
            added.append(label)
        except Exception as e:  # one bad video must not stop the others
            print(f"  FAILED: {e}")
            failed.append((label, str(e)))

    # Before the rescan: if Sonarr stops answering now, the files are in place all the same.
    if added:
        notify(cfg, "successful", f"added {len(added)} episode(s) to Sonarr",
               [("Added", "\n".join(f"- {label}" for label in added), False)])
    if failed:
        notify(cfg, "failed", f"{len(failed)} episode(s) could not be added; the next run tries again",
               [(label, error, False) for label, error in failed])
    if added:
        sonarr(cfg, "command", {"name": "RescanSeries", "seriesId": cfg["series_id"]})
        print(f"Triggered Sonarr rescan. {len(added)} episode(s) added.")
    return 1 if failed else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="Download the series' missing episodes from YouTube into Sonarr.")
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    ap.add_argument("--dry-run", action="store_true", help="list only; download nothing, post nothing")
    args = ap.parse_args(argv)
    cfg = json.loads(args.config.read_text())
    try:
        return sync(cfg, args.dry_run)
    except Exception as e:  # whatever stopped the run, the alert is the only place it shows
        print(f"ERROR: {e}")
        if not args.dry_run:
            notify(cfg, "failed", "the run stopped before it was done", [("Error", str(e), False)])
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
