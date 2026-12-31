#!/bin/sh
# Restart keepalived on this Proxmox node and check this node, not only the VIP: the VIP also answers while any other
# node holds it, so a ping alone passes on every broken node but the last one.
# Run by roles/vip/tasks/pve_restart_node.yaml.
#
# Healthy = the same good state three times in a row, 2 s apart, read from keepalived's own log since this start:
#   MASTER   and this node has the VIP
#   BACKUP   and the VIP answers (another node has it)
# FAULT (its interface is down or does not exist), no state at all, or keepalived not running: not healthy.
#
# Usage: keepalived_restart_check.sh <vip> <seconds to wait>
set -u
vip="${1:?usage: keepalived_restart_check.sh <vip> <seconds>}"
tries=$(( ${2:?usage: keepalived_restart_check.sh <vip> <seconds>} / 2 ))

systemctl restart keepalived || { echo "keepalived did not restart" >&2; exit 1; }

good=0
last=""
state=none
ok=no
i=0
while [ "$i" -lt "$tries" ]; do
  sleep 2
  i=$((i + 1))
  state=none
  if systemctl is-active --quiet keepalived; then
    start=$(systemctl show -p InvocationID --value keepalived)
    state=$(journalctl "_SYSTEMD_INVOCATION_ID=$start" -o cat --no-pager 2>/dev/null \
      | sed -n 's/.*Entering \([A-Z]*\) STATE.*/\1/p' | tail -n 1)
  fi
  ok=no
  case "$state" in
    MASTER) ip -o addr show | grep -qF " $vip/" && ok=yes ;;
    BACKUP) ping -c 1 -W 1 "$vip" >/dev/null 2>&1 && ok=yes ;;
  esac
  [ "$ok" = yes ] && [ "$state" = "$last" ] || good=0
  [ "$ok" = yes ] && good=$((good + 1))
  last=$state
  if [ "$good" -ge 3 ]; then
    echo "keepalived is $state and the VIP $vip is in place"
    exit 0
  fi
done
echo "keepalived is not healthy after ${2} s: state ${state:-none}, VIP $vip $([ "$ok" = yes ] && echo 'in place, not stable yet' || echo 'not in place')" >&2
exit 1
