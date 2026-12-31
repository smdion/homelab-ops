#!/bin/bash
# Put folders (or files) from a backup archive in place of the live ones, so that it can be undone (roadmap B4).
# Called by tasks/restore/restore_tree.yaml, as root, with everything that uses the folders stopped.
#
#   restore_tree.sh restore <id> <archive> <path>...   unpack beside the live data, then swap
#   restore_tree.sh undo    <id> <path>...             put the previous data back
#   restore_tree.sh finish  <id> <path>...             delete the previous data
#
# <id> names one restore. <path> is absolute, as it is in the archive (made with tar -C /, so without the first slash).
#
# Nothing is unpacked over live data. Beside each path, on the same disk, is a folder .restore-<id> with
#   new/       what was unpacked; empty after the swap
#   old/       the previous data, until undo or finish
#   swapped    one line per path, written before it is touched: "had <name>" or "none <name>" (nothing was there before).
#              undo touches only what is listed, so a wrong or repeated undo changes nothing.
# A restore that fails, in the archive or in the swap, puts every path back itself and exits 1.
#
# Prints "only in the previous data: <path>" for what the backup does not have: a backup leaves some folders out on
# purpose (homelab.backup.exclude: caches, logs, Mosquitto's stored messages), and finish deletes them.
set -euo pipefail

die() { echo "restore_tree: $*" >&2; exit 1; }

[ $# -ge 3 ] || die "usage: restore <id> <archive> <path>... | undo <id> <path>... | finish <id> <path>..."
action=$1 id=$2
shift 2
[[ $id =~ ^[A-Za-z0-9_-]+$ ]] || die "not an id: $id"
archive=''
if [ "$action" = restore ]; then
  archive=$1
  shift
  [ $# -ge 1 ] || die "no path to restore"
  [ -f "$archive" ] || die "no such archive: $archive"
fi

# A path inside another one comes with it. Nothing near the top of the file system: /opt, /mnt/user/appdata and the
# like are whole hosts, not one app.
paths=()
while IFS= read -r p; do
  [[ $p == /* && $p != *//* && ! $p =~ (^|/)\.\.?(/|$) ]] || die "not an absolute path: $p"
  slashes=${p//[!\/]/}
  need=2
  [[ $p != /mnt/* ]] || need=4
  [ ${#slashes} -ge $need ] || die "too much to replace at once: $p"
  for q in "${paths[@]}"; do
    [[ $p != "$q" && $p != "$q"/* ]] || continue 2
  done
  paths+=("$p")
done < <(printf '%s\n' "$@" | sed 's|/*$||' | LC_ALL=C sort)

beside() { echo "$(dirname "$1")/.restore-$id"; }
exists() { [ -e "$1" ] || [ -L "$1" ]; }

undo() {
  local p b name i
  for ((i = ${#paths[@]} - 1; i >= 0; i--)); do
    p=${paths[$i]} b=$(beside "${paths[$i]}") name=$(basename "${paths[$i]}")
    if [ -f "$b/swapped" ]; then
      if exists "$b/old/$name"; then
        rm -rf -- "$p"
        mv -T -- "$b/old/$name" "$p"
        echo "put back: $p"
      elif grep -qxF "none $name" "$b/swapped" && exists "$p"; then
        rm -rf -- "$p"
        echo "removed, it was not there before: $p"
      fi
    fi
  done
  for p in "${paths[@]}"; do rm -rf -- "$(beside "$p")"; done
}

# Files and folders of $1 that $2 does not have; of a folder that is missing as a whole only the folder
only_in() {
  [ -d "$1" ] && [ -d "$2" ] || return 0
  LC_ALL=C comm -23 <(cd "$1" && find . -mindepth 1 | LC_ALL=C sort) <(cd "$2" && find . -mindepth 1 | LC_ALL=C sort) |
    awk '{ parent = $0; sub(/\/[^\/]*$/, "", parent); if (!(parent in gone)) print substr($0, 3); gone[$0] }'
}

case "$action" in
  restore)
    for p in "${paths[@]}"; do ! exists "$(beside "$p")" || die "$(beside "$p") exists: this restore ran before"; done
    trap 'trap - ERR INT TERM HUP; echo "restore_tree: failed, putting the previous data back" >&2; undo; exit 1' \
      ERR INT TERM HUP
    gz=$(command -v pigz || command -v gzip)
    for p in "${paths[@]}"; do
      b=$(beside "$p")
      mkdir -p -- "$(dirname "$p")"
      [ -d "$b" ] || mkdir -m 0700 -- "$b"
      mkdir -p -- "$b/new" "$b/old"
      tar -I "$gz" -xf "$archive" -C "$b/new" -- "${p#/}"
      exists "$b/new$p"
    done
    for p in "${paths[@]}"; do
      b=$(beside "$p") name=$(basename "$p")
      if exists "$p"; then
        echo "had $name" >> "$b/swapped"
        mv -T -- "$p" "$b/old/$name"
      else
        echo "none $name" >> "$b/swapped"
      fi
      mv -T -- "$b/new$p" "$p"
      echo "restored: $p"
    done
    trap - ERR INT TERM HUP
    # The data is in place: what follows only tidies and reports, and must not make the restore a failure
    for p in "${paths[@]}"; do
      b=$(beside "$p")
      rm -rf -- "$b/new" || true
      only_in "$b/old/$(basename "$p")" "$p" | sed "s|^|only in the previous data: $p/|" || true
    done
    ;;
  undo) undo ;;
  finish) for p in "${paths[@]}"; do rm -rf -- "$(beside "$p")"; done ;;
  *) die "unknown action: $action" ;;
esac
