"""filter_plugins/vm_image.py: which image a VM restore takes, and what a swap may touch."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location('vm_image', ROOT / 'filter_plugins/vm_image.py')
vi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vi)

DAY = 86400
T0 = 1798614015      # 2026-12-30 01:00:15 in Chicago


def _image(ctime, vmid=400, state='ok', **kw):
    e = {'volid': 'pbs:backup/vm/%s/%s' % (vmid, ctime), 'vmid': vmid, 'ctime': ctime, 'size': 100, 'subtype': 'qemu'}
    if state:
        e['verification'] = {'state': state}
    e.update(kw)
    return e


def test_takes_the_newest_image_of_this_vm():
    got = vi.vm_image([_image(T0 - DAY), _image(T0), _image(T0 + DAY, vmid=401)], '400')
    assert got['volid'] == 'pbs:backup/vm/400/%d' % T0
    assert got['stamp'] == '2026-12-30_010015' and got['verified'] is True
    assert got['days'] == ['2026-12-30_010015', '2026-12-29_010015']


def test_skips_a_failed_and_an_unfinished_image_and_says_so():
    got = vi.vm_image([_image(T0 - DAY, state=''), _image(T0, state='failed'), _image(T0 + DAY, size=None)], 400)
    assert got['stamp'] == '2026-12-29_010015' and got['verified'] is False
    assert got['unusable'] == ['2026-12-31_010015 (its backup did not finish)',
                               '2026-12-30_010015 (its verification failed)']


@pytest.mark.parametrize('wanted,stamp', [('2026-12-29', '2026-12-29_010015'), ('2026-12-30_010015', '2026-12-30_010015'),
                                          ('2026-12-28', ''), ('2026-12', '')])
def test_takes_the_day_that_was_asked_for_or_none(wanted, stamp):
    assert vi.vm_image([_image(T0), _image(T0 - DAY)], 400, wanted)['stamp'] == stamp


def test_reads_the_settings_without_comments_and_snapshots():
    raw = 'name: core\nnet0: virtio=02:00:00:00:03:00,bridge=vmbr0\n#qmdump#map:scsi0:x\n\n[before]\nname: old\n'
    assert vi.vm_image_config(raw) == {'name': 'core', 'net0': 'virtio=02:00:00:00:03:00,bridge=vmbr0'}


def test_pulls_and_plugs_every_cable_and_keeps_the_addresses():
    cfg = {'net0': 'virtio=02:00:00:00:03:00,bridge=vmbr0,link_down=0', 'net12': 'e1000=AA,bridge=x,tag=5', 'name': 'a',
           'netfoo': 'x'}
    down = vi.vm_nets(cfg, False)
    assert down == {'net0': 'virtio=02:00:00:00:03:00,bridge=vmbr0,link_down=1', 'net12': 'e1000=AA,bridge=x,tag=5,link_down=1'}
    assert vi.vm_live_nets(cfg) == ['net0', 'net12'] and vi.vm_live_nets(down) == []
    assert vi.vm_nets(down, True) == {'net0': 'virtio=02:00:00:00:03:00,bridge=vmbr0', 'net12': 'e1000=AA,bridge=x,tag=5'}


@pytest.mark.parametrize('taken,number', [([401], 400), ([400], 450), ([400, 450, '451'], 452),
                                          ([400] + list(range(450, 500)), 0)])
def test_the_restored_vm_gets_its_own_number_or_a_free_one_beside_it(taken, number):
    assert vi.vm_beside_id('400', [{'vmid': n} for n in taken]) == number


def _vm(vmid, name, status='stopped', **kw):
    return dict({'vmid': vmid, 'name': name, 'type': 'qemu', 'status': status, 'node': 'n1'}, **kw)


def test_swap_plan_there_and_back():
    guests = [_vm(400, 'core', 'running'), _vm(450, 'core-restored'), _vm(401, 'apps', 'running')]
    plan = vi.vm_swap_plan(guests, 'core', '450')
    assert (plan['old']['vmid'], plan['new']['vmid'], plan['refuse']) == (400, 450, '')
    guests = [_vm(400, 'core-broken'), _vm(450, 'core', 'running')]
    plan = vi.vm_swap_plan(guests, 'core', 400)
    assert (plan['old']['vmid'], plan['new']['vmid'], plan['refuse']) == (450, 400, '')


def test_swap_plan_when_the_vm_is_gone():
    plan = vi.vm_swap_plan([_vm(400, 'core-restored')], 'core', 400)
    assert plan['old'] == {} and plan['new']['vmid'] == 400 and not plan['refuse']


@pytest.mark.parametrize('guests,to,why', [
    ([_vm(400, 'core')], 450, 'there is no VM 450'),
    ([_vm(400, 'core', 'running')], 400, 'already is core'),
    ([_vm(400, 'core'), _vm(401, 'apps')], 401, 'called apps, not core-restored or core-broken'),
    ([_vm(400, 'core'), _vm(450, 'core-restored', 'running')], 450, 'is running'),
    ([_vm(400, 'core'), _vm(403, 'core'), _vm(450, 'core-restored')], 450, 'more than one VM'),
    ([_vm(400, 'core'), _vm(450, 'core-restored', type='lxc')], 450, 'there is no VM 450'),
])
def test_swap_plan_refuses(guests, to, why):
    assert why in vi.vm_swap_plan(guests, 'core', to)['refuse']
