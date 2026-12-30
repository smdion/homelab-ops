"""What the weekly run to the Synology did (backup_offline.yaml): one alert for the whole run, one log row per folder.

It used to send one alert per folder with "0.0 MB" for a folder without changes (owner, 2026-12-30).

Pure Python with no Ansible imports.

Usage (Ansible):
    {{ _sync_results | offline_folders }}              [{name, ok, mb, text}], one per folder
    {{ folders | offline_alert(vm_images, copy_check, synology, sync_failed, seconds, started) }}
                                                       {ok, detail, fields} for tasks/common/notify.yaml
"""

import re

_TRANSFERRED = re.compile(r'Total transferred file size: ([\d,]+)')
_RSYNC_ERROR = re.compile(r'^(rsync|rsync error|IO error|file has vanished)')
_MIB = 1024 * 1024


def _size(count):
    """Bytes as text, in the units PBS uses for the VM images."""
    if count >= 1024 * _MIB:
        return '%.1f GiB' % (count / 1024 / _MIB)
    if count >= _MIB:
        return '%.1f MiB' % (count / _MIB)
    return 'under 1 MiB'


def offline_folders(results):
    """The looped rsync results ({item, rc, stdout}) as [{name, ok, mb, text}]; text says what was copied or why not."""
    out = []
    for r in results or []:
        stdout, rc = str(r.get('stdout') or ''), r.get('rc', 1)
        found = _TRANSFERRED.search(stdout)
        count = int(found.group(1).replace(',', '')) if found else 0
        if rc == 0:
            text = _size(count) + ' copied' if count else 'nothing new'
        elif 'GUARD:' in stdout:
            text = 'not copied: the source is empty or far smaller than the offline copy'
        else:
            errors = [line for line in stdout.splitlines() if _RSYNC_ERROR.search(line)]
            text = 'not copied completely, rsync exit code %s: %s' % (rc, (errors or ['no message'])[-1][:300])
        out.append({'name': r['item'], 'ok': rc == 0, 'mb': round(count / _MIB, 2), 'text': text})
    return out


def _duration(seconds):
    minutes = max(int(round(seconds / 60)), 1)
    return '%d h %d min' % divmod(minutes, 60) if minutes >= 60 else '%d min' % minutes


def offline_alert(folders, vm_images, copy_check, synology, sync_failed, seconds, started):
    """The alert of the run.

    vm_images   {ok, detail} (_pbs_copy), or {} when that step was left out or never reached
    copy_check  {ok, detail}, or {} when nothing was read back
    synology    {ok, detail}: did it go off, or why not
    sync_failed a step of the file copy failed (also one before or after the folders themselves)
    """
    bad = ['folder ' + f['name'] for f in folders if not f['ok']]
    problems = []
    if bad:
        problems.append('not copied: ' + ', '.join(bad))
    elif sync_failed:
        problems.append('a step after the folders failed' if folders else 'stopped before the first folder, no folder copied')
    if vm_images and not vm_images['ok']:
        problems.append('the VM images went wrong')
    if copy_check and not copy_check['ok']:
        problems.append('the offline copy is not the same as the source')
    if not synology['ok']:
        problems.append('the Synology did not switch off')

    fields = [(f['ok'], f['name'], f['text'], True) for f in folders]
    if vm_images:
        fields.append((vm_images['ok'], 'VM images', vm_images['detail'], False))
    if copy_check:
        fields.append((copy_check['ok'], 'Files read back', copy_check['detail'], False))
    fields.append((synology['ok'], 'Synology', synology['detail'], False))
    done = '%d folders' % len(folders) + (' and the VM images' if vm_images else '') + ' are up to date'
    return {
        'ok': not problems,
        'detail': '; '.join(problems) or done,
        'fields': [{'name': ('✅ ' if ok else '❌ ') + name, 'value': value, 'inline': inline}
                   for ok, name, value, inline in fields]
        + [{'name': 'Duration', 'value': '%s, started at %s' % (_duration(seconds), started), 'inline': False}],
    }


class FilterModule(object):
    def filters(self):
        return {'offline_folders': offline_folders, 'offline_alert': offline_alert}
