#!/bin/bash
# update_stack.sh — pull, hold and recreate the services of ONE compose stack (Update — Docker [Containers]).
# Run by tasks/update/docker_stacks.yaml (update_systems.yaml) as root, in the stack directory.
#
# Usage: update_stack.sh <update_delay_days> <service>...
# Stdout: a JSON list, one object per service that has a container:
#   name, image, old_id, new_id, old_tag, tag, updated, pull_failed, pull_error, up_failed, held, hold_reason, state
# Exit:   0 = done, 3 = results valid but `docker compose up` failed, 1 = Docker unreachable.
# Logs go to stderr.
#
# update_delay_days (plan B5, logic review LR-S13): a service whose freshly pulled image is newer than the delay is
# HELD. `docker compose pull` already moved the tag to the new image, so a held service has its tag put back on the
# image it runs (docker tag <old image id> <ref>); otherwise any later recreate, a dependency recreate or the next
# deploy would start the new image anyway. An image whose push age is unknown is held too, never treated as old.
# Recreates use --no-deps, so updating one service never recreates a held dependency.
#
# Helpers (copied to /tmp by tasks/update/docker_scripts.yaml): get_push_epoch.sh, pull_with_retry.sh.
# UPDATE_HELPER_DIR overrides that directory (tests).

helper_dir="${UPDATE_HELPER_DIR:-/tmp}"
# shellcheck disable=SC1091
[ -f "$helper_dir/get_push_epoch.sh" ] && . "$helper_dir/get_push_epoch.sh"
# shellcheck disable=SC1091
[ -f "$helper_dir/pull_with_retry.sh" ] && . "$helper_dir/pull_with_retry.sh"

delay_days="${1:-0}"
shift
target_services="$*"

if ! docker info >/dev/null 2>&1; then
  echo "[update] Docker daemon not reachable, aborting." >&2
  echo '[]'
  exit 1
fi

before_file=$(mktemp)
hold_file=$(mktemp)
trap 'rm -f "$before_file" "$hold_file"' EXIT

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

before() {  # <service> <field: 2 short id, 3 full id, 4 image ref, 5 version>
  grep "^${1}|" "$before_file" | head -n1 | cut -d'|' -f"$2"
}

# 1. What every service runs now.
for svc in $target_services; do
  cid=$(docker compose ps -aq "$svc" 2>/dev/null | head -n1)
  [ -n "$cid" ] || continue
  full=$(docker inspect --format '{{.Image}}' "$cid")
  img=$(docker inspect --format '{{.Config.Image}}' "$cid")
  echo "${svc}|$(printf '%s' "$full" | cut -c8-19)|${full}|${img}|$(label_version "$cid" "$img")" >> "$before_file"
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
    if ! pull_with_retry "$svc" "compose"; then
      # Only a failure if the image came from a registry (RepoDigests not empty); empty means local-only.
      img=$(before "$svc" 4)
      if [ -n "$img" ] && docker image inspect "$img" 2>/dev/null | grep '"RepoDigests"' | grep -q '\[\]'; then
        echo "[update] $svc has no RepoDigests; treating as local-only." >&2
      else
        failed_services="$failed_services $svc"
        pull_errors[$svc]="$pull_error"
      fi
    fi
  done
fi

# 3. Decide: approve, or hold (too new, or push age unknown).
approved=""
for svc in $target_services; do
  case " $failed_services " in *" $svc "*) continue ;; esac
  if [ "$delay_days" -le 0 ]; then
    approved="$approved $svc"
    continue
  fi
  old_full=$(before "$svc" 3)
  img=$(before "$svc" 4)
  if [ -z "$img" ]; then
    echo "${svc}|no_container" >> "$hold_file"     # nothing runs, so its image age is unknown: hold
    continue
  fi
  new_full=$(docker image inspect --format '{{.Id}}' "$img" 2>/dev/null)
  if [ "$old_full" = "$new_full" ]; then
    approved="$approved $svc"                        # no new image: up -d is a no-op
    continue
  fi
  push_epoch=$(get_push_epoch "$img" 2>/dev/null)
  case "$push_epoch" in ''|*[!0-9]*) push_epoch=0 ;; esac
  if [ "$push_epoch" -le 0 ]; then
    echo "${svc}|push_age_unknown" >> "$hold_file"
  elif [ "$push_epoch" -gt "$threshold_epoch" ]; then
    echo "${svc}|too_new" >> "$hold_file"
  else
    approved="$approved $svc"
  fi
done

# 4. Held services: put their tag back on the image they run, before any recreate.
retag_failed=""
while IFS='|' read -r svc reason; do
  [ -n "$svc" ] || continue
  old_full=$(before "$svc" 3)
  img=$(before "$svc" 4)
  if [ -z "$old_full" ] || [ -z "$img" ]; then continue; fi
  cur=$(docker image inspect --format '{{.Id}}' "$img" 2>/dev/null)
  [ "$cur" = "$old_full" ] && continue
  if docker tag "$old_full" "$img" >&2; then
    echo "[update] $svc held ($reason): $img re-tagged to the running image." >&2
  else
    echo "[update] $svc held ($reason): re-tagging $img back FAILED." >&2
    retag_failed="$retag_failed $svc"
  fi
done < "$hold_file"

# 5. Recreate the approved services only (--no-deps: never a held dependency).
up_rc=0
if [ -n "$approved" ]; then
  # shellcheck disable=SC2086
  timeout 300 docker compose up -d --no-deps $approved >&2 || up_rc=$?
  [ "$up_rc" -ne 0 ] && echo "[update] docker compose up exited $up_rc for:$approved" >&2
fi

# 6. Results.
echo '['
first=true
for svc in $target_services; do
  cid=$(docker compose ps -aq "$svc" 2>/dev/null | head -n1)
  [ -n "$cid" ] || continue
  img=$(docker inspect --format '{{.Config.Image}}' "$cid")
  new_id=$(docker inspect --format '{{.Image}}' "$cid" | cut -c8-19)
  state=$(docker inspect --format '{{.State.Status}}' "$cid" 2>/dev/null)
  old_id=$(before "$svc" 2)
  version=$(label_version "$cid" "$img")
  updated=false
  [ -n "$old_id" ] && [ "$old_id" != "$new_id" ] && updated=true
  pull_failed=false
  case " $failed_services " in *" $svc "*) pull_failed=true ;; esac
  up_failed=false
  if [ "$up_rc" -ne 0 ]; then
    case " $approved " in *" $svc "*) up_failed=true ;; esac
  fi
  held=false
  hold_reason=$(grep "^${svc}|" "$hold_file" | head -n1 | cut -d'|' -f2)
  [ -n "$hold_reason" ] && held=true
  case " $retag_failed " in *" $svc "*) hold_reason="${hold_reason}_retag_failed" ;; esac
  $first || echo ','
  first=false
  printf '{"name":"%s","image":"%s","old_id":"%s","new_id":"%s","old_tag":"%s","tag":"%s","updated":%s,"pull_failed":%s,"pull_error":"%s","up_failed":%s,"held":%s,"hold_reason":"%s","state":"%s"}' \
    "$svc" "$img" "$old_id" "$new_id" "$(before "$svc" 5)" "$version" "$updated" "$pull_failed" "${pull_errors[$svc]:-}" "$up_failed" "$held" \
    "$hold_reason" "${state:-unknown}"
done
echo ']'
# rc 3 = the results above are valid but docker compose up failed (judged by the caller after the results are kept)
[ "$up_rc" -eq 0 ] || exit 3
