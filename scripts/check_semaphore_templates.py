#!/usr/bin/env python3
"""Fail if a playbook has no entry in the Semaphore template registry, or the registry is inconsistent.

Semaphore templates are IaC: vars/configs/semaphore_templates.yaml is the single source (see the header of that file and
deploy_semaphore_templates.yaml). Every playbook with a `# Category:` header must appear in it as some template's
`playbook:`, unless it is listed in EXEMPT with a reason. Also checks the registry itself: unique names, `Verb — Target
[Detail]` naming, one job per playbook and login (or a reason in OWN_JOB), schedule entries (a paused one,
`active: false`, must carry a `paused_reason`), form fields (`survey`; every option in a playbook's header has one, or a
reason in NO_FIELD), and the project objects (plan PR 21: keys,
repositories, views, inventories, environments): unique names, no field that could hold secret material, every
environment used, and every reference resolves, including each template's view, inventory and environment.

Usage: python3 scripts/check_semaphore_templates.py     (exit 1 with a list when something is wrong)
"""
import glob
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "filter_plugins"))
import definitions  # noqa: E402

EXEMPT = {}

# Project objects (plan PR 21): registry key -> (naming field, allowed fields). The allowed lists are closed on
# purpose: keys and environment secrets hold NAMES only, so a field that could carry key material or a secret value
# (secret, private_key, password, value, ...) is refused rather than silently committed.
OBJECT_SECTIONS = {
    "semaphore_keys": ("name", {"name", "type"}),
    "semaphore_repositories": ("name", {"name", "git_url", "git_branch", "ssh_key"}),
    "semaphore_views": ("title", {"title", "position"}),
    "semaphore_inventories": ("name", {"name", "type", "inventory", "ssh_key", "become_key", "repository"}),
    "semaphore_environments": ("name", {"name", "json", "env", "secrets"}),
}
KEY_TYPES = {"ssh", "login_password", "none", "string"}
ENV_SECRET_FIELDS = {"name", "type"}
ENV_SECRET_TYPES = {"var", "env"}


def object_problems(reg):
    """The registry's project objects: every section present, names unique, fields closed (no secret material), every
    reference resolves (inventory/repository keys, inventory repository, the vault key, and each template's view,
    inventory and environment). Returns a list of problem strings."""
    problems = []
    names = {}
    for section, (field, allowed) in OBJECT_SECTIONS.items():
        entries = reg.get(section)
        if not isinstance(entries, list) or not entries:
            problems.append(f"{section}: missing or empty (the sync compares it with live)")
            names[section] = set()
            continue
        seen = set()
        for e in entries:
            n = e.get(field) if isinstance(e, dict) else None
            if not n:
                problems.append(f"{section}: an entry has no {field}")
                continue
            if n in seen:
                problems.append(f"{section}: duplicate {field} {n!r}")
            seen.add(n)
            unknown = set(e) - allowed
            if unknown:
                problems.append(f"{section} {n}: field(s) not allowed {', '.join(sorted(unknown))} "
                                f"(allowed: {', '.join(sorted(allowed))}; never secret material)")
        names[section] = seen
    keys, repos = names["semaphore_keys"], names["semaphore_repositories"]
    for k in reg.get("semaphore_keys") or []:
        if isinstance(k, dict) and k.get("type") not in KEY_TYPES:
            problems.append(f"semaphore_keys {k.get('name')}: type {k.get('type')!r} not one of {sorted(KEY_TYPES)}")
    for r in reg.get("semaphore_repositories") or []:
        if isinstance(r, dict) and r.get("ssh_key") not in keys:
            problems.append(f"semaphore_repositories {r.get('name')}: unknown ssh_key {r.get('ssh_key')!r}")
    for v in reg.get("semaphore_views") or []:
        if isinstance(v, dict) and not isinstance(v.get("position"), int):
            problems.append(f"semaphore_views {v.get('title')}: position must be an integer")
    for i in reg.get("semaphore_inventories") or []:
        if not isinstance(i, dict):
            continue
        for f in ("type", "inventory"):
            if not i.get(f):
                problems.append(f"semaphore_inventories {i.get('name')}: no {f}")
        for f in ("ssh_key", "become_key"):
            if i.get(f) is not None and i[f] not in keys:
                problems.append(f"semaphore_inventories {i.get('name')}: unknown {f} {i[f]!r}")
        if i.get("repository") is not None and i["repository"] not in repos:
            problems.append(f"semaphore_inventories {i.get('name')}: unknown repository {i['repository']!r}")
    for e in reg.get("semaphore_environments") or []:
        if not isinstance(e, dict):
            continue
        for f in ("json", "env"):
            if f in e and not isinstance(e[f], dict):
                problems.append(f"semaphore_environments {e.get('name')}: {f} must be a mapping")
        if "json" not in e:
            problems.append(f"semaphore_environments {e.get('name')}: no json (use {{}} for none)")
        for s in e.get("secrets") or []:
            if not isinstance(s, dict) or set(s) != ENV_SECRET_FIELDS or s.get("type") not in ENV_SECRET_TYPES:
                problems.append(f"semaphore_environments {e.get('name')}: a secret must be exactly "
                                f"{{name, type: var|env}} (names only, never the value)")
    vault_key = (reg.get("semaphore_template_defaults") or {}).get("vault_key", "ansible-vault")
    if vault_key not in keys:
        problems.append(f"semaphore_template_defaults.vault_key {vault_key!r} is not in semaphore_keys")
    for t in reg.get("semaphore_templates") or []:
        for f, section in (("view", "semaphore_views"), ("inventory", "semaphore_inventories"),
                           ("environment", "semaphore_environments")):
            if t.get(f) not in names[section]:
                problems.append(f"{t.get('name')}: unknown {f} {t.get(f)!r} (not in {section})")
    return problems


