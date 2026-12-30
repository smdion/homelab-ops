#!/usr/bin/env python3
# tautulli_watched_cleanup — have Plex delete a video some time after
# Tautulli reports it as watched, for "disposable" library sections
# (YouTube/Twitch VOD libraries fed by yt-dlp downloads). Configured as the
# script for a Tautulli "Watched" notification agent — NOT run on a poll
# loop. Tautulli has no built-in interval/cron trigger (checked against the
# actual source of the running instance, v2.17.2 — only event-based triggers
# exist), so this is event-driven instead: on_watched fires the script the
# moment an item is marked watched, and the script itself sleeps until
# MIN_HOURS_SINCE_WATCHED has elapsed before re-checking and deleting.
#
# This is safe to do because of how Tautulli actually dispatches Script
# notifications (confirmed by reading notifiers.py in the running
# container): SCRIPTS.agent_notify() launches run_script() in its own
# throwaway thread and returns immediately — it does not block Tautulli's
# notification queue workers. So one sleeping script instance per watched
# item does not delay or block any other notification. The Script agent's
# own per-script kill-timer (default 30s) must be set to 0 (no timeout) in
# its Configuration tab, or Tautulli will kill the process before the sleep
# finishes.
#
# Every pending deletion is also a small file in the pending folder next to the log, named after its rating key and
# holding the time it is due. A container restart kills the sleeping process but not that file: the next watched
# event, of any library, settles whatever is overdue. A file is removed only once its item is settled (deleted, gone
# from Plex, not watched any more, not in an allowed section), so a Plex or Tautulli outage is retried as well.
#
# Plex deletes the video, not this script: the container has no mount of the video folders. Plex needs "Allow media
# deletion" (Settings -> Library) for it.
#
# Deployed by IaC: the tautulli entry in vars/definitions/container_definitions.yaml lists this file under
# copy_files, so Deploy — Docker Stacks [Apply] (deploy_stacks.yaml, stack=tautulli) copies it to the host directory
# backing the container's /config, at /config/scripts/tautulli_watched_cleanup.py. That entry sets
# restart: false: Tautulli execs the script fresh for every event, so a changed copy needs no container restart.
#
# MANUAL STEP (Tautulli's UI, not in IaC): the trigger. Settings -> Notification Agents -> Add a new
# notification agent -> Script, then:
#   Configuration tab: Script Folder = /config/scripts
#                      Script File   = tautulli_watched_cleanup.py
#                      Script Timeout = 0 (no timeout; the script sleeps MIN_HOURS before deleting)
#   Triggers tab:      Watched (only)
#   Arguments tab:     Watched -> Script Arguments = {rating_key} {section_id}
#                      (exactly these two, in this order; nothing else)
# The section_id argument is only a cheap first filter. Deletion is authorised by the item's OWN library
# section, re-read from Tautulli right before deleting (remediation #54): an item whose section is not in
# TAUTULLI_CLEANUP_SECTION_IDS is never deleted, whatever the argument says.
#
# Usage: tautulli_watched_cleanup.py RATING_KEY SECTION_ID [--dry-run]
#
# Config is entirely environment variables — no .env file of its own. Two
# sources, both wired up via this repo's IaC rather than anything bespoke:
#   - TAUTULLI_URL / TAUTULLI_APIKEY / PLEX_URL / PLEX_TOKEN are injected
#     automatically by Tautulli itself for every Script notification
#     (confirmed in notifiers.py's run_script()) — nothing to configure.
#   - TAUTULLI_CLEANUP_SECTION_IDS / TAUTULLI_CLEANUP_MIN_HOURS /
#     TAUTULLI_CLEANUP_LOG_FILE come from the "media" stack's own
#     docker-compose .env, defined in this repo at
#     vars/definitions/container_definitions.yaml (tautulli.env /
#     tautulli.compose.environment) and rendered by roles/docker_stacks/templates/env.j2 —
#     the same mechanism every other container's custom env vars use.
#     For manual/CLI testing outside the container, just export these
#     seven vars yourself before running.
#
# Deliberately stdlib-only (urllib), not requests: this runs inside the
# linuxserver/tautulli container, which gets recreated on every image update
# (pip installing into it would vanish on the next pull). Nothing to install
# means nothing to lose.

