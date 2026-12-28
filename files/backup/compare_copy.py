#!/usr/bin/env python3
"""Read a part of a backup copy back and compare it with its source, byte for byte. Changes nothing.

backup_offline.yaml runs it on the unRAID host after the sync to the Synology, while that is still on. rsync decides by
size and date, so a file that went bad on either side since it was copied keeps looking fine; only reading it tells.

Every file belongs to one of `parts` parts by the checksum of its name, and a run reads one part, so `parts` weekly runs
read everything once. A file that changed after `since` (the start of the sync) may differ rightly and is skipped.
`seconds` caps the run: it ends early and says so (`complete` false), which is not a problem by itself.

Usage: compare_copy.py '<json>' with source_base, copy_base, shares, exclude, part, parts, since, seconds
Prints one JSON object: files, bytes, skipped, complete, problem_count, problems (the first 20). Exit 0 unless it broke.
"""

import json
import os
import sys
import time
import zlib

BLOCK = 4 * 1024 * 1024


def names(source_base, share, exclude):
    """The regular files of a share, relative to source_base, without the excluded directories."""
    def broken(error):
        raise error

    top = os.path.join(source_base, share, '')   # the trailing slash follows a share that is itself a symlink
    for folder, dirs, files in os.walk(top, onerror=broken):
        inside = os.path.join(share, os.path.relpath(folder, top)) if folder != top else share
        dirs[:] = sorted(d for d in dirs if os.path.join(inside, d) not in exclude)
        for name in sorted(files):
            if not os.path.islink(os.path.join(folder, name)):
                yield os.path.join(inside, name)


def same(source, copy):
    """True when both files hold the same bytes. The copy is read from the NAS, not from this host's memory."""
    with open(source, 'rb') as a, open(copy, 'rb') as b:
        os.posix_fadvise(b.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        while True:
            x, y = a.read(BLOCK), b.read(BLOCK)
            if x != y:
                return False
            if not x:
                return True


def changed_since(path, since):
    """Written, moved or deleted after the sync started."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return True
    return max(info.st_mtime, info.st_ctime) >= since


def compare(source_base, copy_base, shares, exclude, part, parts, since, seconds):
    end = time.monotonic() + seconds
    out = {'files': 0, 'bytes': 0, 'skipped': 0, 'complete': True}
    problems = []
    for share in shares:
        for name in names(source_base, share, set(exclude)):
            if zlib.crc32(os.fsencode(name)) % parts != part:
                continue
            if time.monotonic() >= end:
                out['complete'] = False
                break
            source, copy = os.path.join(source_base, name), os.path.join(copy_base, name)
            if changed_since(source, since):
                out['skipped'] += 1
                continue
            out['files'] += 1
            try:
                problem = None if same(source, copy) else 'differs'
                out['bytes'] += os.path.getsize(source)
            except FileNotFoundError:
                problem = 'missing'
            except OSError as error:
                problem = 'cannot be read (%s)' % error.strerror
            # Looked at again: it may have been changed or deleted while it was being read.
            if problem and changed_since(source, since):
                out['files'] -= 1
                out['skipped'] += 1
            elif problem:
                problems.append('%s: %s' % (name, problem))
        if not out['complete']:
            break
    return dict(out, problem_count=len(problems), problems=problems[:20])


if __name__ == '__main__':
    print(json.dumps(compare(**json.loads(sys.argv[1]))))
