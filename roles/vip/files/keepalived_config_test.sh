#!/bin/sh
# keepalived config test for Ansible validate: (plan B4, LR-S10). Installed as /usr/local/sbin/keepalived-config-test
# by the vip role (roles/vip/tasks/pve.yaml and roles/vip/tasks/docker.yaml), and used as
#   validate: /usr/local/sbin/keepalived-config-test %s
# so a broken rendered keepalived.conf never replaces the live one and keepalived is never restarted onto it.
#
# keepalived -t exits 5 for warnings as well as for errors (seen on 2.2.8 and 2.3.3), and today two harmless warnings
# are in the live configs: the VRRP auth_pass is longer than 8 characters (keepalived uses the first 8), and the
# Docker template sets preempt_delay with state MASTER. Exit 5 passes only when every line is one of those known
# warnings; anything else, or any other non-zero exit, fails and is printed. Never prints the config itself.
#
# Usage: keepalived-config-test <config file>        (KEEPALIVED_BIN overrides /usr/sbin/keepalived, for tests)
set -u
config="${1:?usage: keepalived-config-test <config file>}"
keepalived="${KEEPALIVED_BIN:-/usr/sbin/keepalived}"

out=$("$keepalived" -t -f "$config" 2>&1)
rc=$?
[ "$rc" -eq 0 ] && exit 0

if [ "$rc" -ne 5 ]; then
  printf '%s\n' "$out" >&2
  echo "keepalived config test failed (exit $rc)" >&2
  exit 1
fi

unknown=$(printf '%s\n' "$out" \
  | grep -v -E 'Truncating auth_pass to 8 characters|Warning - preempt delay will not work with initial state MASTER' \
  | grep -v -E '^[[:space:]]*$')
if [ -n "$unknown" ]; then
  printf '%s\n' "$unknown" >&2
  echo "keepalived config test: findings beyond the known warnings" >&2
  exit 1
fi
exit 0