import argparse
import json
import logging
import logging.handlers
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

REQUIRED_ENV = ["TAUTULLI_URL", "TAUTULLI_APIKEY", "PLEX_URL", "PLEX_TOKEN", "TAUTULLI_CLEANUP_SECTION_IDS"]
DEFAULT_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tautulli_watched_cleanup.log")

REQUEST_TIMEOUT = 30  # seconds, per HTTP call
LOG_MAX_BYTES = 1_000_000
LOG_BACKUP_COUNT = 3
PENDING_DIR_NAME = "tautulli_watched_cleanup_pending"  # in the folder of the log
OVERDUE_GRACE = 600  # seconds past due before another process takes over: the item's own process goes first

_logger = logging.getLogger("tautulli_watched_cleanup")


def load_config():
    missing = [k for k in REQUIRED_ENV if not os.environ.get(k)]
    if missing:
        sys.stderr.write(
            f"tautulli_watched_cleanup: missing required environment variable(s): {', '.join(missing)}\n"
        )
        sys.exit(1)

    section_ids = [s.strip() for s in os.environ["TAUTULLI_CLEANUP_SECTION_IDS"].split(",") if s.strip()]
    if not section_ids:
        sys.stderr.write("tautulli_watched_cleanup: TAUTULLI_CLEANUP_SECTION_IDS resolved to an empty list\n")
        sys.exit(1)

    return {
        "TAUTULLI_URL": os.environ["TAUTULLI_URL"].rstrip("/"),
        "TAUTULLI_API_KEY": os.environ["TAUTULLI_APIKEY"],
        "PLEX_URL": os.environ["PLEX_URL"].rstrip("/"),
        "PLEX_TOKEN": os.environ["PLEX_TOKEN"],
        "SECTION_IDS": section_ids,
        "MIN_HOURS_SINCE_WATCHED": float(os.environ.get("TAUTULLI_CLEANUP_MIN_HOURS", "6")),
        "LOG_FILE": os.environ.get("TAUTULLI_CLEANUP_LOG_FILE", DEFAULT_LOG_FILE),
    }


def setup_logging(log_file):
    _logger.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    file_handler = logging.handlers.RotatingFileHandler(
        log_file, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
    )
    file_handler.setFormatter(fmt)
    _logger.addHandler(file_handler)

    # Also echo to stderr so manual test runs show output immediately without
    # having to tail the log file in a second terminal.
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(fmt)
    _logger.addHandler(stream_handler)


class TautulliError(Exception):
    """Tautulli answered, with result != success. status is the HTTP status
    (Tautulli's API v2 sends 400 with a JSON error body for a failed command,
    e.g. get_metadata on an item Plex no longer has), or None on a 200."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


class RequestError(Exception):
    """Wraps any network/HTTP-level failure (unreachable host, timeout, non-2xx
    status) so callers can catch one thing regardless of the urllib exception
    shape underneath. For an HTTP error, status is its code and body the
    response body parsed as JSON (None if it is not JSON)."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


def _http_error(e):
    """RequestError from a urllib HTTPError, keeping its status and its body:
    urllib raises on any non-2xx, and the body is where Tautulli says why."""
    body = None
    try:
        body = json.loads(e.read())
    except (OSError, ValueError):
        pass
    return RequestError(str(e), status=e.code, body=body)


