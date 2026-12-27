"""files/sabnzbd/completed_download_cleaner.py: the safety model (active and young entries are never touched),
--dry-run deletes nothing and posts nothing, and the Discord embed stays within Discord's limits."""
import importlib.util
import json
import os
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('cdc', ROOT / 'files' / 'sabnzbd' / 'completed_download_cleaner.py')
cdc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cdc)


def _entry(base, name, age_hours, is_dir=True, size=10):
    p = base / name
    if is_dir:
        p.mkdir()
        (p / 'f.bin').write_bytes(b'x' * size)
    else:
        p.write_bytes(b'x' * size)
    t = time.time() - age_hours * 3600
    os.utime(p, (t, t))
    return p


def _setup(tmp_path, monkeypatch, active):
    complete = tmp_path / 'complete'
    complete.mkdir()
    _entry(complete, 'Old.Done', 48)
    _entry(complete, 'Old.File.mkv', 48, is_dir=False)
    _entry(complete, 'Still.Queued', 48)
    _entry(complete, 'Too.Young', 1)
    cfg = tmp_path / 'cfg.json'
    cfg.write_text(json.dumps({
        'sonarr_url': 's', 'sonarr_key': 'k', 'radarr_url': 'r', 'radarr_key': 'k',
        'complete_dir': str(complete), 'min_age_hours': '6',
        'discord': {'webhook_id': 'i', 'webhook_token': 't'}}))
    monkeypatch.setattr(cdc, 'queue_titles', lambda url, key: active if url == 's' else set())
    posts = []
    monkeypatch.setattr(cdc, 'discord_notify', lambda style, deleted: posts.append(deleted))
    return complete, cfg, posts


def test_deletes_only_old_untracked_entries(tmp_path, monkeypatch):
    complete, cfg, posts = _setup(tmp_path, monkeypatch, {'Still.Queued'})
    assert cdc.main(['--config', str(cfg)]) == 0
    assert sorted(p.name for p in complete.iterdir()) == ['Still.Queued', 'Too.Young']
    assert [sorted(n for n, _ in posts[0])] == [['Old.Done', 'Old.File.mkv']]


def test_dry_run_deletes_and_posts_nothing(tmp_path, monkeypatch, capsys):
    complete, cfg, posts = _setup(tmp_path, monkeypatch, {'Still.Queued'})
    assert cdc.main(['--config', str(cfg), '--dry-run']) == 0
    assert len(list(complete.iterdir())) == 4
    assert posts == []
    assert 'Would delete 2 leftover entries, skipped 1 still-active, 1 too young' in capsys.readouterr().out


def test_nothing_to_delete_posts_nothing(tmp_path, monkeypatch):
    complete, cfg, posts = _setup(tmp_path, monkeypatch, {'Still.Queued', 'Old.Done', 'Old.File.mkv'})
    cdc.main(['--config', str(cfg)])
    assert posts == []


def test_embed_shape_and_limits():
    deleted = [('Release.Name.%03d.%s' % (i, 'x' * 120), 10**9) for i in range(40)]
    e = cdc.build_embed({'author': 'liberty', 'icon': 'i', 'thumbnail': 't', 'color_success': 32768}, deleted)
    assert e['title'] == 'Downloads Cleanup'
    assert e['description'].startswith('Successful — removed 40 leftover download folder(s) (40.0 GB)')
    assert e['color'] == 32768 and e['author'] == {'name': 'liberty', 'icon_url': 'i'}
    assert len(e['fields']) == 1 and len(e['fields'][0]['value']) <= cdc.FIELD_MAX


def test_repo_script_holds_no_secret():
    text = (ROOT / 'files' / 'sabnzbd' / 'completed_download_cleaner.py').read_text()
    assert 'discord.com/api/webhooks/' in text  # only the URL template
    import re
    assert not re.search(r'\b[0-9a-f]{32}\b', text)
