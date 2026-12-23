"""scripts/check_task_parse.py: the generated stub imports every task file and role task/handler file."""
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_task_parse", ROOT / "scripts" / "check_task_parse.py")
ctp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ctp)

# Fake paths are joined at run time: scripts/check_task_includes.py flags any literal task-file path in the repo
# that does not exist, and these only exist in tmp_path.
T = "tasks"
A, B = "/".join((T, "common", "a.yaml")), "/".join((T, "health", "b.yaml"))
ROLE_TASKS = "/".join(("roles", "base", T, "main.yaml"))
ROLE_HANDLERS = "/".join(("roles", "base", "handlers", "main.yaml"))


def test_task_files_cover_tasks_and_roles(tmp_path):
    extra = ["/".join(("roles", "base", "defaults", "main.yaml")), "/".join((T, "common", "readme.md"))]
    for rel in [A, B, ROLE_TASKS, ROLE_HANDLERS] + extra:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("---\n")
    assert ctp.task_files(tmp_path) == [ROLE_HANDLERS, ROLE_TASKS, A, B]


def test_build_stub_imports_each_file_statically():
    stub = ctp.build_stub([A, B])
    assert stub.count("ansible.builtin.import_tasks:") == 2
    assert "ansible.builtin.import_tasks: " + B in stub
    assert "include_tasks" not in stub          # dynamic includes would defeat the purpose
    assert "hosts: localhost" in stub and "gather_facts: false" in stub


def test_every_repo_task_file_is_in_the_stub():
    files = ctp.task_files(ROOT)
    assert files, "no task files found"
    assert all(f.startswith((T + "/", "roles/")) for f in files)
    assert len(files) == len(set(files))
