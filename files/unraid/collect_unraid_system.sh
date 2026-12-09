#!/bin/bash
# Collect an unRAID host's VM/libvirt state and a hardware snapshot into a staging
# directory, then verify the copy. Run by tasks/backup/collect_unraid_system.yaml through
# ansible.builtin.script (no Python needed on the host), as root.
#
# READ-ONLY on the host: every command only reads. The only writes go under the
# staging directory given as the first argument.
#
# Usage:
#   collect_unraid_system.sh <staging_dir>   collect + verify, print manifest
#   collect_unraid_system.sh --preview       print what would be collected, write nothing
#
# Output: the manifest JSON between "===MANIFEST===" and "===END===" markers (ssh may
# merge stderr into stdout, so the caller extracts the block). In collect mode a
# "===FILES=== <n>" line follows: the number of files under the staging directory.
# Any missing or invalid item exits non-zero with "ERROR:" lines.
#
# Layout written under <staging_dir>:
#   manifest.json                 what was collected, VM states, counts, orphans
#   RESTORE.txt                   short restore steps (full runbook in homelab-docs)
#   vms/<name>.xml                virsh dumpxml --inactive, one per VM
#   libvirt/etc-libvirt-qemu.tar  /etc/libvirt/qemu: raw XML, nvram/*.fd, swtpm/tpm-states
#                                 (numeric owners, modes, xattrs preserved)
#   libvirt/libvirt.img           copy of the libvirt image (crash-consistent, sparse)
#   hardware/*.txt                dmidecode, lscpu -e, lspci -nnk, IOMMU groups,
#                                 virsh list --all, unraid-version, disks.ini

set -uo pipefail
export LC_ALL=C

QEMU_DIR=/etc/libvirt/qemu
NVRAM_DIR=$QEMU_DIR/nvram
TPM_DIR=$QEMU_DIR/swtpm/tpm-states
DOMAIN_CFG=/boot/config/domain.cfg

MODE=collect
OUT="${1:-}"
if [ "$OUT" = "--preview" ]; then
  MODE=preview
elif [ -z "$OUT" ]; then
  echo "ERROR: usage: $0 <staging_dir> | --preview" >&2
  exit 2
fi

ERRORS=()
err() { ERRORS+=("$1"); echo "ERROR: $1" >&2; }

