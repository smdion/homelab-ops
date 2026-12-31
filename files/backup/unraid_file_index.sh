#!/bin/bash
# unraid_file_index.sh — list every file on the shares of an unRAID server, once a month (tasks/backup/unraid_file_index.yaml).
#
# Usage: unraid_file_index.sh <list file>    a backup name: .../<host>_inventory_file_index_<stamp>.txt.gz
# Stdout: "<n> files listed", or "this month has a list" when one exists already. Keeps the newest 3 lists.
# Exit:   1 = the list came out empty; an earlier list stays as it is.
#
# UNRAID_SHARES overrides /mnt/user (tests).
set -eo pipefail
umask 077

index="$1"
shares="${UNRAID_SHARES:-/mnt/user}"
prefix="${index%_????-??-??_??????.txt.gz}"
stamp="${index#"$prefix"_}"

if compgen -G "${prefix}_${stamp:0:7}-*.txt.gz" >/dev/null; then
  echo "this month has a list"
  exit 0
fi

mkdir -p "$(dirname "$index")"
partial="$index.partial"
trap 'rm -f "$partial"' EXIT
# A file that disappears while find runs is no failure; an empty list is
for share in "$shares"/*/; do find "$share" 2>/dev/null || true; done | sort | gzip > "$partial"
count=$(zcat "$partial" | wc -l)
if [ "$count" -eq 0 ]; then
  echo "no file found under $shares" >&2
  exit 1
fi
mv -f "$partial" "$index"
chown --reference="$shares" "$(dirname "$index")" "$index"
compgen -G "${prefix}_????-??-??_??????.txt.gz" | sort | head -n -3 | while IFS= read -r old; do rm -f -- "$old"; done
echo "$count files listed"
