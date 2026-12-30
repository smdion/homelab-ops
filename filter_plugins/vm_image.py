"""Restore a whole VM from its nightly Proxmox image: which image, beside which VM, and what a swap changes.

Used by tasks/pve/restore_vm_image.yaml and tasks/pve/swap_restored_vm.yaml (restore_vm.yaml). These filters only decide;
the task files do the Proxmox API calls. The names tell the VMs of a restore apart:

    core            the VM that runs (its name in vars/definitions/hosts.yaml)
    core-restored   an image restored beside it: off, without autostart, network cables pulled
    core-broken     the VM a swap took out: the same three, until the owner deletes it

Pure Python with no Ansible imports.
"""

import re
from datetime import datetime
from zoneinfo import ZoneInfo

TIMEZONE = ZoneInfo('America/Chicago')    # the same as filter_plugins/backup_names.py
ASIDE = ('restored', 'broken')
NET_RE = re.compile(r'^net[0-9]+$')


def _stamp(ctime):
    return datetime.fromtimestamp(int(ctime), TIMEZONE).strftime('%Y-%m-%d_%H%M%S')


def vm_image(content, vmid, wanted=''):
    """The image to restore: the newest usable one, or the newest usable one of the day (or stamp) in ``wanted``.

    content -- GET /nodes/<node>/storage/<pbs>/content?content=backup: [{volid, vmid, ctime, size, subtype, verification}]
    Not usable: an image without a size (its backup did not finish) and one whose verification failed.

    Returns {volid, stamp, size, verified, unusable: [text], days: [stamps of the usable ones, newest first]}; volid is
    '' when there is none.
    """
    usable, unusable = [], []
    for e in content:
        if str(e.get('vmid')) != str(vmid) or e.get('subtype', 'qemu') != 'qemu':
            continue
        state = (e.get('verification') or {}).get('state', '')
        if not e.get('size'):
            unusable.append('%s (its backup did not finish)' % _stamp(e['ctime']))
        elif state == 'failed':
            unusable.append('%s (its verification failed)' % _stamp(e['ctime']))
        else:
            usable.append({'volid': e['volid'], 'stamp': _stamp(e['ctime']), 'size': int(e['size']),
                           'verified': state == 'ok'})
    usable.sort(key=lambda i: i['stamp'], reverse=True)
    wanted = str(wanted or '').strip()
    hits = [i for i in usable if not wanted or i['stamp'] == wanted or i['stamp'].split('_')[0] == wanted]
    picked = hits[0] if hits else {'volid': '', 'stamp': '', 'size': 0, 'verified': False}
    return dict(picked, unusable=sorted(unusable, reverse=True), days=[i['stamp'] for i in usable])


def vm_image_config(raw):
    """The settings inside an image (GET /nodes/<node>/vzdump/extractconfig) as a dict, without snapshots."""
    out = {}
    for line in str(raw).splitlines():
        if line.startswith('['):
            break
        key, sep, value = line.partition(':')
        if sep and not line.startswith('#'):
            out[key.strip()] = value.strip()
    return out


def vm_nets(config, up):
    """The network cards of a VM config with the cable plugged in (up) or pulled: {net0: '<card>[,link_down=1]'}."""
    out = {}
    for key, value in config.items():
        if NET_RE.match(key):
            parts = [p for p in str(value).split(',') if not p.startswith('link_down=')]
            out[key] = ','.join(parts + ([] if up else ['link_down=1']))
    return out


def vm_live_nets(config):
    """The network cards of a VM config that are plugged in. Anything but link_down=1 counts as plugged in."""
    return sorted(k for k, v in config.items() if NET_RE.match(k) and 'link_down=1' not in str(v).split(','))


def vm_beside_id(vmid, guests):
    """The number for the restored VM: its own when no guest holds it (nothing to renumber afterwards), else the first
    free one from 50 up in the same hundred (400 -> 450), so the pools and backups by number still fit. 0: none free."""
    taken = {int(g['vmid']) for g in guests}
    vmid = int(vmid)
    if vmid not in taken:
        return vmid
    base = vmid - vmid % 100
    return next((n for n in range(base + 50, base + 100) if n not in taken), 0)


def vm_free_slot(guests, base, count):
    """The first test slot no guest holds (VM or container, running or not). 0: none free."""
    taken = {int(g['vmid']) for g in guests}
    return next((n for n in range(int(base), int(base) + int(count)) if n not in taken), 0)


def vm_swap_plan(guests, name, swap_to):
    """What a swap to VM ``swap_to`` does: {old: guest or {}, new: guest or {}, refuse: why not, or ''}.

    guests -- GET /cluster/resources?type=vm. old is the VM that holds the name now; {} when there is none: it is lost, or
    an earlier swap stopped halfway. Such a swap may have named the new one already and not started it.
    """
    allowed = [name] + ['%s-%s' % (name, a) for a in ASIDE]
    vms = [g for g in guests if g.get('type') == 'qemu']
    named = [g for g in vms if g.get('name') == name]
    new = next((g for g in vms if str(g['vmid']) == str(swap_to)), {})
    old = next((g for g in named if g is not new), {})
    refuse = ''
    if len(named) > 1:
        refuse = 'more than one VM is called %s (%s)' % (name, ', '.join(str(g['vmid']) for g in named))
    elif not new:
        refuse = 'there is no VM %s' % swap_to
    elif new.get('name') == name and new.get('status') == 'running':
        refuse = 'VM %s already is %s, and runs' % (swap_to, name)
    elif new.get('name') not in allowed:
        refuse = 'VM %s is called %s, not %s' % (swap_to, new.get('name', '(unnamed)'), ' or '.join(allowed[1:]))
    elif new.get('status') != 'stopped':
        refuse = 'VM %s (%s) is %s, and must be off before it gets the network' % (swap_to, new['name'],
                                                                                 new.get('status', 'in an unknown state'))
    return {'old': old, 'new': new, 'refuse': refuse}


class FilterModule(object):
    def filters(self):
        return {
            'vm_image': vm_image,
            'vm_image_config': vm_image_config,
            'vm_nets': vm_nets,
            'vm_live_nets': vm_live_nets,
            'vm_beside_id': vm_beside_id,
            'vm_free_slot': vm_free_slot,
            'vm_swap_plan': vm_swap_plan,
        }
