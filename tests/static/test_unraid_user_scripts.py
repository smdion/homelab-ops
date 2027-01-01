"""The User Scripts entries in hosts.yaml and the job files they name (deploy_unraid_user_scripts.yaml) agree."""

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'filter_plugins'))
import definitions  # noqa: E402

JOBS = ROOT / 'vars' / 'configs' / 'jobs' / 'user_scripts'
ENTRIES = {(host, name): entry for host, entries in definitions.load()['unraid_host_user_scripts'].items()
           for name, entry in entries.items()}


def job_file(name):
    return yaml.safe_load((JOBS / f'{name}.yaml').read_text())['user_script_job']


def test_every_entry_names_a_file_or_a_job_that_exists():
    missing = [key for key, entry in ENTRIES.items()
               if not ((ROOT / entry['src']) if 'src' in entry else JOBS / f"{entry['job']}.yaml").is_file()]
    assert ENTRIES and not missing


@pytest.mark.parametrize('name', sorted(p.stem for p in JOBS.glob('*.yaml')))
def test_a_job_and_hosts_yaml_list_the_same_entries(name):
    """An entry only in the job would be deployed without a schedule anyone checks; one only in hosts.yaml, never."""
    in_hosts = {key[1] for key, entry in ENTRIES.items() if entry.get('job') == name}
    assert set(job_file(name)['entries']) == in_hosts


@pytest.mark.parametrize('name', sorted(p.stem for p in JOBS.glob('*.yaml')))
def test_the_files_a_job_copies_exist(name):
    job = job_file(name)
    sources = [f['src'] for f in job['files'] + job.get('templates', [])]
    assert sources and not [src for src in sources if not (ROOT / src).is_file()]
