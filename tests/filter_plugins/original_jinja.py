"""The ORIGINAL inline Jinja programs, copied verbatim from the playbooks at c48e059 (before phase 6; the
maintain_pve.yaml pool sync set at the end at 5435b69).

Each string is the YAML value Ansible templated (block scalars already folded), extracted with yaml.safe_load
so not a character differs. The equivalence tests render these with Ansible's templar and compare them with the
filters that replaced them. Do not edit: they are the reference."""


# maintain_vm_hardware.yaml: _hw_targets
HW_TARGETS = r"""{%- set cands = [] -%} {%- for name, d in vm_definitions.items() if d is mapping and d.vm_id is defined and d.vm_cores is defined -%}
  {%- set api = d.pve_target_node if (d.pve_target_node | default('')) in _hw_apis and d.pve_target_node != 'cluster' else 'cluster' -%}
  {%- set _ = cands.append({'name': name, 'api': api, 'vmid': d.vm_id, 'cores': d.vm_cores, 'sockets': d.vm_sockets | default(1), 'memory': d.vm_memory_mb, 'cpu': d.vm_cpu_type | default(''),
        'protection': ('' if d.vm_protection is not defined else (1 if d.vm_protection | bool else 0))}) -%}
{%- endfor -%} {%- for name, d in host_definitions.items() if d is mapping and d.vm_hardware is defined -%}
  {%- set _ = cands.append({'name': name, 'api': 'cluster', 'vmid': d.vm_hardware.vmid, 'cores': d.vm_hardware.cores, 'sockets': d.vm_hardware.sockets | default(1),
        'memory': d.vm_hardware.memory_mb, 'cpu': d.vm_hardware.cpu_type | default('')}) -%}
{%- endfor -%} {%- set out = [] -%} {%- for c in cands if _hw_names | length == 0 or c.name in _hw_names -%}
  {%- set res = (_hw_cluster.results | selectattr('item', 'equalto', c.api) | first).json.data -%}
  {%- for r in res if (r.vmid | string) == (c.vmid | string) -%}
    {%- set want = {'cores': c.cores | int, 'sockets': c.sockets | int, 'memory': c.memory | int} -%}
    {#- CPU type is only managed when the definition sets it -#}
    {%- if c.cpu | string | length > 0 -%}{%- set _ = want.update({'cpu': c.cpu | string}) -%}{%- endif -%}
    {#- Protection flag is only managed when the definition sets vm_protection; it applies at once (no restart) -#}
    {%- if c.protection | default('') | string | length > 0 -%}{%- set _ = want.update({'protection': c.protection | int}) -%}{%- endif -%}
    {%- set _ = out.append({'name': c.name, 'vmname': r.name | default(c.name), 'api': c.api, 'vmid': r.vmid, 'node': r.node,
                            'status': r.status, 'want': want}) -%}
  {%- endfor -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_vm_hardware.yaml: _hw_plan
HW_PLAN = r"""{%- set out = [] -%} {%- for t in _hw_targets -%}
  {%- set cfg = (_hw_reads.results | selectattr('item.vmid', 'equalto', t.vmid) | selectattr('item.what', 'equalto', 'config') | first).json.data -%}
  {%- set pend = (_hw_reads.results | selectattr('item.vmid', 'equalto', t.vmid) | selectattr('item.what', 'equalto', 'pending') | first).json.data -%}
  {#- cpu option is `[cputype=]<type>[,flags=...]`; compare the type only; absent = Proxmox default kvm64 -#}
  {%- set cpu_type = (cfg.cpu | default('kvm64') | string).split(',')[0] | regex_replace('^cputype=', '') -%}
  {%- set cur = {'cores': cfg.cores | default(1) | int, 'sockets': cfg.sockets | default(1) | int, 'memory': cfg.memory | default(0) | int, 'cpu': cpu_type,
                 'protection': cfg.protection | default(0) | int} -%}
  {%- set diff = {} -%}
  {%- for k, v in t.want.items() -%}
    {%- if cur[k] != v -%}{%- set _ = diff.update({k: v}) -%}{%- endif -%}
  {%- endfor -%}
  {%- set pending_keys = [] -%}
  {%- for it in pend if (it.key in _hw_hw_keys or it.key is match(_hw_disk_re)) and it.pending is defined -%}{%- set _ = pending_keys.append(it.key) -%}{%- endfor -%}
  {#- Disk flags (pve_disk_flags): a disk missing one is drift; the whole drive string is rewritten with the
      flags added and its other options kept. Compared with the pending value when one is queued, so a
      second run doesn't write it again. -#}
  {%- for k, v in cfg.items() if k is match(_hw_disk_re) and 'media=cdrom' not in (v | string) -%}
    {%- set p = pend | selectattr('key', 'equalto', k) | selectattr('pending', 'defined') | map(attribute='pending') | first | default(v) -%}
    {%- set parts = (p | string).split(',') -%}
    {%- set opts = {} -%}
    {%- for kv in parts[1:] if '=' in kv -%}{%- set _ = opts.update({kv.split('=')[0]: kv.split('=')[1]}) -%}{%- endfor -%}
    {%- set missing = [] -%}
    {%- for fk, fv in pve_disk_flags.items() if (opts.get(fk) | string) != (fv | string) -%}{%- set _ = missing.append(fk) -%}{%- endfor -%}
    {%- if missing -%}
      {%- set keep = parts[1:] | reject('match', '^(' ~ (pve_disk_flags.keys() | join('|')) ~ ')=') | list -%}
      {%- set flags = [] -%}
      {%- for fk, fv in pve_disk_flags.items() -%}{%- set _ = flags.append(fk ~ '=' ~ fv) -%}{%- endfor -%}
      {%- set _ = diff.update({k: ([parts[0]] + keep + flags) | join(',')}) -%}
    {%- endif -%}
  {%- endfor -%}
  {#- hw_diff = the part of diff that only takes effect after a restart (protection applies at once) -#}
  {%- set hw_diff = {} -%}
  {%- for k, v in diff.items() if k in _hw_hw_keys or k is match(_hw_disk_re) -%}{%- set _ = hw_diff.update({k: v}) -%}{%- endfor -%}
  {%- set _ = out.append(t | combine({'cur': cur, 'diff': diff, 'hw_diff': hw_diff, 'pending': pending_keys})) -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_vm_hardware.yaml: _hw_disks
HW_DISKS = r"""{%- set out = [] -%} {%- for t in _hw_targets -%}
  {%- set cfg = (_hw_reads.results | selectattr('item.vmid', 'equalto', t.vmid) | selectattr('item.what', 'equalto', 'config') | first).json.data -%}
  {%- for k, v in cfg.items() if k is match('^(scsi|virtio|sata|ide)[0-9]+$') and 'media=cdrom' not in (v | string) -%}
    {%- set opts = {} -%}
    {%- for kv in (v | string).split(',')[1:] if '=' in kv -%}{%- set _ = opts.update({kv.split('=')[0]: kv.split('=')[1]}) -%}{%- endfor -%}
    {%- set missing = [] -%}
    {%- for fk, fv in pve_disk_flags.items() if (opts.get(fk) | string) != (fv | string) -%}{%- set _ = missing.append(fk ~ '=' ~ fv) -%}{%- endfor -%}
    {%- set _ = out.append({'vmid': t.vmid, 'name': t.name, 'disk': k, 'volume': (v | string).split(',')[0], 'missing': missing}) -%}
  {%- endfor -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_vm_hardware.yaml: _hw_left
HW_LEFT = r"""{%- set restarted = _hw_restart_list | map(attribute='vmid') | list if (hw_apply | bool) and (hw_restart | bool) else [] -%} {%- set out = [] -%} {%- for p in _hw_plan -%}
  {%- if p.vmid in restarted -%}
    {%- set left = [] -%}
  {%- elif hw_apply | bool -%}
    {%- set left = (p.hw_diff.keys() | list) + p.pending -%}
  {%- else -%}
    {%- set left = (p.diff.keys() | list) + p.pending -%}
  {%- endif -%}
  {%- set host = groups['all'] | select('match', '^' ~ p.vmname ~ '([.]|$)') | first | default(p.vmname) -%}
  {#- One readable line per item: a disk names the flags it lacks, a setting shows live -> wanted -#}
  {%- set flags = [] -%}
  {%- for fk, fv in pve_disk_flags.items() -%}{%- set _ = flags.append(fk ~ '=' ~ fv) -%}{%- endfor -%}
  {%- set lines = [] -%}
  {%- for k in left | unique -%}
    {%- set later = ' (written, applies at the next restart)' if (hw_apply | bool) or k in p.pending else '' -%}
    {%- if k is match(_hw_disk_re) -%}
      {%- set _ = lines.append(k ~ ': needs ' ~ flags | join(', ') ~ later) -%}
    {%- elif k in p.want -%}
      {%- set _ = lines.append(k ~ ': ' ~ p.cur[k] ~ ' -> ' ~ p.want[k] ~ later) -%}
    {%- else -%}
      {%- set _ = lines.append(k ~ ': change waits for a restart') -%}
    {%- endif -%}
  {%- endfor -%}
  {%- set _ = out.append(p | combine({'left': left | unique | list, 'lines': lines, 'host': host})) -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_vm_hardware.yaml: _lxc_plan
LXC_PLAN = r"""{%- set out = [] -%} {%- for t in _lxc_targets -%}
  {%- set cfg = (_lxc_cfg.results | selectattr('item.name', 'equalto', t.name) | first).json.data -%}
  {%- set jobs = (_lxc_jobs.results | selectattr('item.name', 'equalto', t.name) | first).json.data | default([]) -%}
  {%- set drift = [] -%}
  {%- set fix = {} -%}
  {%- for k, want in t.spec.items() if k != 'vmid' -%}
    {%- set have = cfg[k] | default('') | string -%}
    {%- if k == 'rootfs' -%}
      {%- set ws = (want | string).split(':')[0] -%}
      {%- set wsize = (want | string).split(':')[1] | default('') | regex_replace('[^0-9]', '') -%}
      {%- set hs = have.split(':')[0] -%}
      {%- set hsize = have | regex_search('size=([0-9]+)G', '\\1') | default([''], true) | first -%}
      {%- if ws != hs or wsize != hsize -%}
        {%- set _ = drift.append('rootfs: ' ~ hs ~ ' ' ~ (hsize or '?') ~ 'G -> ' ~ ws ~ ' ' ~ wsize ~ 'G') -%}
      {%- endif -%}
    {%- elif k is match('^net[0-9]+$') -%}
      {%- set wd = {} -%}{%- set hd = {} -%}
      {%- for kv in (want | string).split(',') if '=' in kv -%}{%- set _ = wd.update({kv.split('=')[0]: kv.split('=', 1)[1]}) -%}{%- endfor -%}
      {%- for kv in have.split(',') if '=' in kv -%}{%- set _ = hd.update({kv.split('=')[0]: kv.split('=', 1)[1]}) -%}{%- endfor -%}
      {%- for nk in _lxc_net_keys if (wd[nk] | default('') | lower) != (hd[nk] | default('') | lower) -%}
        {%- set _ = drift.append(k ~ '.' ~ nk ~ ': ' ~ (hd[nk] | default('(unset)')) ~ ' -> ' ~ (wd[nk] | default('(unset)'))) -%}
      {%- endfor -%}
    {%- elif have != (want | string) -%}
      {%- set _ = drift.append(k ~ ': ' ~ (have or '(unset)') ~ ' -> ' ~ want) -%}
      {%- if k in _lxc_apply_keys -%}{%- set _ = fix.update({k: want | string}) -%}{%- endif -%}
    {%- endif -%}
  {%- endfor -%}
  {#- Backup job: one vzdump job on the node whose vmid list holds the CT, with the defined schedule + storage -#}
  {%- if t.backup -%}
    {%- set covering = jobs | selectattr('vmid', 'defined') | selectattr('vmid', 'search', '(^|,)' ~ t.vmid ~ '(,|$)') | list -%}
    {%- if covering | length == 0 -%}
      {%- set _ = drift.append('backup: no vzdump job covers CT ' ~ t.vmid ~ ' (want ' ~ t.backup.schedule ~ ' to ' ~ t.backup.storage ~ '; run the build)') -%}
    {%- elif covering | selectattr('schedule', 'equalto', t.backup.schedule) | selectattr('storage', 'equalto', t.backup.storage)
             | selectattr('enabled', 'defined') | selectattr('enabled', 'equalto', 1) | list | length == 0 -%}
      {%- set _ = drift.append('backup: job ' ~ (covering | map(attribute='id') | join(',')) ~ ' is '
            ~ (covering | map(attribute='schedule') | join(',')) ~ ' to ' ~ (covering | map(attribute='storage') | join(','))
            ~ ', enabled ' ~ (covering | map(attribute='enabled', default='?') | join(',')) ~ ' (want ' ~ t.backup.schedule ~ ' to ' ~ t.backup.storage ~ ', enabled)') -%}
    {%- endif -%}
  {%- endif -%}
  {#- Firewall: the CT's options and rules as the spec says, the datacenter switch on (else nothing is
      enforced) and the node firewall off (the build keeps it off so Sentinel itself is not filtered) -#}
  {%- if t.fw -%}
    {%- set fwr = _lxc_fw.results | selectattr('item.0.name', 'equalto', t.name) | list -%}
    {%- set fct = (fwr | selectattr('item.1.key', 'equalto', 'ct') | first).json.data | default({}) -%}
    {%- set frules = (fwr | selectattr('item.1.key', 'equalto', 'rules') | first).json.data | default([]) -%}
    {%- set fdc = (fwr | selectattr('item.1.key', 'equalto', 'dc') | first).json.data | default({}) -%}
    {%- set fnode = (fwr | selectattr('item.1.key', 'equalto', 'node') | first).json.data | default({}) -%}
    {%- for ok in ['enable', 'policy_in', 'policy_out'] -%}
      {%- set hv = fct[ok] | default('0' if ok == 'enable' else '(unset)') | string -%}
      {%- if hv | lower != (t.fw[ok] | string | lower) -%}
        {%- set _ = drift.append('firewall.' ~ ok ~ ': ' ~ hv ~ ' -> ' ~ t.fw[ok]) -%}
      {%- endif -%}
    {%- endfor -%}
    {%- if (t.fw.enable | int) == 1 and (fdc.enable | default(0) | int) != 1 -%}
      {%- set _ = drift.append('firewall: the datacenter firewall on ' ~ t.node ~ ' is off, so the CT rules are not enforced') -%}
    {%- endif -%}
    {%- if (fnode.enable | default(1) | int) != 0 and (fdc.enable | default(0) | int) == 1 -%}
      {%- set _ = drift.append('firewall: the node firewall on ' ~ t.node ~ ' is on (the build keeps it off; it filters Sentinel itself)') -%}
    {%- endif -%}
    {%- set want_rules = [] -%}
    {%- for r in t.fw.rules -%}
      {%- set _ = want_rules.append(_lxc_fw_rule_keys | map('extract', r) | map('default', '') | map('string') | map('lower') | join(' ')) -%}
    {%- endfor -%}
    {%- set have_rules = [] -%}
    {%- for r in frules | sort(attribute='pos') -%}
      {%- set line = [] -%}
      {%- for rk in _lxc_fw_rule_keys -%}{%- set _ = line.append(r[rk] | default('') | string | lower) -%}{%- endfor -%}
      {%- set _ = have_rules.append(line | join(' ') ~ ('' if (r.enable | default(1) | int) == 1 else ' (disabled)')) -%}
    {%- endfor -%}
    {%- if want_rules != have_rules -%}
      {%- set _ = drift.append('firewall.rules: live [' ~ (have_rules | join(' | ') or 'none') ~ '] -> want [' ~ (want_rules | join(' | ')) ~ ']') -%}
    {%- endif -%}
  {%- endif -%}
  {%- set _ = out.append({'name': t.name, 'host': t.host, 'node': t.node, 'vmid': t.vmid, 'base': t.base, 'auth': t.auth,
        'drift': drift, 'fix': fix}) -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_vm_hardware.yaml: _lxc_left
LXC_LEFT = r"""{%- set out = [] -%} {%- for p in _lxc_plan -%}
  {%- set written = p.fix.keys() | list if (hw_apply | bool) else [] -%}
  {%- set _ = out.append(p | combine({'left': p.drift | reject('match', '^(' ~ (written | join('|') or '-') ~ '):') | list})) -%}
{%- endfor -%} {{ out | to_json }}"""

# maintain_pve_ha.yaml: _ha_plan_raw
HA_PLAN = r"""{%- set out = [] -%} {%- set wanted_sids = [] -%} {%- for r in ha_resources -%}
  {%- set sid = 'vm:' ~ r.vmid -%}
  {%- set _ = wanted_sids.append(sid) -%}
  {%- set want = {'state': r.state | default('started')} -%}
  {%- for k in ['max_relocate', 'max_restart', 'failback', 'auto-rebalance'] -%}
    {%- if r[k] is defined -%}{%- set _ = want.update({k: r[k]}) -%}{%- endif -%}
  {%- endfor -%}
  {%- set cur = _ha_cur_res.get(sid) -%}
  {%- if cur is none -%}
    {%- set _ = out.append({'sid': sid, 'name': r.name | default(''), 'action': 'create', 'changes': want}) -%}
  {%- else -%}
    {%- set diff = {} -%}
    {%- for k, v in want.items() -%}
      {%- if (cur.get(k) | string) != (v | string) -%}{%- set _ = diff.update({k: v}) -%}{%- endif -%}
    {%- endfor -%}
    {%- set _ = out.append({'sid': sid, 'name': r.name | default(''), 'action': ('set' if diff else 'ok'), 'changes': diff}) -%}
  {%- endif -%}
{%- endfor -%} {%- for sid in _ha_cur_res.keys() | sort -%}
  {%- if sid not in wanted_sids -%}{%- set _ = out.append({'sid': sid, 'name': '', 'action': 'delete', 'changes': {}}) -%}{%- endif -%}
{%- endfor -%} {{ out | to_json }}"""

# tasks/monitoring/inventory_coverage.yaml: _inv_findings
INV_COVERAGE = r"""{%- set out = [] -%} {%- set inv_short = groups['all'] | map('regex_replace', '[.].*$', '') | list -%} {%- set ns = namespace(n=0) -%} {#- VMs (every vm_definitions entry with a vm_id; matched on the key) plus the host_definitions entries that opt in
    with inventory_groups (e.g. the bgw-syslog CT; matched on the vm_hostname short name) -#}
{%- set entries = [] -%} {%- for name, d in vm_definitions.items() if d is mapping and d.vm_id is defined -%}
  {%- set _ = entries.append([name, name, d]) -%}
{%- endfor -%} {%- for key, d in (host_definitions | default({})).items() if d is mapping and d.inventory_groups is defined -%}
  {%- set _ = entries.append([key, (d.vm_hostname | default(key, true) | string).split('.')[0], d]) -%}
{%- endfor -%} {%- for key, name, d in entries if (_ic_names | default([]) | length == 0 or key in _ic_names) -%}
  {%- set ns.n = ns.n + 1 -%}
  {#- on_demand (started for updates) and parked (left alone) exclude each other -#}
  {%- if (d.parked | default(false) | bool)
        and ('on_demand' in (d.inventory_groups | default([])) or name in (groups['on_demand'] | default([]) | map('regex_replace', '[.].*$', '') | list)) -%}
    {%- set _ = out.append(name ~ ': both parked and on_demand (pick one: on_demand = started for its updates, parked = left alone)') -%}
  {%- endif -%}
  {%- set has_groups = d.inventory_groups is defined -%}
  {%- set has_unmanaged = d.unmanaged is defined -%}
  {%- if has_groups and has_unmanaged -%}
    {%- set _ = out.append(name ~ ': has both inventory_groups and unmanaged (pick one)') -%}
  {%- elif not has_groups and not has_unmanaged -%}
    {%- set _ = out.append(name ~ ': no inventory_groups and no unmanaged reason in vm_definitions') -%}
  {%- elif has_unmanaged -%}
    {%- if (d.unmanaged | string | trim | length) == 0 -%}
      {%- set _ = out.append(name ~ ': unmanaged needs a reason') -%}
    {%- elif name in inv_short -%}
      {%- set _ = out.append(name ~ ': marked unmanaged (' ~ d.unmanaged ~ ') but it is in the inventory') -%}
    {%- endif -%}
  {%- else -%}
    {%- if d.inventory_groups is string or (d.inventory_groups | length) == 0 -%}
      {%- set _ = out.append(name ~ ': inventory_groups must be a non-empty list') -%}
    {%- else -%}
      {%- for g in d.inventory_groups -%}
        {%- if g not in groups -%}
          {%- set _ = out.append(name ~ ': inventory group ' ~ g ~ ' does not exist') -%}
        {%- elif name not in (groups[g] | map('regex_replace', '[.].*$', '') | list) -%}
          {%- set _ = out.append(name ~ ': not in inventory group ' ~ g) -%}
        {%- endif -%}
      {%- endfor -%}
    {%- endif -%}
  {%- endif -%}
{%- endfor -%} {#- Reverse (full check only): a host in an OS-managed group with no definition at all, e.g. left behind by a retire -#} {%- if _ic_names | default([]) | length == 0 -%}
  {%- set known = (vm_definitions.keys() | list) + ((host_definitions | default({})).keys() | list)
        + ((host_definitions | default({})).values() | select('mapping') | selectattr('vm_hostname', 'defined')
           | map(attribute='vm_hostname') | map('string') | map('regex_replace', '[.].*$', '') | list) -%}
  {%- for g in _ic_reverse_groups | default(['ubuntu', 'ledgr_runners', 'docker_stacks', 'debian']) if g in groups -%}
    {%- for h in groups[g] if (h | regex_replace('[.].*$', '')) not in known -%}
      {%- set _ = out.append((h | regex_replace('[.].*$', '')) ~ ': in inventory group ' ~ g ~ ' but has no vm_definitions or host_definitions entry') -%}
    {%- endfor -%}
  {%- endfor -%}
{%- endif -%} {{ {'findings': out | unique | list, 'checked': ns.n} | to_json }}"""

# tasks/monitoring/beszel_desired.yaml: _beszel_desired
BESZEL_DESIRED = r"""{%- set out = [] -%} {%- set od_short = (groups['on_demand'] | default([])) | map('regex_replace', '[.].*$', '') | list -%} {%- for src in [vm_definitions, host_definitions] -%} {%- for key, d in src.items() if d is mapping and (d.beszel | default({})).agent | default('none') != 'none' -%} {%- set proxy = d.proxy | default([]) -%} {%- set proxy = [proxy] if proxy is mapping else proxy -%} {%- set upstream = proxy | selectattr('upstream_ip', 'defined') | map(attribute='upstream_ip') | list | first | default('', true) -%} {%- set off_ok = (d.parked | default(d.beszel.parked | default(false)) | bool)
                 or ((d.vm_hostname | default(key, true) | string).split('.')[0] in od_short) -%}
{%- set alerts = {} -%} {%- for aname, aspec in beszel_alert_defaults.items() -%} {%- set over = (d.beszel.alerts | default({})).get(aname, none) -%} {%- if off_ok and aname == 'Status' -%}{%- set _ = alerts.update({aname: false}) -%} {%- elif over is none -%}{%- set _ = alerts.update({aname: aspec}) -%} {%- elif over is sameas false -%}{%- set _ = alerts.update({aname: false}) -%} {%- else -%}{%- set _ = alerts.update({aname: {'value': over, 'min': aspec.min}}) -%} {%- endif -%} {%- endfor -%} {%- set monitors = [] -%} {%- for m in (beszel_network_monitors | default({})).get(key, []) -%} {%- set _ = monitors.append({'protocol': m.protocol, 'target': m.target, 'port': m.port | default(0) | int,
      'interval': m.interval | default(beszel_network_monitor_interval | default(60)) | int}) -%}
{%- endfor -%} {%- if monitors | length > 0 and (d.beszel.alerts | default({})).get('NetworkMonitorLoss', none) is not sameas false -%} {%- set _ = alerts.update({'NetworkMonitorLoss': beszel_network_monitor_loss | default({'value': 5, 'min': 0})}) -%} {%- endif -%} {%- set _ = out.append({
      'key': key,
      'short': (d.vm_hostname | default(key, true) | string).split('.')[0],
      'name': d.beszel.name | default((d.guacamole | default({})).name | default(key, true), true),
      'address': (d.beszel.address | default(d.vm_ip | default('', true) | string, true)) or upstream,
      'port': beszel_agent_port,
      'alerts': alerts,
      'parked': off_ok,
      'monitors': monitors}) -%}
{%- endfor -%} {%- endfor -%} {{ out | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _pve_json
GUAC_PVE = r"""{% set result = [] %} {% for entry in pve_definitions | dict2items | selectattr('value.guacamole', 'defined') | list %} {% if entry.value.guacamole.protocol | default('ssh') == 'ssh' %} {% set _ = result.append({
  'name': entry.value.guacamole.name,
  'group': entry.value.guacamole.group,
  'protocol': 'ssh',
  'hostname': entry.value.node_ip,
  'user_groups': entry.value.guacamole.user_groups | default([]),
}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _vm_json
GUAC_VM = r"""{% set result = [] %} {% for entry in vm_definitions | dict2items
    | selectattr('value.guacamole', 'defined')
    | rejectattr('value.vm_vlan_tag', 'defined') | list %}
{% if entry.value.guacamole.protocol | default('ssh') == 'ssh' %} {% set _ = result.append({
  'name': entry.value.guacamole.name,
  'group': entry.value.guacamole.group,
  'protocol': 'ssh',
  'hostname': entry.value.vm_hostname,
  'user_groups': entry.value.guacamole.user_groups | default([]),
}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _host_json
GUAC_HOST = r"""{% set result = [] %} {% for entry in host_definitions | dict2items | selectattr('value.guacamole', 'defined') | list %} {% set guac = entry.value.guacamole %} {% if guac.protocol | default('ssh') == 'ssh' %} {% set inv_creds = (_semaphore_inv_creds | default({}))[entry.key] | default({}) %} {% set conn = {
  'name': guac.name,
  'group': guac.group,
  'protocol': 'ssh',
  'hostname': entry.value.vm_hostname,
  'user_groups': guac.user_groups | default([]),
} %} {% set u = guac.username | default(inv_creds.username | default('')) %} {% set p = guac.password | default(inv_creds.password | default('')) %} {% if u %}{% set conn = conn | combine({'username': u}) %}{% endif %} {% if p %}{% set conn = conn | combine({'password': p}) %}{% endif %} {% if guac.command is defined %}{% set conn = conn | combine({'command': guac.command}) %}{% endif %} {% set _ = result.append(conn) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _ssh_connections
GUAC_SSH = r"""{{ (_pve_json | trim | from_json) + (_vm_json | trim | from_json) + (_host_json | trim | from_json) }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _vnc_json
GUAC_VNC = r"""{% set result = [] %} {% for entry in _vnc_vms %} {% set vm_data = _cluster_vms.json.data | default([])
     | selectattr('vmid', 'equalto', entry.value.vm_id | int) | list %}
{% set node_name = vm_data[0].node if vm_data | length > 0 else '' %} {% set node_ip = pve_definitions[node_name].node_ip if node_name in pve_definitions else '' %} {% if node_ip %} {% set _ = result.append({
  'name': entry.value.guacamole.name,
  'group': entry.value.guacamole.group,
  'protocol': 'vnc',
  'hostname': node_ip,
  'port': (5900 + entry.value.vnc_display | int) | string,
  'user_groups': entry.value.guacamole.user_groups | default([]),
}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _container_json
GUAC_CONTAINER = r"""{% set result = [] %} {% for entry in container_definitions | dict2items
     | selectattr('value.guacamole', 'defined')
     | selectattr('value.stack', 'defined') | list %}
{% set target_stack = entry.value.stack %} {% set host_role = stack_roles | dict2items
     | selectattr('value', 'contains', target_stack)
     | map(attribute='key') | first | default('') %}
{% if host_role and host_role in all_definitions %} {% set hostname = all_definitions[host_role].vm_hostname | default('') %} {% if hostname %} {% set guac = entry.value.guacamole %} {% set same_host = (hostname == _guac_host) %} {% set container_name = entry.value.compose.container_name | default(entry.key | replace('_', '-')) if same_host else '' %} {% set mapped_port = guac.port | default('') | string %} {% set ns = namespace(internal_port='') %} {% if same_host and mapped_port %} {% for pm in entry.value.compose.ports | default([]) %} {% set parts = pm | string | regex_replace('/.*', '') | split(':') %} {% if parts | length == 2 and parts[0] == mapped_port %}{% set ns.internal_port = parts[1] %}{% endif %} {% endfor %} {% endif %} {% set conn = {
  'name': guac.name,
  'group': guac.group,
  'protocol': guac.protocol | default('ssh'),
  'hostname': container_name if same_host else hostname,
} %} {% if ns.internal_port %}{% set conn = conn | combine({'port': ns.internal_port}) %} {% elif guac.port is defined %}{% set conn = conn | combine({'port': guac.port | string}) %}{% endif %} {% if guac.password is defined %}{% set conn = conn | combine({'password': guac.password}) %}{% endif %} {% if guac.command is defined %}{% set conn = conn | combine({'command': guac.command}) %}{% endif %} {% set conn = conn | combine({'user_groups': guac.user_groups | default([])}) %} {% set _ = result.append(conn) %} {% endif %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _extra_json
GUAC_EXTRA = r"""{% set result = [] %} {% for item in guacamole_extra_connections %} {% if item.host_ref is defined and item.host_ref not in host_definitions %} {% elif item.vm_ref is defined and item.vm_ref not in vm_definitions %} {% else %} {% set resolved_host = host_definitions[item.host_ref].vm_hostname
     if item.host_ref is defined else
     vm_definitions[item.vm_ref].vm_hostname
     if item.vm_ref is defined else
     item.hostname %}
{% set conn = {
  'name': item.name,
  'group': item.group,
  'protocol': item.protocol | default('ssh'),
  'hostname': resolved_host,
} %} {% if item.port is defined %}{% set conn = conn | combine({'port': item.port | string}) %}{% endif %} {% if item.password is defined %}{% set conn = conn | combine({'password': item.password}) %}{% endif %} {% if item.command is defined %}{% set conn = conn | combine({'command': item.command}) %}{% endif %} {% set conn = conn | combine({'user_groups': item.user_groups | default([])}) %} {% set _ = result.append(conn) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _desired_connections
GUAC_DESIRED = r"""{{ _ssh_connections + (_vnc_json | trim | from_json) + (_container_json | trim | from_json) + (_extra_json | trim | from_json) }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _rewritten
GUAC_REWRITE = r"""{% set result = [] %} {% for conn in _desired_connections %} {% if conn.hostname == _guac_host %} {% set _ = result.append(conn | combine({'hostname': _guac_host_ip})) %} {% else %} {% set _ = result.append(conn) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _parsed
GUAC_CURRENT_GROUPS = r"""{% set result = {} %} {% for line in _current_groups_raw.stdout_lines | default([]) %} {% if '|' in line %} {% set parts = line.split('|') %} {% set _ = result.update({parts[1]: parts[0] | int}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _parsed
GUAC_GROUP_IDS = r"""{% set result = {} %} {% set source = _refreshed_groups_raw.stdout_lines | default(_current_groups_raw.stdout_lines | default([])) %} {% for line in source %} {% if '|' in line %} {% set parts = line.split('|') %} {% set _ = result.update({parts[1]: parts[0] | int}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _parsed
GUAC_CURRENT_CONNECTIONS = r"""{% set result = {} %} {% for line in _current_connections_raw.stdout_lines | default([]) %} {% if '|' in line %} {% set parts = line.split('|') %} {% set _ = result.update({parts[1]: {
  'id': parts[0] | int,
  'protocol': parts[2],
  'group': parts[3],
}}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/sync_guacamole_connections.yaml: _parsed
GUAC_GROUP_USER_GROUPS = r"""{% set result = {} %} {% for conn in _desired_connections %} {% set groups = ((conn.user_groups | default([])) + (guacamole_admin_groups | default([]))) | unique | list %} {% if groups | length > 0 %} {% set existing = result.get(conn.group, []) %} {% set _ = result.update({conn.group: (existing + groups) | unique}) %} {% endif %} {% endfor %} {{ result | to_json }}"""

# tasks/guacamole/guacamole_retire.yaml: _gr_plan
GUAC_RETIRE_PLAN = r"""{%- set own = _gr_def.guacamole | default({}) -%} {%- set conns = [] -%} {%- set mine = [] -%} {%- if own.name is defined -%}
  {%- set _ = conns.append({'name': own.name, 'group': own.group | default(''), 'source': 'definition'}) -%}
  {%- set _ = mine.extend(own.user_groups | default([])) -%}
{%- endif -%} {%- set extras = [] -%} {%- set used = [] -%} {%- for c in guacamole_extra_connections | default([]) -%}
  {%- if (c.host_ref | default('')) == _gr_key or (c.vm_ref | default('')) == _gr_key -%}
    {%- set _ = extras.append(c.name) -%}
    {%- set _ = conns.append({'name': c.name, 'group': c.group | default(''), 'source': 'guacamole.yaml extra entry'}) -%}
    {%- set _ = mine.extend(c.user_groups | default([])) -%}
  {%- else -%}
    {%- set _ = used.extend(c.user_groups | default([])) -%}
  {%- endif -%}
{%- endfor -%} {%- for src in [pve_definitions | default({}), vm_definitions | default({}), host_definitions | default({}), container_definitions | default({})] -%}
  {%- for k, d in src.items() if k != _gr_key and d is mapping and d.guacamole is defined -%}
    {%- set _ = used.extend(d.guacamole.user_groups | default([])) -%}
  {%- endfor -%}
{%- endfor -%} {%- set mine = mine | unique | list -%} {%- set remove = mine | difference(used) | difference(guacamole_admin_groups | default([])) -%} {{ {'conns': conns, 'extras': extras, 'remove': remove, 'keep': mine | difference(remove)} | to_json }}"""

# ── maintain_pve.yaml (Play 5, pool sync), copied verbatim at 5435b69 the same way ──

# maintain_pve.yaml: _no_tag_vmids
POOL_NO_TAG_VMIDS = r"""{{ _vm_configs.results
   | rejectattr('failed', 'equalto', true)
   | selectattr('json.data.net0', 'defined')
   | rejectattr('json.data.net0', 'search', '(?:^|,)tag=\d+(?:,|$)')
   | map(attribute='item.vmid') | map('int')
   | difference(pve_pool_exclude_vmids | default([]) | map('int') | list)
   | list }}"""

# maintain_pve.yaml: _public_hosted_vmids
POOL_PUBLIC_HOSTED_VMIDS = r"""{{ _vm_configs.results
   | rejectattr('failed', 'equalto', true)
   | selectattr('json.data.net0', 'defined')
   | selectattr('json.data.net0', 'search', '(?:^|,)tag=' + pve_pool_public_hosted_vlan | string + '(?:,|$)')
   | map(attribute='item.vmid') | map('int') | list }}"""

# maintain_pve.yaml: _test_vmids
POOL_TEST_VMIDS = r"""{{ _vm_configs.results
   | rejectattr('failed', 'equalto', true)
   | selectattr('json.data.net0', 'defined')
   | selectattr('json.data.net0', 'search', '(?:^|,)tag=' + vault_test_vlan_id | string + '(?:,|$)')
   | map(attribute='item.vmid') | map('int') | list }}"""

# maintain_pve.yaml: _hosted_vmids
POOL_HOSTED_VMIDS = r"""{{ _no_tag_vmids
   | select('ge', pve_pool_hosted_vmid_min)
   | select('le', pve_pool_hosted_vmid_max)
   | list }}"""

# maintain_pve.yaml: _production_vmids
POOL_PRODUCTION_VMIDS = r"""{{ _no_tag_vmids
   | reject('ge', pve_pool_hosted_vmid_min)
   | list
   + _no_tag_vmids
   | select('gt', pve_pool_hosted_vmid_max)
   | list }}"""

# maintain_pve.yaml: _production_new_vmids
POOL_PRODUCTION_NEW_VMIDS = r"""{{ _production_vmids | difference(
     _production_pool.json.data.members | default([])
     | selectattr('type', 'equalto', 'qemu')
     | map(attribute='vmid') | map('int') | list
   ) }}"""

# maintain_pve.yaml: _hosted_new_vmids
POOL_HOSTED_NEW_VMIDS = r"""{{ _hosted_vmids | difference(
     _hosted_pool.json.data.members | default([])
     | selectattr('type', 'equalto', 'qemu')
     | map(attribute='vmid') | map('int') | list
   ) }}"""

# maintain_pve.yaml: _public_hosted_new_vmids
POOL_PUBLIC_HOSTED_NEW_VMIDS = r"""{{ _public_hosted_vmids | difference(
     _public_hosted_pool.json.data.members | default([])
     | selectattr('type', 'equalto', 'qemu')
     | map(attribute='vmid') | map('int') | list
   ) }}"""

# maintain_pve.yaml: _test_new_vmids
POOL_TEST_NEW_VMIDS = r"""{{ _test_vmids | difference(
     _test_pool.json.data.members | default([])
     | selectattr('type', 'equalto', 'qemu')
     | map(attribute='vmid') | map('int') | list
   ) }}"""

# tasks/guacamole/sync_guacamole_connections.yaml before P6-7: the two per-connection psql heredocs (run once per
# item of _desired_connections), now filter_plugins/guacamole.py guac_connections_sql / guac_permissions_sql.
GUAC_CONNECTION_SQL = r"""docker exec -i {{ _guac_container }} psql -U {{ _guac_db_user }} -d {{ _guac_db_name }} <<'ENDSQL'
DO $$
DECLARE
  conn_id INTEGER;
BEGIN
  -- Find existing connection by name (any group)
  SELECT connection_id INTO conn_id
  FROM guacamole_connection
  WHERE connection_name = '{{ item.name }}'
  LIMIT 1;

  IF conn_id IS NOT NULL THEN
    -- Move to correct group and update protocol
    UPDATE guacamole_connection
    SET parent_id = {{ _group_ids[item.group] }}, protocol = '{{ item.protocol }}'
    WHERE connection_id = conn_id;
  ELSE
    -- Create new connection
    INSERT INTO guacamole_connection (connection_name, parent_id, protocol)
    VALUES ('{{ item.name }}', {{ _group_ids[item.group] }}, '{{ item.protocol }}');

    SELECT connection_id INTO conn_id
    FROM guacamole_connection
    WHERE connection_name = '{{ item.name }}'
      AND parent_id = {{ _group_ids[item.group] }};
  END IF;

  -- Clear existing parameters and re-insert
  DELETE FROM guacamole_connection_parameter WHERE connection_id = conn_id;

  -- Hostname
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'hostname', '{{ item.hostname }}');

  -- Port
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'port', '{{ item.port | default("22" if item.protocol == "ssh" else "5900") }}');

  {% if item.protocol == 'ssh' %}
  -- SSH defaults
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'username', '{{ item.username | default(guacamole_ssh_defaults.username) }}');

  {% if item.password | default('') %}
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'password', '{{ item.password }}');
  {% else %}
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'private-key', '{{ _ssh_private_key_sql }}');
  {% endif %}

  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'enable-sftp', '{{ guacamole_ssh_defaults.enable_sftp | string | lower }}');

  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'sftp-root-directory', '{{ guacamole_ssh_defaults.sftp_root_directory }}');

  {% if item.command | default('') %}
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'command', '{{ item.command }}');
  {% endif %}
  {% endif %}

  {% if item.protocol == 'vnc' %}
  {% if item.password | default('') %}
  INSERT INTO guacamole_connection_parameter (connection_id, parameter_name, parameter_value)
  VALUES (conn_id, 'password', '{{ item.password }}');
  {% endif %}
  {% endif %}

END $$;
ENDSQL
"""

GUAC_PERMISSION_SQL = r"""docker exec -i {{ _guac_container }} psql -U {{ _guac_db_user }} -d {{ _guac_db_name }} <<'ENDSQL'
DO $$
DECLARE
  conn_id INTEGER;
BEGIN
  SELECT connection_id INTO conn_id
  FROM guacamole_connection
  WHERE connection_name = '{{ item.name }}'
    AND parent_id = {{ _group_ids[item.group] }};

  IF conn_id IS NULL THEN
    RAISE NOTICE 'Connection not found: {{ item.name }}';
    RETURN;
  END IF;

  {% set declared = ((item.user_groups | default([])) + (guacamole_admin_groups | default([]))) | unique | list %}
  {% if declared | length > 0 %}
  -- Remove stale USER_GROUP READ permissions
  DELETE FROM guacamole_connection_permission
  WHERE connection_id = conn_id AND permission = 'READ'
    AND entity_id IN (
      SELECT entity_id FROM guacamole_entity WHERE type = 'USER_GROUP'
    )
    AND entity_id NOT IN (
      SELECT entity_id FROM guacamole_entity
      WHERE type = 'USER_GROUP'
        AND name IN ({{ declared | map('regex_replace', '^(.*)$', "'\1'") | join(',') }})
    );

  -- Insert declared permissions
  INSERT INTO guacamole_connection_permission (entity_id, connection_id, permission)
  SELECT e.entity_id, conn_id, 'READ'
  FROM guacamole_entity e
  WHERE e.type = 'USER_GROUP'
    AND e.name IN ({{ declared | map('regex_replace', '^(.*)$', "'\1'") | join(',') }})
  ON CONFLICT DO NOTHING;
  {% else %}
  -- No user groups declared — remove all USER_GROUP READ permissions
  DELETE FROM guacamole_connection_permission
  WHERE connection_id = conn_id AND permission = 'READ'
    AND entity_id IN (
      SELECT entity_id FROM guacamole_entity WHERE type = 'USER_GROUP'
    );
  {% endif %}
END $$;
ENDSQL
"""
