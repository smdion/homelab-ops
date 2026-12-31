#!/bin/bash
# unraid_switch.sh — stop or start containers of an unRAID server through unRAID's own Docker client, and check that it
# happened. That client returns an error as text and goes on: a container that did not come back was never noticed.
# Run by tasks/docker/docker_stop.yaml and docker_start.yaml as root.
#
# Usage: unraid_switch.sh stop|start <container>...
# Exit:  0 = all are as asked, 1 = some are not (stderr names them, with unRAID's reason), 2 = Docker does not answer
# UNRAID_PHP_CMD overrides the php command (tests).

action="$1"
shift

# shellcheck disable=SC2016  # PHP variables
answers=$(${UNRAID_PHP_CMD:-/usr/bin/php} -q -r '
require_once "/usr/local/emhttp/plugins/dynamix.docker.manager/include/DockerClient.php";
$c = new DockerClient();
foreach (array_slice($argv, 2) as $name) {
  $answer = $argv[1] == "stop" ? $c->stopContainer($name) : $c->startContainer($name);
  if ($answer !== true) echo "$name: $answer\n";
}
' "$action" "$@")

running=$(docker ps --format '{{.Names}}') || exit 2
wrong=""
for name in "$@"; do
  if printf '%s\n' "$running" | grep -qxF -- "$name"; then now=start; else now=stop; fi
  [ "$now" = "$action" ] && continue
  reason=$(printf '%s\n' "$answers" | grep -F -- "$name: " | head -n1)
  wrong="$wrong${wrong:+, }${reason:-$name: no reason given}"
done
[ -z "$wrong" ] && exit 0
if [ "$action" = stop ]; then echo "still running: $wrong" >&2; else echo "not running: $wrong" >&2; fi
exit 1
