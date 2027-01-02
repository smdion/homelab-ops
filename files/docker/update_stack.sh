#!/bin/bash
# update_stack.sh — pull, hold and recreate the services of ONE compose stack (Update — Docker [Containers]).
# Run by tasks/update/docker_stacks.yaml (update_systems.yaml) as root, in the stack directory.
#
# Usage: update_stack.sh <update_delay_days> <service>...
# Results, exit codes and the rules for holding an update back: update_common.sh. A service without a container is left
# out of the results. Recreates use --no-deps, so updating one service never recreates a held dependency.

# shellcheck source=files/docker/update_common.sh
. "${UPDATE_HELPER_DIR:-/tmp}/update_common.sh"

update_begin "${1:-0}"
shift
target_services="$*"

before_file=$(mktemp)
hold_file=$(mktemp)
trap 'rm -f "$before_file" "$hold_file"' EXIT

before() {  # <service> <field: 2 full id, 3 image ref, 4 version>
  grep "^${1}|" "$before_file" | head -n1 | cut -d'|' -f"$2"
}

# 1. What every service runs now.
for svc in $target_services; do
  cid=$(docker compose ps -aq "$svc" 2>/dev/null | head -n1)
  [ -n "$cid" ] || continue
  img=$(docker inspect --format '{{.Config.Image}}' "$cid")
  echo "${svc}|$(docker inspect --format '{{.Image}}' "$cid")|${img}|$(label_version "$cid" "$img")" >> "$before_file"
done

# 2. Pull. A batch failure falls back to one service at a time.
failed_services=""
pull_error=""            # set by pull_with_retry
declare -A pull_errors   # service -> why its pull failed
# shellcheck disable=SC2086
timeout 600 docker compose pull --ignore-buildable $target_services >/dev/null 2>&1
batch_rc=$?
if [ "$batch_rc" -ne 0 ]; then
  echo "[update] Batch pull exited $batch_rc; retrying failed services individually." >&2
  for svc in $target_services; do
    pull_with_retry "$svc" "compose" && continue
    img=$(before "$svc" 3)
    [ -n "$img" ] && local_only "$svc" "$img" && continue
    failed_services="$failed_services $svc"
    pull_errors[$svc]="$pull_error"
  done
fi

# 3. Decide: approve, or hold. Held services get their tag back here, before any recreate.
approved=""
for svc in $target_services; do
  case " $failed_services " in *" $svc "*) continue ;; esac
  old_full=$(before "$svc" 2)
  img=$(before "$svc" 3)
  if [ "$delay_days" -le 0 ]; then
    reason=""
  elif [ -z "$img" ]; then
    reason=no_container                # nothing runs, so its image age is unknown
  elif [ "$old_full" = "$(image_id "$img")" ]; then
    reason=""                          # no new image: up -d is a no-op
  else
    reason=$(hold_reason "$img")
  fi
  if [ -z "$reason" ]; then
    approved="$approved $svc"
    continue
  fi
  held_tag=""
  if [ -n "$img" ] && ! put_tag_back "$svc" "$reason" "$old_full" "$img"; then
    reason="${reason}_retag_failed"
  fi
  echo "${svc}|${reason}|${held_tag}" >> "$hold_file"
done

# 4. Recreate the approved services only (--no-deps: never a held dependency).
up_rc=0
if [ -n "$approved" ]; then
  # shellcheck disable=SC2086
  timeout 300 docker compose up -d --no-deps $approved >&2 || up_rc=$?
  [ "$up_rc" -ne 0 ] && echo "[update] docker compose up exited $up_rc for:$approved" >&2
fi

# 5. Results.
for svc in $target_services; do
  cid=$(docker compose ps -aq "$svc" 2>/dev/null | head -n1)
  [ -n "$cid" ] || continue
  img=$(docker inspect --format '{{.Config.Image}}' "$cid")
  pull_failed=false
  case " $failed_services " in *" $svc "*) pull_failed=true ;; esac
  up_failed=false
  if [ "$up_rc" -ne 0 ]; then
    case " $approved " in *" $svc "*) up_failed=true ;; esac
  fi
  result "$svc" "$img" "$(before "$svc" 2)" "$(docker inspect --format '{{.Image}}' "$cid")" \
    "$(before "$svc" 4)" "$(label_version "$cid" "$img")" "$pull_failed" "${pull_errors[$svc]:-}" "$up_failed" \
    "$(grep "^${svc}|" "$hold_file" | head -n1 | cut -d'|' -f2)" \
    "$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null)" \
    "$(grep "^${svc}|" "$hold_file" | head -n1 | cut -d'|' -f3)"
done
results_end
[ "$up_rc" -eq 0 ] || exit 3
