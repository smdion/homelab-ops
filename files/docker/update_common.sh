#!/bin/bash
# update_common.sh — what an update of a Compose stack (update_stack.sh) and of unRAID containers (update_unraid.sh) have
# in common: when an update is held back, how, and what is reported. The two scripts keep how to pull and to recreate.
# Copied to /tmp beside them by tasks/update/docker_scripts.yaml, and sourced.
#
# Stdout of both scripts: a JSON list, one object per service or container:
#   name, image, old_id, new_id, old_tag, tag, updated, pull_failed, pull_error, up_failed, held, hold_reason, state,
#   held_tag (the version that waits)
# Exit of both: 0 = done, 1 = Docker unreachable, 3 = the results are valid, but something was not recreated.
# Logs go to stderr.
#
# update_delay_days (plan B5, logic review LR-S13): a container whose freshly pulled image is newer than the delay is
# HELD. The pull already moved the tag to the new image, so the tag is put back on the image that runs (docker tag <old
# image id> <ref>); otherwise any later recreate, deploy, template Apply or reboot would start the new image anyway. An
# image whose push age is unknown is held too, never treated as old.

helper_dir="${UPDATE_HELPER_DIR:-/tmp}"
# shellcheck disable=SC1091
. "$helper_dir/get_push_epoch.sh"
# shellcheck disable=SC1091
. "$helper_dir/pull_with_retry.sh"

delay_days=0
threshold_epoch=0

update_begin() {  # <update_delay_days>; ends the script when Docker does not answer
  delay_days="$1"
  if ! docker info >/dev/null 2>&1; then
    echo "[update] Docker daemon not reachable, aborting." >&2
    echo '[]'
    exit 1
  fi
  [ "$delay_days" -gt 0 ] && threshold_epoch=$(date -d "-${delay_days} days" +%s)
  return 0
}

label_version() {  # <container> <image ref>
  local v label
  for label in org.opencontainers.image.version org.label-schema.version version; do
    v=$(docker inspect --format "{{index .Config.Labels \"${label}\"}}" "$1" 2>/dev/null)
    [ -n "$v" ] && [ "$v" != "<no value>" ] && { echo "$v"; return; }
  done
  case "$2" in *:*) echo "${2##*:}" ;; *) echo latest ;; esac
}

image_id() {  # <image ref>: the full id its tag points at now
  docker image inspect --format '{{.Id}}' "$1" 2>/dev/null
}

local_only() {  # <name> <image ref>: a failed pull is no failure when the image never came from a registry
  docker image inspect "$2" 2>/dev/null | grep '"RepoDigests"' | grep -q '\[\]' || return 1
  echo "[update] $1 has no RepoDigests; treating as local-only." >&2
}

hold_reason() {  # <image ref>: why its new image must wait; nothing = it may be used
  local push_epoch
  [ "$delay_days" -gt 0 ] || return 0
  push_epoch=$(get_push_epoch "$1" 2>/dev/null)
  case "$push_epoch" in ''|*[!0-9]*) push_epoch=0 ;; esac
  if [ "$push_epoch" -le 0 ]; then
    echo push_age_unknown
  elif [ "$push_epoch" -gt "$threshold_epoch" ]; then
    echo too_new
  fi
}

held_tag=""   # set by put_tag_back: the version of the image that waits
put_tag_back() {  # <name> <reason> <full id of the image that runs> <image ref>
  # shellcheck disable=SC2034  # the two scripts read it
  held_tag=$(label_version "$(image_id "$4")" "$4")
  if docker tag "$3" "$4" >&2; then
    echo "[update] $1 held ($2): $4 re-tagged to the running image." >&2
  else
    echo "[update] $1 held ($2): re-tagging $4 back FAILED." >&2
    return 1
  fi
}

results_started=false
result() {  # <name> <image> <old full id> <new full id> <old tag> <tag> <pull_failed> <pull_error> <up_failed> <hold_reason> <state> <held_tag>
  local updated=false held=false old_id="${3#sha256:}" new_id="${4#sha256:}"
  [ -n "$old_id" ] && [ -n "$new_id" ] && [ "$old_id" != "$new_id" ] && updated=true
  [ -n "${10}" ] && held=true
  if $results_started; then echo ','; else echo '['; fi
  results_started=true
  printf '{"name":"%s","image":"%s","old_id":"%s","new_id":"%s","old_tag":"%s","tag":"%s","updated":%s,"pull_failed":%s,"pull_error":"%s","up_failed":%s,"held":%s,"hold_reason":"%s","state":"%s","held_tag":"%s"}' \
    "$1" "$2" "${old_id:0:12}" "${new_id:0:12}" "$5" "$6" "$updated" "$7" "$8" "$9" "$held" "${10}" "${11:-unknown}" "${12:-}"
}

results_end() {
  $results_started || echo '['
  echo ']'
}
