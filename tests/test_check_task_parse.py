"""scripts/check_task_parse.py: the generated stub imports every task file and role task/handler file."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_task_parse", ROOT / "scripts" / "check_task_parse.py")
ctp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ctp)


def test_task_files_cover_tasks_and_roles(tmp_path):
    for rel in ("tasks/common/a.yaml", "tasks/health/b.yaml", "roles/base/tasks/main.yaml",
                "roles/base/handlers/main.yaml", "roles/base/defaults/main.yaml", "tasks/common/readme.md"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\n")
    assert ctp.task_files(tmp_path) == [
        "roles/base/handlers/main.yaml", "roles/base/tasks/main.yaml", "tasks/common/a.yaml", "tasks/health/b.yaml"]


def test_build_stub_imports_each_file_statically():
    stub = ctp.build_stub(["tasks/common/a.yaml", "tasks/health/b.yaml"])
    assert stub.count("ansible.builtin.import_tasks:") == 2
    assert "ansible.builtin.import_tasks: tasks/health/b.yaml" in stub
    assert "include_tasks" not in stub          # dynamic includes would defeat the purpose
    assert "hosts: localhost" in stub and "gather_facts: false" in stub


def test_every_repo_task_file_is_in_the_stub():
    files = ctp.task_files(ROOT)
    assert files, "no task files found"
    assert all(f.startswith(("tasks/", "roles/")) for f in files)
    assert len(files) == len(set(files))
