#!/usr/bin/env bash
# Scan one address's SSH host keys one key type at a time: the one implementation used by tasks/host/known_hosts.yaml,
# tasks/vm/post_build.yaml and build_pve.yaml (ansible.builtin.script).
#
# Usage: ssh_keyscan.sh <address> [timeout_seconds] [tries]
#
# Why one type at a time: a single ssh-keyscan opens one connection per key type it tries (sk-* included) per name, at
# once. Three names came to ~15 simultaneous connections, past sshd's MaxStartups (10:30:100), so every target came
# back partial (2026-12-09, 0/19 synced) and the controller's own SSH to the target was dropped too.
#
# Output, per key type (rsa, ecdsa, ed25519):
#   "# <addr>:22 SSH-2.0-..."   banner: the target answered for this type
#   "<addr> <type> <key>"       the key, when the target offers that type (banner without key = not offered)
#   "#DROPPED <type>"           no banner after <tries>: the connection failed (partial result)
# A target that never answers stops after the first type (one #DROPPED line) instead of spending every retry.
# Always exits 0; callers read the output.
set -u
addr="${1:?usage: ssh_keyscan.sh <address> [timeout] [tries]}"
timeout="${2:-5}"
tries="${3:-2}"
answered=""
for t in rsa ecdsa ed25519; do
  out=""
  for _ in $(seq 1 "$tries"); do
    # the banner comes on stderr; keep only banner lines and key lines (they start with the address)
    out=$(ssh-keyscan -T "$timeout" -t "$t" "$addr" 2>&1 | grep -E "^# |^${addr} " || true)
    if printf '%s\n' "$out" | grep -q '^# '; then break; fi
    sleep 2
  done
  if printf '%s\n' "$out" | grep -q '^# '; then
    printf '%s\n' "$out"
    answered=1
  else
    echo "#DROPPED $t"
    [ -z "$answered" ] && break
  fi
done
exit 0
