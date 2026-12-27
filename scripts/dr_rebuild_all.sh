#!/usr/bin/env bash
# Run dr_rebuild.yaml for multiple roles sequentially.
# Each role completes the full provision -> bootstrap -> restore pipeline before
# the next role starts, respecting NFS dependencies (core/apps before dev).
#
# !! PRODUCTION WARNING: without -e vm_name=test-vm this REUSES AND RESTORES OVER THE PRODUCTION VMs (vm_name
# !! defaults to the role). Use it for a real disaster only. Never schedule it or run it as a test; rehearse with
# !! the "Test — DR Rebuild [Core]" template (vm_name=test-vm, a test-pool slot). DR restores appdata only (owner
# !! decision D3): restore the databases afterwards with the Restore — Database templates.
#
# Usage (confirm=yes is the playbook's safety gate; without it the run stops before touching anything):
#   scripts/dr_rebuild_all.sh core,apps,dev -e confirm=yes -e deploy_ssh_key=yes -e debug_no_log=yes
#   scripts/dr_rebuild_all.sh core -e confirm=yes     # single role (same as ansible-playbook directly)
#
# Requires:
#   - ansible-playbook in PATH
#   - Vault password configured (ANSIBLE_VAULT_PASSWORD_FILE or --vault-password-file in args)

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR/.."

if [ $# -lt 1 ]; then
  echo "Usage: $0 <roles> -e confirm=yes [extra ansible-playbook args...]"
  echo "  roles: comma-separated list (e.g. core,apps,dev)"
  echo "  WARNING: restores over the PRODUCTION VMs unless -e vm_name=test-vm is given"
  exit 1
fi

ROLES="$1"
shift

IFS=',' read -ra ROLE_LIST <<< "$ROLES"

echo "DR Rebuild — roles: ${ROLE_LIST[*]}"
case " $* " in
  *"vm_name=test-vm"*) ;;
  *) echo "WARNING: no vm_name=test-vm given: this restores over the PRODUCTION VMs." ;;
esac
echo ""

for role in "${ROLE_LIST[@]}"; do
  echo "════════════════════════════════════════════════════════════════"
  echo " DR Rebuild: role=$role"
  echo "════════════════════════════════════════════════════════════════"
  ansible-playbook dr_rebuild.yaml -i inventory.yaml -e "role=$role" "$@"
  echo ""
done

echo "All roles completed: ${ROLE_LIST[*]}"
