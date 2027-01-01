#!/usr/bin/env python3
"""Every folder a compose container keeps data in is backed up, or says here why not. Static: no vault, no hosts.

The backup of a stack takes its compose dir and the homelab.backup.paths labels of its containers
(tasks/backup/backup_single_stack.yaml). A new container whose data folder has no label would be left out without a
word, as AirTrail's uploads and Dozzle's settings were until 2026-12-27. So for every container of a Compose stack
(vars/definitions/stacks/, read from generated/container_definitions.yaml):

  1. each data mount (${APPSDIR}/..., /opt/..., a named volume) is under a homelab.backup.paths of a container of the
     same stack, or is in NOT_BACKED_UP with the reason
  2. each entry of NOT_BACKED_UP is still a mount that needs it

unRAID containers: scripts/check_container_catalog.py. A declared path missing on the host: the backup itself fails.

Usage: python3 scripts/check_backup_coverage.py     (exit 1 with the problems listed)
"""
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
APPSDIR = "/opt"      # docker_appsdir
NOT_BACKED_UP = {     # (container, mount source): why
    ("mariadb", "/opt/mariadb"): "live database files; every database is dumped (Backup - Database)",
    ("postgres", "/opt/postgres"): "live database files; every database is dumped (Backup - Database)",
    ("beszel", "/opt/beszel_socket"): "a socket",
    ("vpn_beszel_agent", "/opt/beszel_socket"): "a socket",
    ("attention-feed", "/opt/attention"): "feed files, written again every few minutes",
    ("attention-feed-writer", "/opt/attention"): "feed files, written again every few minutes",
    ("attention-feed-writer", "/opt/attention-feed-writer/attention_feed.py"): "deployed from this repo",
    ("attention-feed-writer", "/opt/attention-feed-writer/requirements.txt"): "deployed from this repo",
    ("amp-feed", "/opt/attention"): "feed files, written again every few minutes",
    ("amp-feed", "/opt/amp-feed/amp_feed.py"): "deployed from this repo",
    ("pikvm-relay", "/opt/pikvm-relay/pikvm_relay.py"): "deployed from this repo",
    ("code_server", "core"): "NFS mount of another host's /opt, backed up there",
    ("code_server", "apps"): "NFS mount of another host's /opt, backed up there",
    ("code_server", "dev"): "NFS mount of this host's /opt, backed up by its stacks",
    ("code_server", "vps"): "NFS mount of another host's /opt, backed up there",
    ("code_server", "/opt/CLAUDE.md"): "deployed from this repo",
    ("docs", "/opt/repos/homelab-docs/site"): "built from git by Deploy - Docs; also in code-server's archive (/opt/repos)",
    ("ledgr", "ledgr_data"): "the app's own pre-upgrade dumps; its database is dumped",
    ("ledgrdemo", "ledgrdemo_data"): "demo data",
    ("nfs", "/opt"): "exports the folders of the other containers",
}


def data_mounts(entry):
    """The sources of a container's mounts that can hold its data: under APPSDIR, or a named volume."""
    out = []
    for volume in (entry.get("compose") or {}).get("volumes") or []:
        source = str(volume).split(":")[0].replace("${APPSDIR}", APPSDIR).rstrip("/")
        if source == APPSDIR or source.startswith(APPSDIR + "/") or not source.startswith(("/", ".", "$")):
            out.append(source)
    return out


def problems(containers, exempt):
    declared = {}
    for entry in containers.values():
        labels = (entry.get("compose") or {}).get("labels") or {}
        declared.setdefault(entry.get("stack"), []).extend(
            p.rstrip("/") for p in str(labels.get("homelab.backup.paths", "")).split(",") if p)
    out, used = [], set()
    for key, entry in containers.items():
        for source in data_mounts(entry):
            if any(source == p or source.startswith(p + "/") for p in declared[entry.get("stack")]):
                continue
            if (key, source) in exempt:
                used.add((key, source))
            else:
                out.append("%s: %s is in no backup. Add it to the container's homelab.backup.paths label, or to "
                           "NOT_BACKED_UP in scripts/check_backup_coverage.py with the reason" % (key, source))
    out += ["NOT_BACKED_UP: %s %s is not an uncovered mount any more, remove it" % e for e in sorted(set(exempt) - used)]
    return out


def main():
    class Loader(yaml.SafeLoader):
        pass
    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    text = (ROOT / "vars" / "definitions" / "generated" / "container_definitions.yaml").read_text()
    containers = yaml.load(text, Loader)["container_definitions"]
    found = problems(containers, NOT_BACKED_UP)
    print("\n".join(found) if found else "backup coverage: %d containers OK" % len(containers))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
