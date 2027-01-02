#!/usr/bin/env bash
# Run dr_rebuild.yaml for multiple roles sequentially.
# Each role completes the full provision -> bootstrap -> restore pipeline before
# the next role starts, respecting NFS dependencies (core/apps before dev).
#
# !! PRODUCTION WARNING: this REUSES AND RESTORES OVER THE PRODUCTION VMs. Use it for a real disaster only. Never
# !! schedule it or run it as a test; rehearse with the "DR — Rebuild [VM]" template and vm_name=test-vm (a
# !! test-pool slot). The databases of a role's own database servers are restored too, before its apps start.
#
# Usage (confirm= repeats the roles; the script stops before touching anything when it does not):
#   scripts/dr_rebuild_all.sh core,apps,dev confirm=core,apps,dev -e deploy_ssh_key=yes -e debug_no_log=yes
#   scripts/dr_rebuild_all.sh core confirm=core
#
# Requires:
#   - ansible-playbook in PATH
#   - Vault password configured (ANSIBLE_VAULT_PASSWORD_FILE or --vault-password-file in args)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR/.."

usage() {
  echo "Usage: $0 <roles> confirm=<the same roles> [extra ansible-playbook args...]"
  echo "  roles: comma-separated list (e.g. core,apps,dev)"
  echo "  WARNING: restores over the PRODUCTION VMs of those roles"
  exit 1
}

if [ $# -lt 2 ] || [ -z "$1" ] || [ "$2" != "confirm=$1" ]; then
  usage
fi

ROLES="$1"
shift 2

# Each run gets its own vm_name and confirm below; one given here would win over them for every role
case " $* " in
  *vm_name*|*confirm*)
    echo "vm_name and confirm are set per role by this script. Rehearse with the \"DR — Rebuild [VM]\" template (vm_name=test-vm)."
    exit 1 ;;
esac

IFS=',' read -ra ROLE_LIST <<< "$ROLES"

echo "DR Rebuild — roles: ${ROLE_LIST[*]}"
echo "WARNING: this restores over the PRODUCTION VMs."
echo ""

for role in "${ROLE_LIST[@]}"; do
  echo "════════════════════════════════════════════════════════════════"
  echo " DR Rebuild: role=$role"
  echo "════════════════════════════════════════════════════════════════"
  args=(-e "role=$role" -e "vm_name=$role" -e "confirm=$role")
  # The logging database is on core: without this the run of core would end as failed, and the later roles would not start
  if [ "$role" = core ]; then args+=(-e skip_db=yes); fi
  ansible-playbook dr_rebuild.yaml -i inventory.yaml "${args[@]}" "$@"
  echo ""
done

echo "All roles completed: ${ROLE_LIST[*]}"
