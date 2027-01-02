#!/bin/bash
# update_unraid.sh — pull, hold and update unRAID dockerman containers (Update — Docker [Containers]).
# Run by tasks/update/docker_run.yaml (update_systems.yaml) as root.
#
# Usage: update_unraid.sh <update_delay_days> <container>...
# Results, exit codes and the rules for holding an update back: update_common.sh. Updates go through unRAID's own
# update_container, which removes the container and builds it again from its template. It ends as a success whatever
# happened, so the container itself is looked at afterwards.
#
# UPDATE_CONTAINER_CMD overrides the update_container command (tests).

# shellcheck source=files/docker/update_common.sh
. "${UPDATE_HELPER_DIR:-/tmp}/update_common.sh"

update_cmd="${UPDATE_CONTAINER_CMD:-/usr/bin/php -q /usr/local/emhttp/plugins/dynamix.docker.manager/scripts/update_container}"

update_begin "${1:-0}"
shift
containers="$*"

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
  pull_with_retry "$img" "run" && continue
  local_only "$img" "$img" && continue
  failed_images="$failed_images $img"
  pull_errors[$img]="$pull_error"
done

# 2. Per container: update, or hold (and put the tag back).
exit_code=0
for name in $containers; do
  img=$(docker inspect --format '{{.Config.Image}}' "$name")
  old_full=$(docker inspect --format '{{.Image}}' "$name")
  new_full=$(image_id "$img")
  old_version=$(label_version "$name" "$img")
  reason=""
  held_tag=""
  up_failed=false
  if [ -n "$new_full" ] && [ "$old_full" != "$new_full" ]; then
    reason=$(hold_reason "$img")
    if [ -n "$reason" ]; then
      put_tag_back "$name" "$reason" "$old_full" "$img" || reason="${reason}_retag_failed"
    else
      # shellcheck disable=SC2086
      $update_cmd "$name" >&2
      now_full=$(docker inspect --format '{{.Image}}' "$name" 2>/dev/null)
      now_state=$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null)
      # It ran before (docker_run.yaml lists running ones only), so it must run now, on another image
      case "$now_state" in running|restarting) ;; *) up_failed=true ;; esac
      [ "$now_full" = "$old_full" ] && up_failed=true
      if $up_failed; then
        exit_code=3
        echo "[update] $name was not recreated on the new image (now: ${now_state:-gone})." >&2
      fi
    fi
  fi
  pull_failed=false
  case " $failed_images " in *" $img "*) pull_failed=true ;; esac
  state=$(docker inspect --format '{{.State.Status}}' "$name" 2>/dev/null)
  result "$name" "$img" "$old_full" "$(docker inspect --format '{{.Image}}' "$name" 2>/dev/null)" \
    "$old_version" "$(label_version "$name" "$img")" "$pull_failed" "${pull_errors[$img]:-}" "$up_failed" "$reason" "${state:-gone}" "$held_tag"
done
results_end
exit "$exit_code"