def http_get_json(url, params, timeout=REQUEST_TIMEOUT):
    query = urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(f"{url}?{query}", timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise _http_error(e) from e
    except (urllib.error.URLError, OSError, json.JSONDecodeError) as e:
        raise RequestError(str(e)) from e


def http_status(url, params, timeout=REQUEST_TIMEOUT):
    """HTTP status of a GET (body ignored); a 4xx/5xx is returned, not raised.
    Unreachable host or timeout still raises RequestError."""
    query = urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(f"{url}?{query}", timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code
    except (urllib.error.URLError, OSError) as e:
        raise RequestError(str(e)) from e


def http_delete(url, params, timeout=REQUEST_TIMEOUT):
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{url}?{query}", method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=timeout):
            pass
    except (urllib.error.URLError, OSError) as e:
        raise RequestError(str(e)) from e


def tautulli_request(config, cmd, **params):
    params = {"apikey": config["TAUTULLI_API_KEY"], "cmd": cmd, **params}
    try:
        body = http_get_json(f"{config['TAUTULLI_URL']}/api/v2", params)
    except RequestError as e:
        # Tautulli's own error answer (HTTP 400 + JSON) is a TautulliError carrying its message; anything without
        # that body (proxy page, 5xx, network) stays a RequestError.
        payload = (e.body or {}).get("response") if isinstance(e.body, dict) else None
        if isinstance(payload, dict) and payload.get("result") == "error":
            raise TautulliError(payload.get("message") or f"Tautulli API error running {cmd}",
                                status=e.status) from e
        raise
    payload = body.get("response", {})
    if payload.get("result") != "success":
        raise TautulliError(payload.get("message") or f"Tautulli API error running {cmd}")
    return payload.get("data")


def get_item_metadata(config, rating_key):
    """One get_metadata call gives us everything needed: title, section_id,
    last_viewed_at (for the re-check after the wait) and file path(s) via
    media_info -> parts -> file. last_viewed_at is also set on an item that was
    only started, so it proves nothing without Tautulli's watched event."""
    return tautulli_request(config, "get_metadata", rating_key=rating_key) or {}


def plex_item_gone(config, rating_key):
    """True only when Plex itself answers 404 for the rating_key: the item was
    deleted or re-keyed (a rescan of a replaced file gives it a new key).
    Any other answer, or no answer, is False (not proven gone)."""
    try:
        status = http_status(f"{config['PLEX_URL']}/library/metadata/{rating_key}",
                             {"X-Plex-Token": config["PLEX_TOKEN"]})
    except RequestError:
        return False
    return status == 404


def section_allowed(config, data):
    """Remediation #54: deletion is authorised by the item's OWN library section
    (from get_metadata), never by the section_id argument Tautulli passed in."""
    return str(data.get("section_id") or "") in config["SECTION_IDS"]


def file_paths_from_metadata(data):
    paths = []
    for media in data.get("media_info", []) or []:
        for part in media.get("parts", []) or []:
            file_path = part.get("file")
            if file_path:
                paths.append(file_path)
    return paths


def delete_plex_item(config, rating_key):
    http_delete(
        f"{config['PLEX_URL']}/library/metadata/{rating_key}",
        {"X-Plex-Token": config["PLEX_TOKEN"]},
    )


def delete_item(config, rating_key, data):
    """Have Plex delete the item and its file(s). data is the item's own get_metadata answer: the section check lives
    here, so no caller can delete without it. Returns whether the item is settled (False: try again later)."""
    title = data.get("title") or rating_key
    if not section_allowed(config, data):
        _logger.warning("NOT deleting '%s' (rating_key=%s): its own library section %r is not in the allowed "
                        "sections %s", title, rating_key, data.get("section_id"), ",".join(config["SECTION_IDS"]))
        return True
    paths = file_paths_from_metadata(data)
    if not paths:
        _logger.warning("skipping '%s' (rating_key=%s): no file paths returned by Tautulli", title, rating_key)
        return True

    try:
        delete_plex_item(config, rating_key)
    except RequestError as e:
        _logger.error("Plex did not delete '%s' (rating_key=%s), will retry: %s", title, rating_key, e)
        return False
    _logger.info("deleted through Plex: '%s' (rating_key=%s), file(s) %s", title, rating_key, paths)
    return True


def recheck_and_delete(config, rating_key):
    """Returns whether the item is settled (False: try again later)."""
    try:
        data = get_item_metadata(config, rating_key)
    except TautulliError as e:
        # Tautulli answered "error" for this key (HTTP 400). After the wait that is normally an item Plex no longer
        # has: deleted by hand or re-keyed by a rescan. Plex's own 404 proves it; without that proof it stays an
        # error. Either way nothing is deleted.
        if plex_item_gone(config, rating_key):
            _logger.info("rating_key=%s is no longer in Plex after waiting (Tautulli: %s); nothing to delete",
                         rating_key, e)
            return True
        _logger.error("could not re-check rating_key=%s after waiting, will retry: %s", rating_key, e)
        return False
    except RequestError as e:
        _logger.error("could not re-check rating_key=%s after waiting, will retry: %s", rating_key, e)
        return False

    if not data.get("last_viewed_at"):
        _logger.info("'%s' (rating_key=%s) no longer marked watched, skipping deletion",
                     data.get("title") or rating_key, rating_key)
        return True

    return delete_item(config, rating_key, data)


def pending_dir(config):
    return os.path.join(os.path.dirname(config["LOG_FILE"]), PENDING_DIR_NAME)


def save_pending(config, rating_key, due):
    """Remember the deletion on disk. Written aside and renamed, so a reader never sees half a file."""
    path = os.path.join(pending_dir(config), rating_key)
    try:
        os.makedirs(pending_dir(config), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            f.write(str(due))
        os.replace(path + ".tmp", path)
    except OSError as e:
        _logger.error("could not save the pending deletion of rating_key=%s, a restart would lose it: %s",
                      rating_key, e)


def settle(config, rating_key):
    """The wait is over: re-check the item, delete it, and forget it unless it has to be retried."""
    if not recheck_and_delete(config, rating_key):
        return
    try:
        os.remove(os.path.join(pending_dir(config), rating_key))
    except FileNotFoundError:
        pass
    except OSError as e:
        _logger.error("could not remove the pending file of rating_key=%s: %s", rating_key, e)


def settle_overdue(config):
    """Settle the deletions whose own process is gone (container restart) or could not reach Plex or Tautulli."""
    try:
        keys = sorted(k for k in os.listdir(pending_dir(config)) if k.isdigit())
    except FileNotFoundError:
        return
    except OSError as e:
        _logger.error("cannot list the pending deletions: %s", e)
        return
    for rating_key in keys:
        try:
            with open(os.path.join(pending_dir(config), rating_key), encoding="utf-8") as f:
                due = float(f.read())
        except FileNotFoundError:
            continue    # its own process settled it just now
        except (OSError, ValueError) as e:
            _logger.error("cannot read the pending file of rating_key=%s, leaving it: %s", rating_key, e)
            continue
        if time.time() >= due + OVERDUE_GRACE:
            _logger.info("overdue deletion found: rating_key=%s", rating_key)
            settle(config, rating_key)


def dry_run_event(config, rating_key, section_id):
    if section_id not in config["SECTION_IDS"]:
        _logger.info("[dry-run] would ignore rating_key=%s: section %s not configured", rating_key, section_id)
        return
    try:
        data = get_item_metadata(config, rating_key)
    except (RequestError, TautulliError) as e:
        _logger.error("[dry-run] could not look up rating_key=%s: %s", rating_key, e)
        return
    title = data.get("title") or rating_key
    if not section_allowed(config, data):
        _logger.warning("[dry-run] would NOT delete '%s' (rating_key=%s): its own library section %r is not "
                        "in the allowed sections", title, rating_key, data.get("section_id"))
        return
    _logger.info("[dry-run] would sleep %.1fh, then re-check watched state and have Plex delete '%s' "
                 "(rating_key=%s), file(s) %s", config["MIN_HOURS_SINCE_WATCHED"], title, rating_key,
                 file_paths_from_metadata(data))


def watched_event(config, rating_key, section_id):
    wanted = section_id in config["SECTION_IDS"]
    wait = config["MIN_HOURS_SINCE_WATCHED"] * 3600
    if wanted:
        _logger.info("watched event received: rating_key=%s section=%s — will re-check and delete in %.1fh",
                     rating_key, section_id, config["MIN_HOURS_SINCE_WATCHED"])
        save_pending(config, rating_key, time.time() + wait)    # before anything that can be slow or fail
    settle_overdue(config)
    if wanted:
        time.sleep(wait)
        settle(config, rating_key)


def main():
    ap = argparse.ArgumentParser(description="Have Plex delete a watched item after a wait (see the file header).")
    ap.add_argument("rating_key", help="Plex rating_key of the watched item")
    ap.add_argument("section_id", help="Tautulli section_id the item belongs to")
    ap.add_argument("--dry-run", action="store_true", help="log actions without waiting or deleting anything")
    args = ap.parse_args()
    if not args.rating_key.isdigit():   # it names the pending file
        ap.error("RATING_KEY must be a number")

    config = load_config()
    setup_logging(config["LOG_FILE"])
    if args.dry_run:
        dry_run_event(config, args.rating_key, args.section_id)
    else:
        watched_event(config, args.rating_key, args.section_id)


if __name__ == "__main__":
    main()
