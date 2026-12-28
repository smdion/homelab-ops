# Shortcuts for working on the repo. Nothing here touches a live system or the vault file.
#
#   make venv         a .venv with the tool versions CI uses (needs uv); `make check` picks it up by itself
#   make check        everything CI runs, side by side, in a scratch copy of the working tree
#   make lint tests   one or more of its steps: ruff tests shell inventory repo syntax lint
#   make generate     rewrite the generated files: definitions, then the host step lists

STEPS := ruff tests shell inventory repo syntax lint
PYTHON := $(if $(wildcard .venv/bin/python3),.venv/bin/python3,python3)

.PHONY: check venv generate $(STEPS)

check:
	@scripts/ci.sh local

$(STEPS):
	@scripts/ci.sh local $@

generate:
	$(PYTHON) scripts/gen_definitions.py
	PATH="$(abspath .venv/bin):$$PATH" $(PYTHON) scripts/gen_host_steps.py

# The collections are only fetched when Ansible cannot find one of them (Galaxy is not always up).
venv:
	uv venv --python 3.14 .venv
	VIRTUAL_ENV="$(abspath .venv)" uv pip install -r .github/requirements-ci.txt -r requirements.txt
	.venv/bin/ansible-galaxy collection install -r galaxy-requirements.yaml -p ~/.ansible/collections
