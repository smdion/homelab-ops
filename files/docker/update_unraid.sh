#!/bin/bash
# update_unraid.sh — pull, hold and update unRAID dockerman containers (Update — Docker Run [Containers]).
# Run by tasks/update/docker_run.yaml (update_systems.yaml) as root.
#
# Usage: update_unraid.sh <update_delay_days> <container>...
# Stdout: a JSON list, one object per container:
#   name, image, old_id, new_id, old_tag, tag, updated, pull_failed, pull_error, held, hold_reason
# Exit:   0 = done, 1 = Docker unreachable. Logs go to stderr.
#
# update_delay_days (plan B5, logic review LR-S13): a container whose freshly pulled image is newer than the delay is
# HELD, and its tag is put back on the image it runs (docker tag <old image id> <ref>), so an unRAID template Apply,
# a reboot or the next update does not start the new image early. An unknown push age holds, never counts as old.
# Updates go through unRAID own update_container (rebuilds the container from its template).
#
# Helpers (copied to /tmp by tasks/update/docker_scripts.yaml): get_push_epoch.sh, pull_with_retry.sh.
# UPDATE_HELPER_DIR overrides that directory and UPDATE_CONTAINER_CMD the update_container command (tests).

helper_dir="${UPDATE_HELPER_DIR:-/tmp}"
update_cmd="${UPDATE_CONTAINER_CMD:-/usr/bin/php -q /usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container}"
# shellcheck disable=SC1091
[ -f "$helper_dir/get_push_epoch.sh" ] && . "$helper_dir/get_push_epoch.sh"
# shellcheck disable=SC1091
[ -f "$helper_dir/pull_with_retry.sh" ] && . "$helper_dir/pull_with_retry.sh"

delay_days="${1:-0}"
shift
containers="$*"

if ! docker info >/dev/null 2>&1; then
  echo "[update] Docker daemon not reachable, aborting." >&2
  echo '[]'
  exit 1
fi

threshold_epoch=0
if [ "$delay_days" -gt 0 ]; then
  threshold_epoch=$(date -d "-${delay_days} days" +%s)
fi

label_version() {  # <container> <image ref>
  local v label
  for label in org.opencontainers.image.version org.label-schema.version version; do
    v=$(docker inspect --format "{{index .Config.Labels \"${label}\"}}" "$1" 2>/dev/null)
    [ -n "$v" ] && [ "$v" != "<no value>" ] && { echo "$v"; return; }
  done
  case "$2" in *:*) echo "${2##*:}" ;; *) echo latest ;; esac
}

# 1. Pull every image once.
failed_images=""
pull_error=""            # set by pull_with_retry
declare -A pull_errors   # image ref -> why its pull failed
images=""
for name in $containers; do
  images="$images $(docker inspect --format '{{.Config.Image}}' "$name")"
done
# shellcheck disable=SC2086  # word splitting on purpose: one image ref per word
for img in $(printf '%s\n' $images | sort -u); do
  [ -z "$img" ] && continue
  if ! pull_with_retry "$img" "run"; then
    # Only a failure if the image came from a registry (RepoDigests not empty); empty means local-only.
    if docker image inspect "$img" 2>/dev/null | grep '"RepoDigests"' | grep -q '\[\]'; then
      echo "[update] $img has no RepoDigests; treating as local-only." >&2
    else
      failed_images="$failed_images $img"
      pull_errors[$img]="$pull_error"
    fi
  fi
done

# 2. Per container: update, or hold (and put the tag back).
echo '['
first=true
for name in $containers; do
  img=$(docker inspect --format '{{.Config.Image}}' "$name")
  old_full=$(docker inspect --format '{{.Image}}' "$name")
  old_id=$(printf '%s' "$old_full" | cut -c8-19)
  new_full=$(docker image inspect --format '{{.Id}}' "$img" 2>/dev/null)
  new_id="$old_id"
  old_version=$(label_version "$name" "$img")
  updated=false
  held=false
  hold_reason=""
  if [ -n "$new_full" ] && [ "$old_full" != "$new_full" ]; then
    apply_update=true
    if [ "$delay_days" -gt 0 ]; then
      push_epoch=$(get_push_epoch "$img" 2>/dev/null)
      case "$push_epoch" in ''|*[!0-9]*) push_epoch=0 ;; esac
      if [ "$push_epoch" -le 0 ]; then
        apply_update=false; hold_reason=push_age_unknown
      elif [ "$push_epoch" -gt "$threshold_epoch" ]; then
        apply_update=false; hold_reason=too_new
      fi
    fi
    if $apply_update; then
      # shellcheck disable=SC2086
      if $update_cmd "$name" >&2; then
        new_id=$(docker inspect --format '{{.Image}}' "$name" | cut -c8-19)
        updated=true
      fi
    else
      held=true
      if docker tag "$old_full" "$img" >&2; then
        echo "[update] $name held ($hold_reason): $img re-tagged to the running image." >&2
      else
        echo "[update] $name held ($hold_reason): re-tagging $img back FAILED." >&2
        hold_reason="${hold_reason}_retag_failed"
      fi
    fi
  fi
  version=$(label_version "$name" "$img")
  pull_failed=false
  case " $failed_images " in *" $img "*) pull_failed=true ;; esac
  $first || echo ','
  first=false
  printf '{"name":"%s","image":"%s","old_id":"%s","new_id":"%s","old_tag":"%s","tag":"%s","updated":%s,"pull_failed":%s,"pull_error":"%s","held":%s,"hold_reason":"%s"}' \
    "$name" "$img" "$old_id" "$new_id" "$old_version" "$version" "$updated" "$pull_failed" "${pull_errors[$img]:-}" "$held" "$hold_reason"
done
echo ']'