# JSON string escape (backslash, quote, control chars)
js() {
  local s=${1//\\/\\\\}
  s=${s//\"/\\\"}
  s=${s//$'\n'/\\n}
  s=${s//$'\r'/\\r}
  s=${s//$'\t'/\\t}
  printf '"%s"' "$s"
}

cfg_value() { # cfg_value <file> <key> — read KEY="value" without sourcing the file
  sed -n "s/^$2=\"\\(.*\\)\"\$/\\1/p" "$1" 2>/dev/null | head -1
}

mtime() { date -u -d "@$(stat -c %Y "$1")" +%Y-%m-%dT%H:%M:%SZ; }

safe_name() { # file-safe VM name
  printf '%s' "$1" | tr -c 'A-Za-z0-9._-' '_'
}

# ---------------------------------------------------------------- discovery
HOST=$(hostname)
UNRAID_VERSION=$(cfg_value /etc/unraid-version version)
SYSTEM_UUID=$(dmidecode -s system-uuid 2>/dev/null | head -1)
[ -n "$SYSTEM_UUID" ] || err "dmidecode -s system-uuid returned nothing"

VM_SERVICE=$(cfg_value "$DOMAIN_CFG" SERVICE)
IMAGE_FILE=$(cfg_value "$DOMAIN_CFG" IMAGE_FILE)
[ -n "$VM_SERVICE" ] || VM_SERVICE=unknown

VMS_ENABLED=false
if [ "$VM_SERVICE" = "enable" ]; then
  VMS_ENABLED=true
  if ! virsh list --all --name >/dev/null 2>&1; then
    err "VM service is enabled in domain.cfg but virsh cannot reach libvirtd"
  fi
  [ -d "$QEMU_DIR" ] || err "$QEMU_DIR missing (libvirt image not mounted?)"
fi

VM_NAMES=()
if $VMS_ENABLED; then
  while IFS= read -r n; do
    [ -n "$n" ] && VM_NAMES+=("$n")
  done < <(virsh list --all --name 2>/dev/null)
fi

declare -A VM_UUID VM_STATE VM_HAS_TPM VM_NVRAM
for n in "${VM_NAMES[@]}"; do
  VM_UUID[$n]=$(virsh domuuid "$n" 2>/dev/null | head -1)
  VM_STATE[$n]=$(virsh domstate "$n" 2>/dev/null | head -1)
  xml=$(virsh dumpxml --inactive "$n" 2>/dev/null)
  if printf '%s' "$xml" | grep -q '<tpm '; then VM_HAS_TPM[$n]=true; else VM_HAS_TPM[$n]=false; fi
  VM_NVRAM[$n]=$(printf '%s' "$xml" | sed -n 's|.*<nvram[^>]*>\(.*\)</nvram>.*|\1|p' | head -1)
done

count_nvram_src() { find "$NVRAM_DIR" -maxdepth 1 -type f -name '*.fd' 2>/dev/null | wc -l; }
count_tpm_src() { find "$TPM_DIR" -type f 2>/dev/null | wc -l; }

NVRAM_SRC=0; TPM_SRC=0
if $VMS_ENABLED; then
  NVRAM_SRC=$(count_nvram_src)
  TPM_SRC=$(count_tpm_src)
fi

IMAGE_SIZE=0
if [ -n "$IMAGE_FILE" ] && [ -f "$IMAGE_FILE" ]; then
  IMAGE_SIZE=$(stat -c %s "$IMAGE_FILE")
elif $VMS_ENABLED; then
  err "libvirt image $IMAGE_FILE (domain.cfg IMAGE_FILE) not found"
fi

# Orphans: nvram files and TPM state dirs whose UUID matches no defined VM
is_known_uuid() {
  local u=$1 n
  for n in "${VM_NAMES[@]}"; do [ "${VM_UUID[$n]}" = "$u" ] && return 0; done
  return 1
}

orphans_json() {
  local first=1 f u
  printf '{"nvram":['
  if $VMS_ENABLED; then
    for f in "$NVRAM_DIR"/*.fd; do
      [ -f "$f" ] || continue
      u=$(basename "$f"); u=${u%%_*}
      is_known_uuid "$u" && continue
      [ $first -eq 1 ] || printf ','; first=0
      printf '{"file":%s,"uuid":%s,"modified":%s}' "$(js "$(basename "$f")")" "$(js "$u")" "$(js "$(mtime "$f")")"
    done
  fi
  printf '],"tpm":['
  first=1
  if $VMS_ENABLED; then
    for f in "$TPM_DIR"/*/; do
      [ -d "$f" ] || continue
      u=$(basename "$f")
      is_known_uuid "$u" && continue
      local newest
      newest=$(find "$f" -type f -printf '%T@ %p\n' 2>/dev/null | sort -n | tail -1 | cut -d' ' -f2-)
      [ $first -eq 1 ] || printf ','; first=0
      printf '{"uuid":%s,"modified":%s}' "$(js "$u")" "$(js "$(mtime "${newest:-$f}")")"
    done
  fi
  printf ']}'
}

vms_json() {
  local first=1 n
  printf '['
  for n in "${VM_NAMES[@]}"; do
    [ $first -eq 1 ] || printf ','; first=0
    local running=false
    [ "${VM_STATE[$n]}" = "running" ] && running=true
    printf '{"name":%s,"uuid":%s,"state":%s,"running_at_backup":%s,"has_tpm":%s,"nvram":%s,"xml_file":%s}' \
      "$(js "$n")" "$(js "${VM_UUID[$n]}")" "$(js "${VM_STATE[$n]}")" "$running" \
      "${VM_HAS_TPM[$n]}" "$(js "${VM_NVRAM[$n]}")" "$(js "vms/$(safe_name "$n").xml")"
  done
  printf ']'
}

manifest() { # manifest <nvram_backup> <tpm_backup>
  printf '{'
  printf '"host":%s,' "$(js "$HOST")"
  printf '"mode":%s,' "$(js "$MODE")"
  printf '"collected_at":%s,' "$(js "$(date -u +%Y-%m-%dT%H:%M:%SZ)")"
  printf '"unraid_version":%s,' "$(js "$UNRAID_VERSION")"
  printf '"system_uuid":%s,' "$(js "$SYSTEM_UUID")"
  printf '"vm_service":%s,' "$(js "$VM_SERVICE")"
  printf '"libvirt_image":{"path":%s,"size_bytes":%s,"note":%s},' "$(js "$IMAGE_FILE")" "$IMAGE_SIZE" \
    "$(js "copied while mounted: crash-consistent fallback; prefer vms/*.xml and etc-libvirt-qemu.tar")"
  printf '"vms":%s,' "$(vms_json)"
  printf '"counts":{"nvram_source":%s,"nvram_backup":%s,"tpm_files_source":%s,"tpm_files_backup":%s},' \
    "$NVRAM_SRC" "$1" "$TPM_SRC" "$2"
  printf '"orphans":%s,' "$(orphans_json)"
  printf '"note":%s' "$(js "nvram and TPM state can change while a VM runs; running_at_backup records each VM state at collection time")"
  printf '}\n'
}

# ---------------------------------------------------------------- preview
if [ "$MODE" = "preview" ]; then
  echo "===MANIFEST==="
  manifest null null
  echo "===END==="
  [ ${#ERRORS[@]} -eq 0 ] || exit 1
  exit 0
fi

# ---------------------------------------------------------------- collect
# The staging dir is wiped first, so only accept a run-scoped .../unraid-system under /mnt
case "$OUT" in
  /mnt/*/run_*/unraid-system) ;;
  *) echo "ERROR: staging dir must be /mnt/.../run_*/unraid-system (got $OUT)" >&2; exit 2 ;;
esac
rm -rf "$OUT"
mkdir -p "$OUT/vms" "$OUT/libvirt" "$OUT/hardware" || { echo "ERROR: cannot create $OUT" >&2; exit 1; }
chmod 700 "$OUT"

# Hardware / reference snapshot
H=$OUT/hardware
printf '%s\n' "$SYSTEM_UUID" > "$H/system-uuid.txt"
dmidecode > "$H/dmidecode.txt" 2>&1 || err "dmidecode failed"
lscpu -e > "$H/lscpu-e.txt" 2>&1 || err "lscpu -e failed"
lspci -nnk > "$H/lspci-nnk.txt" 2>&1 || err "lspci -nnk failed"
{
  if [ -d /sys/kernel/iommu_groups ] && [ -n "$(ls -A /sys/kernel/iommu_groups 2>/dev/null)" ]; then
    # shellcheck disable=SC2012  # IOMMU group names are plain integers, and ls|sort -n gives numeric order
    for g in $(ls /sys/kernel/iommu_groups | sort -n); do
      echo "IOMMU group $g:"
      for d in /sys/kernel/iommu_groups/"$g"/devices/*; do
        echo "  $(lspci -nns "$(basename "$d")")"
      done
    done
  else
    echo "IOMMU disabled or no groups (/sys/kernel/iommu_groups empty)"
  fi
} > "$H/iommu-groups.txt" 2>&1
cp /etc/unraid-version "$H/unraid-version.txt" || err "cannot read /etc/unraid-version"
cp /var/local/emhttp/disks.ini "$H/disks.ini" || err "cannot read /var/local/emhttp/disks.ini"
if $VMS_ENABLED; then
  virsh list --all > "$H/virsh-list-all.txt" 2>&1 || err "virsh list --all failed"
else
  echo "VM service not enabled (domain.cfg SERVICE=$VM_SERVICE)" > "$H/virsh-list-all.txt"
fi

NVRAM_BAK=0; TPM_BAK=0
if $VMS_ENABLED; then
  # One clean definition per VM
  for n in "${VM_NAMES[@]}"; do
    virsh dumpxml --inactive "$n" > "$OUT/vms/$(safe_name "$n").xml" 2>/dev/null \
      || err "virsh dumpxml --inactive failed for VM $n"
  done

  # Raw XML, nvram, TPM state, autostart, networks: one tar keeps root:tss owners and modes
  QTAR=$OUT/libvirt/etc-libvirt-qemu.tar
  tar --numeric-owner --xattrs -cpf "$QTAR" -C /etc/libvirt qemu 2>"$OUT/libvirt/tar.err" \
    || err "tar of /etc/libvirt/qemu failed: $(head -3 "$OUT/libvirt/tar.err")"
  rm -f "$OUT/libvirt/tar.err"
fi

if [ -n "$IMAGE_FILE" ] && [ -f "$IMAGE_FILE" ]; then
  cp --sparse=always "$IMAGE_FILE" "$OUT/libvirt/libvirt.img" || err "copy of $IMAGE_FILE failed"
fi

cat > "$OUT/RESTORE.txt" <<'EOF'
unRAID VM restore (full runbook: homelab-docs runbooks/backup-restore.md, "unRAID VMs")

1. Enable VMs in unRAID (Settings > VM Manager) so libvirt runs.
2. Extract etc-libvirt-qemu.tar somewhere temporary:
     tar --numeric-owner --xattrs -xpf libvirt/etc-libvirt-qemu.tar -C /tmp/restore
3. Copy back the VM's nvram and TPM state, keeping owners and modes:
     cp -a /tmp/restore/qemu/nvram/<UUID>_VARS-*.fd /etc/libvirt/qemu/nvram/
     cp -a /tmp/restore/qemu/swtpm/tpm-states/<UUID> /etc/libvirt/qemu/swtpm/tpm-states/
4. virsh define vms/<name>.xml  (the XML keeps the same <uuid>: nvram and TPM state are
   found by that UUID, so never let unRAID generate a new one)
5. Start the VM. Windows activation also depends on the host SMBIOS UUID
   (hardware/system-uuid.txt): restore on the same motherboard or set it in the XML.
manifest.json says which VMs were running when this was taken (their nvram/TPM may be
a few seconds stale) and lists orphaned nvram/TPM state that matches no VM.
EOF

# ---------------------------------------------------------------- verify
for f in "$H"/system-uuid.txt "$H"/dmidecode.txt "$H"/lscpu-e.txt "$H"/lspci-nnk.txt \
         "$H"/iommu-groups.txt "$H"/unraid-version.txt "$H"/disks.ini "$H"/virsh-list-all.txt; do
  [ -s "$f" ] || err "empty or missing: ${f#"$OUT"/}"
done

if $VMS_ENABLED; then
  for n in "${VM_NAMES[@]}"; do
    x="$OUT/vms/$(safe_name "$n").xml"
    if [ ! -s "$x" ]; then
      err "empty or missing: vms/$(safe_name "$n").xml"
    elif ! xmllint --noout "$x" 2>/dev/null; then
      err "XML does not parse: vms/$(safe_name "$n").xml"
    elif ! grep -q "<uuid>${VM_UUID[$n]}</uuid>" "$x"; then
      err "vms/$(safe_name "$n").xml does not carry UUID ${VM_UUID[$n]}"
    fi
  done

  if [ -s "$QTAR" ]; then
    LIST=$(tar -tvf "$QTAR" 2>/dev/null)
    NVRAM_BAK=$(printf '%s\n' "$LIST" | awk '$1 ~ /^-/ && $NF ~ /^qemu\/nvram\/[^\/]*\.fd$/' | wc -l)
    TPM_BAK=$(printf '%s\n' "$LIST" | awk '$1 ~ /^-/ && $NF ~ /^qemu\/swtpm\/tpm-states\//' | wc -l)
    # Re-count the source after the tar: a file created in between must not pass as missing
    [ "$NVRAM_BAK" -eq "$(count_nvram_src)" ] || err "nvram count mismatch: source $(count_nvram_src), backup $NVRAM_BAK"
    [ "$TPM_BAK" -eq "$(count_tpm_src)" ] || err "TPM state file count mismatch: source $(count_tpm_src), backup $TPM_BAK"
    NVRAM_SRC=$(count_nvram_src); TPM_SRC=$(count_tpm_src)
    # nvram images and TPM permall files must not be zero bytes
    ZERO=$(printf '%s\n' "$LIST" | awk '$1 ~ /^-/ && $3 == 0 && ($NF ~ /^qemu\/nvram\/.*\.fd$/ || $NF ~ /\.permall$/) {printf "%s ", $NF}')
    [ -z "$ZERO" ] || err "zero-byte nvram/TPM files in backup: $ZERO"
    # Raw XML in the tar must parse too
    RAW=$(mktemp -d "$OUT/.rawxml.XXXXXX")
    tar -xf "$QTAR" -C "$RAW" --wildcards --no-wildcards-match-slash 'qemu/*.xml' 2>/dev/null
    for x in "$RAW"/qemu/*.xml; do
      [ -f "$x" ] || continue
      xmllint --noout "$x" 2>/dev/null || err "raw XML does not parse: qemu/$(basename "$x")"
    done
    rm -rf "$RAW"
    # Every VM nvram/TPM state referenced by a definition is in the tar
    for n in "${VM_NAMES[@]}"; do
      nv=${VM_NVRAM[$n]}
      if [ -n "$nv" ]; then
        printf '%s\n' "$LIST" | awk -v p="qemu/nvram/$(basename "$nv")" '$NF == p' | grep -q . \
          || err "VM $n nvram $(basename "$nv") not in backup"
      fi
      if [ "${VM_HAS_TPM[$n]}" = true ]; then
        printf '%s\n' "$LIST" | grep -q "qemu/swtpm/tpm-states/${VM_UUID[$n]}/tpm2/tpm2-00.permall\$" \
          || err "VM $n has a TPM but tpm-states/${VM_UUID[$n]} is not in backup"
      fi
    done
  else
    err "etc-libvirt-qemu.tar is empty or missing"
  fi
fi

if [ -n "$IMAGE_FILE" ] && [ -f "$IMAGE_FILE" ]; then
  [ "$(stat -c %s "$OUT/libvirt/libvirt.img" 2>/dev/null || echo 0)" -eq "$IMAGE_SIZE" ] \
    || err "libvirt.img copy size differs from source ($IMAGE_SIZE bytes)"
fi

manifest "$NVRAM_BAK" "$TPM_BAK" > "$OUT/manifest.json"
chmod -R go-rwx "$OUT"

echo "===MANIFEST==="
cat "$OUT/manifest.json"
echo "===END==="
echo "===FILES=== $(find "$OUT" -type f | wc -l)"

if [ ${#ERRORS[@]} -gt 0 ]; then
  echo "FAILED: ${#ERRORS[@]} problem(s):" >&2
  printf '  - %s\n' "${ERRORS[@]}" >&2
  exit 1
fi
exit 0
