#!/usr/bin/env bash
# The checks of .github/workflows/checks.yml, one function each, so CI and a run before pushing are the same commands.
#
#   scripts/ci.sh <step> ...         run the steps here, one after the other (CI does this)
#   scripts/ci.sh local [step ...]   run them side by side in a scratch copy of the working tree (`make check`)
#
# The steps need vars/secrets.yaml readable, so CI copies the committed example over the encrypted file. `local` does
# that in the copy only: the working tree and its vault file are never touched. The copy holds what git knows or would
# add, so uncommitted work is checked too.
# Environment: JOBS (test workers; CI uses every core, `local` 4), KEEP=1 (keep the logs of a run that passed),
# TESTS_PART=2/3 (only the second of three parts of the tests; CI runs the parts side by side).
set -uo pipefail

STEPS=(ruff tests shell inventory repo syntax lint)

step_ruff() { ruff check ${GITHUB_ACTIONS:+--output-format=github}; }

# worksteal evens out the few slow playbook tests; tests/ci_parts.py keeps the part TESTS_PART names
step_tests() {
  PYTHONPATH="tests${PYTHONPATH:+:$PYTHONPATH}" python3 -m pytest tests/ -q -p no:cacheprovider -p ci_parts \
    -n "${JOBS:-auto}" --dist worksteal --durations=15
}

step_shell() {
  local rc=0
  shellcheck --version
  git ls-files -z 'scripts/*.sh' 'files/*.sh' 'roles/*/files/*.sh' | xargs -0 shellcheck || rc=1
  # no extension, and a with-contenv shebang shellcheck does not know
  git ls-files -z 'stacks/dev/custom-cont-init.d/*' 'stacks/dev/custom-services.d/*' | xargs -0 shellcheck -s bash || rc=1
  return $rc
}

step_inventory() { ansible-inventory -i inventory.yaml --graph; }

step_repo() {
  local rc=0 script
  for script in scripts/check_*.py; do
    echo "== $script"
    python3 "$script" || rc=1
  done
  return $rc
}

# Top-level playbooks only. Task files reached through include_tasks (and roles/) are parsed by check_task_parse.py in
# the repo step (remediation #2).
step_syntax() {
  local rc=0 playbook out
  for playbook in *.yaml; do
    case "$playbook" in inventory.yaml|*.example.yaml|galaxy-requirements.yaml) continue ;; esac   # not playbooks
    out=$(ansible-playbook --syntax-check -i inventory.yaml "$playbook" \
          -e hosts_variable=ubuntu -e pve_host=sentinel -e restore_target=core -e app=mariadb 2>&1) \
      || { echo "FAIL $playbook"; echo "$out"; rc=1; }
  done
  return $rc
}

# ansible-lint syntax-checks without -i, and ansible.cfg fails a run that has no inventory (unparsed_is_failed)
step_lint() { ANSIBLE_INVENTORY=inventory.yaml ansible-lint --offline; }

known() {
  local step
  for step in "$@"; do
    [[ " ${STEPS[*]} " == *" $step "* ]] || { echo "unknown step '$step' (known: ${STEPS[*]})" >&2; return 1; }
  done
}

run_local() {
  local repo work step rc=0
  local -A pids=()
  repo=$(git rev-parse --show-toplevel) || return 1
  [ -d "$repo/.venv/bin" ] && PATH="$repo/.venv/bin:$PATH"   # `make venv`
  work=$(mktemp -d "${TMPDIR:-/tmp}/ci-check.XXXXXX") || return 1
  # shellcheck disable=SC2064  # the path is fixed now
  trap "rm -rf '$work/tree'" EXIT
  # A clone, because the vault check reads HEAD; then the working tree's files over it.
  git clone -q --shared --no-checkout "$repo" "$work/tree" || return 1
  (cd "$repo" && git ls-files -co --exclude-standard -z | while IFS= read -r -d '' f; do
     if [ -e "$f" ] || [ -L "$f" ]; then printf '%s\0' "$f"; fi
   done | tar --null -T - -cf -) | tar -xf - -C "$work/tree" || return 1
  cd "$work/tree" || return 1
  git add -A || return 1
  cp vars/secrets.yaml.example vars/secrets.yaml

  export JOBS="${JOBS:-4}" NO_COLOR=1
  for step in "$@"; do
    ( SECONDS=0
      if "step_$step" >"$work/$step.log" 2>&1; then echo "ok    $step (${SECONDS}s)"
      else echo "FAIL  $step (${SECONDS}s)"; exit 1; fi ) &
    pids[$step]=$!
  done
  for step in "$@"; do
    wait "${pids[$step]}" || { rc=1; printf '\n== %s\n' "$step"; tail -n 60 "$work/$step.log"; }
  done
  if [ $rc -ne 0 ] || [ -n "${KEEP:-}" ]; then echo; echo "full logs: $work/*.log"; else rm -rf "$work"; fi
  return $rc
}

main() {
  local step rc=0
  if [ "${1:-}" = local ]; then
    shift
    [ $# -gt 0 ] || set -- "${STEPS[@]}"
    known "$@" || return 2
    run_local "$@"
    return
  fi
  [ $# -gt 0 ] || { echo "usage: scripts/ci.sh [local] <step> ... (steps: ${STEPS[*]})" >&2; return 2; }
  known "$@" || return 2
  for step in "$@"; do "step_$step" || rc=1; done
  return $rc
}

main "$@"
