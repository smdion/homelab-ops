#!/bin/bash
# Stub tar for tests/tasks/test_backup_restore_tasks.py: runs the real tar ($REAL_TAR), but an extraction into -C <dir>
# lands in $FAKE_ROOT<dir> instead, and <dir> is logged to $TAR_LOG. Listing and creating are passed through.
# TAR_PASSTHROUGH=1 disables the redirection. TAR_DISK_FULL=1 makes an extraction fail after it wrote its files.
args=()
extract=0
for a in "$@"; do
  case "$a" in -x*|-*x*f|--extract) extract=1 ;; esac
done
while [ $# -gt 0 ]; do
  if [ "$1" = "-C" ] && [ "$extract" = 1 ] && [ -z "$TAR_PASSTHROUGH" ]; then
    echo "$2" >> "$TAR_LOG"
    mkdir -p "$FAKE_ROOT$2"
    args+=("-C" "$FAKE_ROOT$2")
    shift 2
    continue
  fi
  args+=("$1")
  shift
done
if [ -n "$TAR_DISK_FULL" ] && [ "$extract" = 1 ]; then
  "$REAL_TAR" "${args[@]}"
  echo "tar: Cannot write: No space left on device" >&2
  exit 2
fi
exec "$REAL_TAR" "${args[@]}"