def unscheduled_not_exempt(templates):
    """Offline twin of maintain_health CHECK 28 (tasks/health/schedule_coverage.yaml): a template with no
    `schedule:` must be exempt in its playbook, by the whole-playbook marker (`# Schedule: none`) or by a
    `# Schedule-exempt: <text>` line whose text appears in the template name. Otherwise the health run alerts."""
    with open(os.path.join(ROOT, "group_vars", "all", "42_semaphore.yaml")) as f:
        cfg = yaml.safe_load(f)
    marker, pattern = cfg["schedule_exempt_marker"], cfg["schedule_exempt_pattern"]
    problems = []
    for t in templates:
        if t.get("schedule"):
            continue
        path = os.path.join(ROOT, t["playbook"])
        if not os.path.exists(path):
            continue  # reported above
        with open(path) as f:
            content = f.read()
        exempt = [p.strip() for p in re.findall(re.escape(pattern) + r"\s*(.+)", content)]
        if marker not in content and not any(p in t["name"] for p in exempt):
            problems.append(f"{t['name']}: no schedule and {t['playbook']} does not exempt it "
                            f"(add '{marker}' or '{pattern} <part of the template name>'; health CHECK 28 alerts)")
    return problems


def production_dr_scheduled(templates):
    """A dr_rebuild.yaml template that does not pin vm_name=test-vm is a PRODUCTION DR entry point ("DR — Rebuild
    [VM]", which reuses and restores over the production VM). It must never carry a schedule, paused or not.
    Rehearsals pin vm_name=test-vm (a test-pool slot)."""
    problems = []
    for t in templates:
        if t["playbook"] != "dr_rebuild.yaml":
            continue
        if "vm_name=test-vm" in (t.get("arguments") or ""):
            continue
        if t.get("schedule"):
            problems.append(f"{t['name']}: a production DR rebuild (restores over the production VM) must never "
                            "have a schedule; rehearse with a vm_name=test-vm template instead")
    return problems


CONFIRM_TARGET_PLAYBOOKS = {"restore_hosts.yaml", "restore_databases.yaml", "restore_app.yaml",
                            "rollback_docker.yaml", "dr_rebuild.yaml", "build_ubuntu.yaml",
                            "deploy_semaphore_templates.yaml"}


