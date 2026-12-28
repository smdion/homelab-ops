#!/usr/bin/env bash
# The vault file, vars/secrets.yaml: its state, decrypt, encrypt, or compare its keys with the example.
#
#   scripts/vault.sh [status]    encrypted or not
#   scripts/vault.sh validate    keys missing from the vault, and keys the example does not list (names only)
#   scripts/vault.sh decrypt     plaintext on disk, readable by you only: encrypt again when done
#   scripts/vault.sh encrypt
#
# All but status need ANSIBLE_VAULT_PASSWORD_FILE=<file>. To change one value use scripts/set_vault_key.py instead, which
# never leaves the vault in plaintext. By hand, in a real terminal: ansible-vault view | edit | rekey vars/secrets.yaml
# (after a rekey, update the Semaphore key "ansible-vault").
set -euo pipefail

cd "$(dirname "$0")/.."
vault=vars/secrets.yaml
example=vars/secrets.yaml.example
action=${1:-status}

die() { echo "vault.sh: $*" >&2; exit 1; }

# shellcheck disable=SC2016  # the literal header text
encrypted() { [ "$(head -c 14 "$vault")" = '$ANSIBLE_VAULT' ]; }

case "$action" in status|validate|decrypt|encrypt) ;; *) die "unknown action '$action' (status, validate, decrypt, encrypt)" ;; esac
[ -f "$vault" ] || die "$vault not found"
if [ "$action" != status ]; then
  [ -r "${ANSIBLE_VAULT_PASSWORD_FILE:-}" ] || die "set ANSIBLE_VAULT_PASSWORD_FILE to the vault password file"
fi

case "$action" in
  status)
    if encrypted; then echo "$vault is encrypted"; else echo "$vault is DECRYPTED: encrypt it when done"; fi
    ;;
  decrypt)
    encrypted || die "already decrypted"
    chmod 600 "$vault"        # before the plaintext is in it
    ansible-vault decrypt "$vault"
    ;;
  encrypt)
    ! encrypted || die "already encrypted"
    ansible-vault encrypt "$vault"
    encrypted || die "$vault still has no vault header"
    chmod 644 "$vault"
    ;;
  validate)
    encrypted || die "decrypted: encrypt it first"
    contents=$(ansible-vault view "$vault")
    have=$(grep -oE '^[a-z0-9_]+:' <<<"$contents" | sort -u)
    required=$(grep -oE '^[a-z0-9_]+:' "$example" | sort -u)
    optional=$(grep -oE '^# ?vault_[a-z0-9_]+:' "$example" | sed 's/^# *//' | sort -u)
    missing=$(comm -13 <(echo "$have") <(echo "$required"))
    extra=$(comm -23 <(echo "$have") <(sort -u <<<"$required"$'\n'"$optional"))
    echo "$(wc -l <<<"$have") keys in the vault, $(wc -l <<<"$required") required by the example"
    [ -z "$missing" ] || echo "Missing: $(paste -sd' ' <<<"$missing")"
    [ -z "$extra" ] || echo "Not in the example: $(paste -sd' ' <<<"$extra")"
    [ -z "$missing$extra" ] || exit 1
    ;;
esac
