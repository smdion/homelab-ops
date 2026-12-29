#!/bin/sh
# pull_with_retry — pulls a Docker image or Compose service with retries and backoff.
# Non-retryable errors (manifest unknown, unauthorized, etc.) short-circuit immediately.
#
# Usage: source this file, then call:
#   pull_with_retry <target> <mode>
#     target: image name (mode=run) or service name (mode=compose)
#     mode:   "run" uses docker pull; "compose" uses docker compose pull
# Returns: 0 on success, 1 on final failure
# Sets:    pull_error, on failure: the last line Docker printed, cut to 200 characters and safe inside a JSON string

pull_with_retry() {
  _pwr_target="$1"
  _pwr_cmd="$2"
  _pwr_attempt=0
  _pwr_max=3
  _pwr_backoffs="30 60 90"
  while [ "$_pwr_attempt" -lt "$_pwr_max" ]; do
    _pwr_attempt=$((_pwr_attempt + 1))
    if [ "$_pwr_cmd" = "compose" ]; then
      _pwr_out=$(timeout 300 docker compose pull --ignore-buildable "$_pwr_target" 2>&1)
    else
      _pwr_out=$(timeout 300 docker pull "$_pwr_target" 2>&1)
    fi
    _pwr_rc=$?
    printf '%s\n' "$_pwr_out" >&2
    [ "$_pwr_rc" -eq 0 ] && return 0
    pull_error=$(printf '%s\n' "$_pwr_out" | grep -v '^[[:space:]]*$' | tail -n 1 | tr '"\134' "'/" | LC_ALL=C tr -cd ' -~' | cut -c1-200)
    [ "$_pwr_rc" -eq 124 ] && pull_error="timed out after 300 seconds"
    # shellcheck disable=SC2034  # read by the scripts that source this file
    pull_error="${pull_error:-exit code $_pwr_rc}"
    case "$_pwr_out" in
      *"manifest unknown"*|*"unauthorized"*|*"denied"*|*"not found"*|*"does not exist"*)
        echo "[pull_with_retry] Non-retryable error for '$_pwr_target', aborting." >&2
        return 1 ;;
    esac
    if [ "$_pwr_attempt" -lt "$_pwr_max" ]; then
      _pwr_delay=$(echo "$_pwr_backoffs" | cut -d' ' -f"$_pwr_attempt")
      echo "[pull_with_retry] Attempt $_pwr_attempt/$_pwr_max failed for '$_pwr_target', retrying in ${_pwr_delay}s..." >&2
      sleep "$_pwr_delay"
    fi
  done
  echo "[pull_with_retry] All $_pwr_max attempts failed for '$_pwr_target'." >&2
  return 1
}