def prefilled_confirm(reg):
    """The playbooks that overwrite or delete live data ask the operator to repeat the target's name in confirm
    (tasks/restore/confirm_target.yaml; deleting jobs: the word delete). A template that pre-fills it, in its arguments or
    its environment, turns the question off (roadmap G11). Only the DR rehearsal may: it is pinned to a test slot
    (vm_name=test-vm)."""
    problems = []
    envs = {e.get("name"): e for e in reg.get("semaphore_environments") or [] if isinstance(e, dict)}
    for t in reg.get("semaphore_templates") or []:
        if t.get("playbook") not in CONFIRM_TARGET_PLAYBOOKS:
            continue
        arguments = t.get("arguments") or ""
        if t["playbook"] == "dr_rebuild.yaml" and "vm_name=test-vm" in arguments:
            continue
        in_form = any(f.get("name") == "confirm" and f.get("default") for f in t.get("survey") or [])
        if in_form or "confirm" in arguments or "confirm" in (envs.get(t.get("environment")) or {}).get("json", {}):
            problems.append(f"{t['name']}: confirm must not be pre-filled; whoever starts it types the target's name")
    return problems


SURVEY_KEYS = {"name", "title", "description", "type", "required", "values", "default"}
FORM_LIST = re.compile(r"\{\{ form_lists\.(\w+) \}\}")


def form_lists():
    """The lists a form can offer (filter_plugins/definitions.py). Ansible fills them in when the sync reads the registry."""
    return definitions.load()["form_lists"]


def typed_machine_lists(templates, machines):
    """A drop-down of machines that is typed in the registry falls behind when a machine is added or renamed."""
    return [f"{t['name']}: form field {f.get('name')!r}: these are machines, take the list from form_lists"
            for t in templates for f in t.get("survey") or []
            if isinstance(f.get("values"), list) and any(isinstance(v, str) and v in machines for v in f["values"])]


def survey_problems(templates, lists=None):
    """A template's `survey` is the form Semaphore shows before a run; each field becomes an extra var. Checked here
    because Semaphore refuses a bad one only when the deploy template writes it: closed keys, unique names, a known
    type, choices (text only, YAML turns a bare yes/no into a boolean) exactly on an enum, a default that is one of
    them. A scheduled run fills in no form, so its template may not have a required field without a default.
    lists: form_lists, for the fields that take their choices from there."""
    problems = []
    for t in templates:
        seen = set()
        for f in t.get("survey") or []:
            where = f"{t['name']}: form field {f.get('name')!r}"
            unknown = set(f) - SURVEY_KEYS
            if unknown:
                problems.append(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")
            if not f.get("name") or not f.get("title"):
                problems.append(f"{where}: needs a name and a title")
            if f.get("name") in seen:
                problems.append(f"{where}: listed twice")
            seen.add(f.get("name"))
            if f.get("type", "") not in ("", "int", "enum"):
                problems.append(f"{where}: type {f['type']!r} is not int or enum (leave it out for text)")
            values = f.get("values") or []
            if isinstance(values, str):
                generated = FORM_LIST.fullmatch(values)
                values = (lists or {}).get(generated[1]) if generated else None
                if not values:
                    problems.append(f"{where}: values {f['values']!r} is not a list in form_lists")
                    continue
            choices = [v if isinstance(v, str) else v.get("value") if isinstance(v, dict) else None for v in values]
            if (f.get("type") == "enum") != bool(choices):
                problems.append(f"{where}: values belong to type enum, and an enum needs them")
            if any(not isinstance(c, str) or not c for c in choices):
                problems.append(f"{where}: every choice must be text (quote yes, no and numbers)")
            default = f.get("default")
            if default is not None and (not isinstance(default, str) or (choices and default not in choices)):
                problems.append(f"{where}: default {default!r} must be text, and one of the choices")
            if t.get("schedule") and f.get("required") and not default:
                problems.append(f"{where}: required without a default, but the template has a schedule")
    return problems


def dry_run_problems(reg):
    """Every form ends with the same "Dry run" field, from semaphore_template_defaults. Its values are fixed: the inventory
    plugin, callback_plugins/dry_run.py and semaphore_real_run_sql look for exactly these. No job answers it itself."""
    shared = (reg.get("semaphore_template_defaults") or {}).get("survey") or []
    field = next((f for f in shared if f.get("name") == "dry_run"), {})
    problems = survey_problems([{"name": "semaphore_template_defaults", "survey": shared}])
    if (field.get("values"), field.get("default")) != (["no", "yes"], "no"):
        problems.append('semaphore_template_defaults: survey needs the field dry_run with the values "no" and "yes", default "no"')
    names = {f.get("name") for f in shared}
    envs = {e.get("name"): e.get("json") or {} for e in reg.get("semaphore_environments") or []}
    for t in reg.get("semaphore_templates") or []:
        own = {f.get("name") for f in t.get("survey") or []} | set(envs.get(t.get("environment"), {}))
        own |= set(re.findall(r"([a-z_][a-z0-9_]+)=", t.get("arguments") or ""))
        problems += [f"{t['name']}: {n} is a field of every form already, a job must not set it" for n in sorted(own & names)]
    return problems


# Options that no form asks for, each with the reason. "*" = in every playbook; vault_* names are never options.
ANY = "*"
NO_FIELD = {
    ANY: {
        "debug_no_log": "shows secrets in the log",
        "hosts_variable": "the job's environment sets it",
        "config_file": "the job's environment sets it",
        # Named only in the files that playbooks share
        "skip_db": "only while the logging database is down, and Semaphore needs that server too",
        "restore_extract_root": "an archive of an unknown layout; a wrong folder unpacks it over the running system",
        "pve_apply": "refused: that check only reports",
        "beszel_apply": "the playbook sets it", "beszel_oidc_resync": "the playbook sets it", "dozzle_apply": "the playbook sets it",
        "semaphore_apply_descriptions": "the registry sets it",
        "unifi_clear": "Retire — VM sets it, for the machine it removes",
    },
    "backup_hosts.yaml": {"app": "another way to name the stack, which has a field",
                          "role": "another way to name the machine, which has a field"},
    "deploy_stacks.yaml": {"app": "another way to name the stack, which has a field",
                           "deploy_stack": "old name of stack"},
    "restore_hosts.yaml": {"app": "Restore — App does that, with its databases"},
    "rollback_docker.yaml": {"app": "another way to name the stack, which has a field", "rollback_stack": "old name of stack"},
    "verify_backups.yaml": {"app": "another way to name the stack, which has a field",
                            "stack": "a stack backup checks itself; an older one is checked from the command line",
                            "role": "a stack backup checks itself; an older one is checked from the command line",
                            "verify_max_age_days": "rarely changed (owner, 2026-12-31)"},
    "backup_offline.yaml": {"synology_share_name": "rarely changed (owner, 2026-12-31)"},
    "rehearse_restore.yaml": {"rehearse_memory_mb": "rarely changed (owner, 2026-12-31)",
                              "restore_timeout_minutes": "rarely changed (owner, 2026-12-31)"},
    "restore_vm.yaml": {"restore_timeout_minutes": "rarely changed (owner, 2026-12-31)"},
    "restore_app.yaml": {"restore_target": "the job restores in production; Test — Restore [Apps] uses a test VM"},
    "reip_vmid.yaml": {"pve_node": "looked up in the cluster", "storage": "looked up in the cluster"},
    "maintain_host_config.yaml": {"role": "scheduled: every run looks at every machine",
                                  "skip_stacks": "scheduled: every run looks at everything"},
    "apply_role.yaml": {"deploy_ssh_key": "the machine's definition says it"},
    "test_backup_restore.yaml": {"vm_name": "only a test slot is accepted, and that is the default"},
}
OPTION_LINE = re.compile(r"^#\s{2,}([a-z_][a-z0-9_]+)\s*(?:=\S*)?(?:\s+\([^)]*\))?\s+[—-]{1,2} ", re.M)
OPTION_USED = re.compile(r"-e\s+[\"']?([a-z_][a-z0-9_]+)=")


def documented_options(text):
    """The extra vars that a playbook's header names, in its list (`#   name=<x> — text`) or in a usage line (`-e name=x`)."""
    head = "\n".join(line for line in text.split("\n- ")[0].splitlines() if line.startswith("#"))
    return {n for n in OPTION_LINE.findall(head) + OPTION_USED.findall(head) if not n.startswith("vault_")}


def playbook_texts(templates):
    texts = {}
    for name in {t["playbook"] for t in templates}:
        path = os.path.join(ROOT, name)
        if os.path.exists(path):   # a missing one is reported by main
            with open(path) as f:
                texts[name] = f.read()
    return texts


def options_without_a_field(reg, playbooks, no_field=None):
    """Everything a playbook can be told with -e can be chosen in Semaphore too (owner, 2026-12-31): an option in its
    header has a field in the form of at least one of its jobs, or the job sets it (arguments, environment), or NO_FIELD
    says why not. A reason that is no longer needed has to go. playbooks: {file name: its text}."""
    no_field = NO_FIELD if no_field is None else no_field
    envs = {e.get("name"): e.get("json") or {} for e in reg.get("semaphore_environments") or [] if isinstance(e, dict)}
    problems, seen = [], set()
    for playbook, text in sorted(playbooks.items()):
        jobs = [t for t in reg.get("semaphore_templates") or [] if t.get("playbook") == playbook]
        if not jobs:
            continue
        options = documented_options(text)
        fields = {f.get("name") for t in jobs for f in t.get("survey") or []}
        fixed = {n for t in jobs for n in re.findall(r"([a-z_][a-z0-9_]+)=", t.get("arguments") or "")}
        fixed |= {n for t in jobs for n in envs.get(t.get("environment")) or {}}
        reasons = no_field.get(playbook, {})
        for name in sorted(options - fields - fixed):
            if name in reasons:
                seen.add((playbook, name))
            elif name not in no_field.get(ANY, {}):
                problems.append(f"{playbook}: {name} is in its header, but no form asks for it: add a field to its job, or "
                                "a reason to NO_FIELD in scripts/check_semaphore_templates.py")
    problems += [f"NO_FIELD {playbook} {name}: not needed any more, delete it" for playbook, names in no_field.items()
                 if playbook != ANY for name in names if (playbook, name) not in seen]
    return problems


SHARED_FILES = ("tasks/**/*.yaml", "roles/**/*.yaml", "group_vars/**/*.yaml", "vars/**/*.yaml")
OPTION_IN_COMMENT = re.compile(r"(?<![\w.-])([a-z]+_[a-z0-9_]+)=(?:true|yes)\b")


def shared_texts():
    """The files that playbooks share. The registry itself is left out: it holds the forms."""
    texts = {}
    for path in sorted({p for pattern in SHARED_FILES for p in glob.glob(os.path.join(ROOT, pattern), recursive=True)}):
        if not path.endswith("vars/configs/semaphore_templates.yaml"):
            with open(path) as f:
                texts[os.path.relpath(path, ROOT)] = f.read()
    return texts


def shared_options_without_a_field(reg, shared, no_field=None):
    """The same for an option that only a shared file mentions, as `-e name=` anywhere or as name=yes in a comment: no
    header has to name it, so the check above cannot see it (update_delay_days, 2027-01-02). Some form has to ask for it."""
    no_field = NO_FIELD if no_field is None else no_field
    jobs = reg.get("semaphore_templates") or []
    known = {f.get("name") for t in jobs for f in t.get("survey") or []} | {n for names in no_field.values() for n in names}
    known |= {n for t in jobs for n in re.findall(r"([a-z_][a-z0-9_]+)=", t.get("arguments") or "")}
    known |= {n for e in reg.get("semaphore_environments") or [] if isinstance(e, dict) for n in e.get("json") or {}}
    found = {}
    for path, text in shared.items():
        comments = "\n".join(line for line in text.splitlines() if line.lstrip().startswith("#"))
        for name in OPTION_USED.findall(text) + OPTION_IN_COMMENT.findall(comments):
            # A shell or jq line can look like one; our own options of more than one file have a name of several words
            if "_" in name and name not in known and not name.startswith("vault_"):
                found.setdefault(name, path)
    return [f"{path}: {name} can be given with -e, but no form asks for it: add a field to the job that uses it, or a reason "
            f"to NO_FIELD ({ANY!r}) in scripts/check_semaphore_templates.py" for name, path in sorted(found.items())]


FORM_MARK = " ▾"


def form_mark_problems(templates):
    """The name of a template with fields of its own ends with the mark, and no other name has it, so the job list always
    says which jobs have more to choose than the "Dry run" that every form has."""
    problems = []
    for t in templates:
        marked = t["name"].endswith(FORM_MARK)
        if t.get("survey") and not marked:
            problems.append(f"{t['name']}: it has a form (survey), so its name must end with {FORM_MARK!r}")
        if not t.get("survey") and FORM_MARK.strip() in t["name"]:
            problems.append(f"{t['name']}: it has no form (survey), so its name must not have {FORM_MARK.strip()!r}")
    return problems


NAME = re.compile(r"[A-Z]\w+ — [^\s\[\]—▾][^\[\]—▾]*( \[[^\[\]▾]+\])?( ▾)?")
EMPTY_DETAIL = {"all", "combined", "various", "misc", "general"}


def name_problems(templates):
    """A job is `Verb — Target [Detail]`, with the form mark last. A detail that fits every job says nothing."""
    problems = []
    for t in templates:
        detail = re.search(r"\[(.+)\]", t["name"])
        if not NAME.fullmatch(t["name"]):
            problems.append(f"{t['name']}: the name must be 'Verb — Target [Detail]' (em-dash; the detail is optional)")
        elif detail and detail[1].lower() in EMPTY_DETAIL:
            problems.append(f"{t['name']}: [{detail[1]}] fits every job; say what this one does")
    return problems


# Jobs that run the same playbook with the same login -> why each is a job of its own. One job with a form does the rest.
# Another login needs no reason here: a Semaphore job has one login. A schedule is no reason by itself: the last run of
# a job must say how its one task went, so what runs on its own day and can fail on its own has its own job.
OWN_JOB = {
    "Backup — AMP [Game Servers]": "its own day; stops the game servers one by one",
    "Backup — Docker [Appdata + Databases] ▾": "its own day; stops the containers while it copies",
    "Backup — Servers [Config] ▾": "its own day; files only, stops nothing",
    "Deploy — App [Config] ▾": "started by hand, with a form",
    "Deploy — Homepage [Config]": "runs every day: its config is made from the definitions",
    "Update — AMP [Instances]": "its own day; waits until nobody plays",
    "Update — Docker [Containers] ▾": "its own day; updates containers, not the machine",
    "Update — Proxmox [OS] ▾": "may not go down together with the VMs that run on it",
    "Update — Ubuntu [OS] ▾": "may not go down together with the Proxmox nodes it runs on",
    "Update — unRAID [Plugins] ▾": "its own time; plugins have their own update command",
}


def own_job_problems(templates, reasons=None):
    """The same action on other machines is one job with a form. Two jobs for one playbook and one login need a reason."""
    reasons = OWN_JOB if reasons is None else reasons
    groups = {}
    for t in templates:
        groups.setdefault((t["playbook"], t.get("inventory")), []).append(t["name"])
    shared = {name for names in groups.values() if len(names) > 1 for name in names}
    problems = [f"{name}: another job runs the same playbook with the same login. Make it a choice in that job's form, or add "
                "the reason to OWN_JOB in scripts/check_semaphore_templates.py" for name in sorted(shared - set(reasons))]
    problems += [f"OWN_JOB {name}: not needed any more, delete it" for name in sorted(set(reasons) - shared)]
    return problems


# The first word of a job's name -> its tab in Semaphore (owner, 2026-12-31)
VIEW_OF_VERB = {
    "Backup": "Backups", "Update": "Updates", "Maintain": "Maintenance", "Review": "Maintenance", "Download": "Downloads",
    "Verify": "Verify", "Restore": "Restore", "Rollback": "Restore", "Test": "Restore", "DR": "Restore", "Deploy": "Deploy",
    "Build": "Machines", "Setup": "Machines", "Apply": "Machines", "Renumber": "Machines", "Retire": "Machines",
}


def view_problems(templates):
    """Jobs that do the same kind of thing are in the same tab, so a job is found by what it does."""
    problems = []
    for t in templates:
        verb = t["name"].split(" — ")[0]
        view = VIEW_OF_VERB.get(verb)
        if view is None:
            problems.append(f"{t['name']}: {verb!r} is not in VIEW_OF_VERB (scripts/check_semaphore_templates.py); use a verb "
                            "that is, or add it with its tab")
        elif t.get("view") != view:
            problems.append(f"{t['name']}: a job named {verb!r} belongs in the tab {view}, not {t.get('view')}")
    return problems


def rename_problems(templates):
    """`renamed_from` is the old name of a template. Two entries with the same one, or one that is still in use, would
    leave it open which template keeps the number and the run history."""
    names = {t["name"] for t in templates}
    problems, seen = [], set()
    for t in templates:
        old = t.get("renamed_from")
        if old is None:
            continue
        if old in names:
            problems.append(f"{t['name']}: renamed_from {old!r} is the name of a template in the registry")
        if old in seen:
            problems.append(f"{t['name']}: renamed_from {old!r} is listed twice")
        seen.add(old)
    return problems


def unused_environments(reg):
    """An environment no template uses is a leftover of a removed template."""
    used = {t.get("environment") for t in reg.get("semaphore_templates") or []}
    return [f"semaphore_environments {e.get('name')}: no template uses it (delete it, here and in Semaphore)"
            for e in reg.get("semaphore_environments") or [] if isinstance(e, dict) and e.get("name") not in used]


SCHEDULE_KEYS = {"cron", "name", "active", "paused_reason", "on_commit"}


def schedule_problems(templates):
    """Each schedule is {cron, name[, active, paused_reason, on_commit]}. `active` may only be `false` (true is the
    default), and a paused schedule must say why in `paused_reason`, so a pause is always deliberate and explained in git.
    `on_commit` may only be `true`: the job starts only when main has a new commit."""
    problems = []
    for t in templates:
        for s in t.get("schedule") or []:
            where = f"{t['name']} @ {s.get('cron')}"
            unknown = set(s) - SCHEDULE_KEYS
            if unknown:
                problems.append(f"{where}: unknown schedule key(s) {', '.join(sorted(unknown))}")
            if not s.get("cron"):
                problems.append(f"{t['name']}: a schedule has no cron")
            if "active" in s and s["active"] is not False:
                problems.append(f"{where}: active may only be false (omit it for an active schedule)")
            if "on_commit" in s and s["on_commit"] is not True:
                problems.append(f"{where}: on_commit may only be true (omit it for a schedule that always runs)")
            if s.get("active") is False and not str(s.get("paused_reason") or "").strip():
                problems.append(f"{where}: a paused schedule (active: false) needs a paused_reason")
            if "paused_reason" in s and s.get("active") is not False:
                problems.append(f"{where}: paused_reason without active: false")
    return problems


def main():
    with open(os.path.join(ROOT, "vars", "configs", "semaphore_templates.yaml")) as f:
        reg = yaml.safe_load(f)
    templates = reg["semaphore_templates"]
    problems, names = [], set()
    for t in templates:
        n = t["name"]
        if n in names:
            problems.append(f"duplicate template name: {n}")
        names.add(n)
        if not os.path.exists(os.path.join(ROOT, t["playbook"])):
            problems.append(f"{n}: playbook {t['playbook']} does not exist")
    covered = {t["playbook"] for t in templates}
    for path in sorted(glob.glob(os.path.join(ROOT, "*.yaml"))):
        pb = os.path.basename(path)
        with open(path) as f:
            head = f.read(600)
        if "# Category:" in head and pb not in covered and pb not in EXEMPT:
            problems.append(f"{pb}: no template in the registry (add one, or exempt it with a reason in this script)")
    problems += unscheduled_not_exempt(templates)
    problems += schedule_problems(templates)
    problems += production_dr_scheduled(templates)
    problems += prefilled_confirm(reg)
    lists = form_lists()
    problems += survey_problems(templates, lists)
    problems += dry_run_problems(reg)
    problems += typed_machine_lists(templates, {name for names in lists.values() for name in names
                                                 if isinstance(name, str)})   # stacks and containers are dicts
    problems += options_without_a_field(reg, playbook_texts(templates))
    problems += shared_options_without_a_field(reg, shared_texts())
    problems += name_problems(templates)
    problems += own_job_problems(templates)
    problems += form_mark_problems(templates)
    problems += view_problems(templates)
    problems += rename_problems(templates)
    problems += object_problems(reg)
    problems += unused_environments(reg)
    if problems:
        print("Semaphore template registry problems:")
        for p in problems:
            print(f"  - {p}")
        return 1
    objects = ", ".join(f"{len(reg[s])} {s.removeprefix('semaphore_')}" for s in OBJECT_SECTIONS)
    print(f"ok: {len(templates)} template(s), every playbook covered ({len(EXEMPT)} exempt); {objects}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
