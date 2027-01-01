#!/usr/bin/env python3
# semaphore_templates_sync — make Semaphore's templates match vars/configs/semaphore_templates.yaml.
# Run on the controller by tasks/common/semaphore_templates_sync.yaml (playbook deploy_semaphore_templates.yaml, and
# maintain_health CHECK 34 in report mode). Design: homelab-docs semaphore/index.md ("Templates are IaC").
#
# Semaphore stores templates in its own database, so a template created or edited by hand (UI, CLI, API) is invisible to
# git and lost on a rebuild. The registry is the source of truth; this compares it with the live project:
#
#   CREATE   in the registry, not live
#   UPDATE   live but a managed field differs (playbook, view, inventory, environment, arguments, survey (the form),
#            description, alert/override flags, debug, limit, vault attached). The description is DERIVED from the playbook header
#            (an explicit `description:` in the registry overrides it)
#            A new name is an UPDATE too when the entry says `renamed_from: <old name>`: same template, same number, same
#            run history. Without it a new name is a CREATE, and the old template an EXTRA.
#   EXTRA    live but not in the registry — i.e. created outside IaC ("bypassed"). Reported; never deleted unless --prune
#
# Schedules are managed the same way: a template's `schedule: [{cron, name}]` in the registry is the ONLY set of
# schedules it should have (SCHED+ missing, SCHED~ wrong cron/name/active state, SCHED-EXTRA not in the registry). A
# changed cron or name is updated IN PLACE (live schedules pair with registry ones on cron, then name, then position),
# so a registry change never leaves the old schedule behind for a prune run to clean up. A schedule
# the registry marks `active: false` (with `paused_reason`) is a deliberate pause: kept inactive by --apply and reported
# as PAUSED (JSON details.schedules_paused), which is not drift.
#
#   default   report only — nothing is written
#   --apply   create and update
#   --prune   with --apply, ALSO delete EXTRA templates (refuses if the registry is suspiciously small) and SCHED-EXTRA
#             schedules. Schedule deletes have their own floor (plan B3, logic review LR-S5): none at all when the
#             registry holds fewer than MIN_SCHEDULES schedules (an empty or broken render deletes nothing), and never
#             the last schedule(s) of a template the registry lists without schedules, unless that entry says
#             `schedule: []` explicitly (a deliberate "this template has none"). A refused delete is an error (exit 1).
#
# Errors: every exit, an early one (API unreachable, bad registry) or one during --apply, prints the one JSON document
# (same keys, `errors` filled) and exits 1, so callers never parse an empty stdout (plan B3, LR-S6).
#   --apply-descriptions-only
#             write ONLY drifted descriptions (maintain_health CHECK 34), even when other drift exists, and report
#             everything else exactly as report mode does. Each PUT is the live template as Semaphore returned it with
#             only `description` replaced (description_body), never the registry view, so no other field can change.
#             Descriptions are derived from playbook headers, so a header edit would otherwise alert until template
#             143 ran. Skips duplicate live names (which template is meant is ambiguous). Not combinable with --apply.
#
# Project objects (plan PR 21, remediation #9): the registry also lists the views, inventories, environments, keys and
# the repository the templates refer to by name. They are compared with live on every run (OBJ+ missing, OBJ~ differs,
# OBJ-EXTRA live only) and count as drift, so maintain_health CHECK 34 alerts on a hand-made change. REPORT-FIRST:
#   --apply-objects   create missing and fix drifted views, inventories and environments IN PLACE. Never deletes an
#             object (an EXTRA stays reported, --prune does not touch objects), never writes a key, the repository,
#             an environment secret or password (names only in git: report only, set by hand), and refuses an
#             environment create whose registry entry lists secrets (their values cannot come from git). Off by default
#             and separate from --apply, so a template apply never changes an object. Not combinable with
#             --apply-descriptions-only.
#   A section absent from desired.json is not managed (not compared, never written).
#
# desired.json: {"defaults": {...}, "templates": [{"name","playbook","view","inventory","environment", ...}],
#                "objects": {"views": [...], "inventories": [...], "environments": [...], "keys": [...],
#                            "repositories": [...]}}
# The API token comes from the environment (SEMAPHORE_TOKEN), never argv. Output: report on stderr, one JSON document on
# stdout. Exit 0 = in sync / applied, 2 = drift (report mode; with --apply-descriptions-only: drift left after the
# description writes), 1 = error. JSON `descriptions_synced` lists the templates whose description was written.

import argparse
import copy
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

MIN_TEMPLATES = 20  # refuse to prune when the registry is smaller than this (a bad render must not wipe Semaphore)
MIN_SCHEDULES = 10  # refuse every schedule delete when the registry holds fewer schedules than this (same reason)


def empty_result(errors=()):
    """The JSON document with every key callers read (maintain_health CHECK 34 reads details.*), nothing found."""
    return {"drift": False, "applied": False, "errors": list(errors), "deleted": [], "descriptions_synced": [],
            "counts": {},
            "details": {"missing": [], "changed": [], "extra": [], "duplicates": [], "problems": [],
                        "schedules_missing": [], "schedules_changed": [], "schedules_extra": [], "schedules_paused": [],
                        "objects_missing": [], "objects_changed": [], "objects_extra": []}}


# ── Project objects (views, inventories, environments, keys, repositories) ─────────────────────────────────────────
# kind -> (API path, the field that names an object). Order matters for --apply-objects: keys and the repository are
# never written, views have no references, inventories reference keys and the repository.
OBJECT_KINDS = {
    "keys": ("/keys", "name"),
    "repositories": ("/repositories", "name"),
    "views": ("/views", "title"),
    "inventories": ("/inventory", "name"),
    "environments": ("/environment", "name"),
}
WRITABLE_KINDS = ("views", "inventories", "environments")
SINGULAR = {"keys": "key", "repositories": "repository", "views": "view", "inventories": "inventory",
            "environments": "environment"}
# environment fields that hold secrets: compared by name / presence only and never written
ENV_SECRET_FIELDS = ("secrets", "password")


def _json_obj(v):
    """Semaphore stores environment `json` / `env` as JSON text; '' / None / '{}' all mean empty."""
    if isinstance(v, dict):
        return v
    if v in (None, ""):
        return {}
    return json.loads(v)


def live_object_view(kind, live, names):
    """The comparable form of a live object: ids become names (`names` = {"keys": {id: name}, ...}), secret material
    becomes names or a boolean. Never returns a secret value."""
    if kind == "keys":
        return {"type": live.get("type")}
    if kind == "repositories":
        return {"git_url": live.get("git_url"), "git_branch": live.get("git_branch"),
                "ssh_key": names["keys"].get(live.get("ssh_key_id"))}
    if kind == "views":
        return {"position": live.get("position")}
    if kind == "inventories":
        return {"type": live.get("type"), "inventory": live.get("inventory"),
                "ssh_key": names["keys"].get(live.get("ssh_key_id")),
                "become_key": names["keys"].get(live.get("become_key_id")),
                "repository": names["repositories"].get(live.get("repository_id"))}
    if kind == "environments":
        return {"json": _json_obj(live.get("json")), "env": _json_obj(live.get("env")),
                "secrets": sorted((s.get("name"), s.get("type")) for s in live.get("secrets") or []),
                "password": bool(live.get("password"))}
    raise ValueError(kind)


def wanted_object_view(kind, d):
    """A registry object in the same shape as live_object_view."""
    if kind == "keys":
        return {"type": d["type"]}
    if kind == "repositories":
        return {"git_url": d["git_url"], "git_branch": d["git_branch"], "ssh_key": d.get("ssh_key")}
    if kind == "views":
        return {"position": d["position"]}
    if kind == "inventories":
        return {"type": d["type"], "inventory": d["inventory"], "ssh_key": d.get("ssh_key"),
                "become_key": d.get("become_key"), "repository": d.get("repository")}
    if kind == "environments":
        return {"json": _json_obj(d.get("json")), "env": _json_obj(d.get("env")),
                "secrets": sorted((s["name"], s["type"]) for s in d.get("secrets") or []),
                "password": False}  # an environment password is a secret: the registry never sets one
    raise ValueError(kind)


def plan_objects(desired_objects, live_objects):
    """Pure function: compare each managed object section with live.

    desired_objects: {kind: [registry entries]} (a kind that is absent is not managed). live_objects: {kind: [live
    objects as the API returned them]} for every kind in OBJECT_KINDS. Returns {"creates": [{kind, name, want}],
    "updates": [{kind, name, id, diff, live}], "extras": [{kind, name}], "duplicates": [{kind, name}]}."""
    names = {k: {o["id"]: o[OBJECT_KINDS[k][1]] for o in live_objects.get(k, [])} for k in ("keys", "repositories")}
    creates, updates, extras, duplicates = [], [], [], []
    for kind, (_, field) in OBJECT_KINDS.items():
        if desired_objects.get(kind) is None:
            continue
        live = live_objects.get(kind, [])
        live_names = [o[field] for o in live]
        duplicates += [{"kind": kind, "name": n} for n in sorted({n for n in live_names if live_names.count(n) > 1})]
        live_by_name = {o[field]: o for o in live}
        seen = set()
        for d in desired_objects[kind]:
            name = d[field]
            seen.add(name)
            want = wanted_object_view(kind, d)
            have_obj = live_by_name.get(name)
            if have_obj is None:
                creates.append({"kind": kind, "name": name, "want": want})
                continue
            have = live_object_view(kind, have_obj, names)
            diff = {k: (have[k], want[k]) for k in want if have[k] != want[k]}
            if diff:
                updates.append({"kind": kind, "name": name, "id": have_obj["id"], "diff": diff, "live": have_obj})
        extras += [{"kind": kind, "name": n} for n in sorted(live_by_name) if n not in seen]
    return {"creates": creates, "updates": updates, "extras": extras, "duplicates": duplicates}


def object_label(o):
    return f"{SINGULAR[o['kind']]} {o['name']}"


def _show(kind, key, value):
    """Report text for one side of a diff. Environment secrets are names already; the password is a boolean."""
    if kind == "environments" and key == "password":
        return "set" if value else "none"
    return repr(value)


def object_writes(op, ids, project=1):
    """Pure function: the request for one --apply-objects action, or (None, reason) when it must not be written.

    `op` is a create or update from plan_objects; `ids` = {"keys": {name: id}, "repositories": {name: id}}. Returns
    ((method, path, body), None) or (None, why). Only views, inventories and environments are ever written. No write
    carries a secret: secret/password differences are report only, an environment holding a secret or password live is
    never written, and one whose registry entry lists secrets is never created."""
    kind, name = op["kind"], op["name"]
    if kind not in WRITABLE_KINDS:
        return None, f"{kind} are report only (names in git, material set by hand in Semaphore)"
    update = "id" in op
    want = op.get("want")
    if update:
        diff = op["diff"]
        writable = {k: v for k, v in diff.items() if not (kind == "environments" and k in ENV_SECRET_FIELDS)}
        if not writable:
            return None, "only secret fields differ (report only: set them by hand in Semaphore)"
        want = {k: b for k, (_, b) in writable.items()}
    if kind == "environments" and not update and want["secrets"]:
        return None, "lists secrets, whose values cannot come from git: create it by hand, then re-run"
    if kind == "environments" and update and (op["live"].get("secrets") or op["live"].get("password")):
        # GET never returns secret values, so a PUT could only resend them blank: refuse rather than risk wiping them
        return None, "holds a secret or password live: a write could drop it, so change it by hand"
    body = {}
    if kind == "views":
        body = {"title": name, "position": want["position"]}
    elif kind == "inventories":
        for field, id_kind, id_field in (("ssh_key", "keys", "ssh_key_id"), ("become_key", "keys", "become_key_id"),
                                         ("repository", "repositories", "repository_id")):
            if field in want:
                ref = want[field]
                if ref is not None and ref not in ids[id_kind]:
                    return None, f"{field} {ref!r} does not exist live"
                body[id_field] = ids[id_kind].get(ref) if ref is not None else None
        body.update({k: want[k] for k in ("type", "inventory") if k in want})
        body["name"] = name
    elif kind == "environments":
        body = {k: json.dumps(want[k]) for k in ("json", "env") if k in want}
        body["name"] = name
    path = OBJECT_KINDS[kind][0]
    if update:
        return ("PUT", f"{path}/{op['id']}", {**op["live"], **body}), None
    if kind == "environments":
        body.setdefault("env", "{}")
    return ("POST", path, {**body, "project_id": project}), None


def schedule_deletes(desired, extras, min_schedules=None):
    """Pure function: split the SCHED-EXTRA list into (deletable, refused) under the schedule floor.

    refused is a list of (extra, reason). Nothing is deletable when the registry holds fewer than `min_schedules`
    schedules in total (an empty or broken render). Otherwise an extra of a template whose registry entry wants no
    schedule is refused unless the entry says `schedule: []` explicitly: deleting it would remove every schedule the
    template has, which a lost `schedule:` key must never cause."""
    floor = MIN_SCHEDULES if min_schedules is None else min_schedules
    total = sum(len(d.get("schedule") or []) for d in desired)
    by_name = {d["name"]: d for d in desired}
    deletable, refused = [], []
    for x in extras:
        d = by_name.get(x["template"], {})
        if total < floor:
            refused.append((x, f"the registry holds {total} schedule(s), below the floor of {floor}"))
        elif not (d.get("schedule") or []) and d.get("schedule") != []:
            refused.append((x, "would delete every schedule of a template the registry lists without schedule: "
                               "say `schedule: []` to mean none"))
        else:
            deletable.append(x)
    return deletable, refused


class Api:
    def __init__(self, base, token, project):
        self.base, self.token, self.project = base.rstrip("/"), token, project

    def call(self, method, path, body=None):
        req = urllib.request.Request(
            f"{self.base}/api/project/{self.project}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self.token}"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                text = r.read().decode()
                return r.status, (json.loads(text) if text else None)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()[:300]


def norm_args(v):
    return None if v in (None, "", "[]") else v


def norm_text(v):
    return None if v in (None, "") else v


def survey_view(fields):
    """The form of a template (Semaphore's `survey_vars`) in one shape, for a live template and a registry entry alike.

    Semaphore leaves out what is empty (a text field has no type, an optional one no `required`), so every key gets its
    empty value here. A choice in the registry may be a plain string, meaning the same name and value; `default` there
    is `default_value` in Semaphore."""
    out = []
    for f in fields or []:
        default = f.get("default_value", f.get("default"))
        out.append({
            "name": f["name"], "title": f.get("title") or f["name"], "type": f.get("type") or "",
            "required": bool(f.get("required")), "target": f.get("target") or "",
            "description": f.get("description") or "",
            "values": [{"name": v, "value": v} if isinstance(v, str) else {"name": v["name"], "value": v["value"]}
                       for v in f.get("values") or []],
            "default_value": default or None,
        })
    return out


def managed_view(live, ids):
    """The comparable form of a live template (ids -> what the registry expresses)."""
    tp = live.get("task_params") or {}
    return {
        "name": live.get("name"),
        "playbook": live.get("playbook"),
        "view_id": live.get("view_id") or None,
        "inventory_id": live.get("inventory_id") or None,
        "environment_id": live.get("environment_id") or None,
        "environment_ids": list(live.get("environment_ids") or []),  # Semaphore keeps the environment in BOTH fields
        "arguments": norm_args(live.get("arguments")),
        "survey": survey_view(live.get("survey_vars")),
        "description": norm_text(live.get("description")),
        "suppress_success_alerts": bool(live.get("suppress_success_alerts")),
        "allow_override_args_in_task": bool(live.get("allow_override_args_in_task")),
        "allow_override_branch_in_task": bool(live.get("allow_override_branch_in_task")),
        "allow_debug": bool(tp.get("allow_debug")),
        "limit": tp.get("limit") or None,
        "vault": any(v.get("vault_key_id") == ids["vault"] for v in live.get("vaults") or []),
    }


def derive_descriptions(repo_root):
    """playbook filename -> template description, derived from the playbook's header comment exactly as
    scripts/extract_extra_vars.py parses it: one-line summary + 'Required: ...' / 'Optional: ...' extra vars.
    (docs' generate_docs.py used to push this text into Semaphore itself, behind the registry's back — descriptions are
    derived data, so the registry no longer stores them and that push is gone.)"""
    script = os.path.join(repo_root, "scripts", "extract_extra_vars.py")
    out = subprocess.run([sys.executable, script, "--format", "json"], capture_output=True, text=True, cwd=repo_root)
    if out.returncode != 0:
        raise RuntimeError(f"extract_extra_vars.py failed: {out.stderr.strip()[-200:]}")
    result = {}
    for pb in json.loads(out.stdout):
        if pb.get("deprecated"):
            continue
        parts = [pb["description"]] if pb.get("description") else []
        req = [v["name"] for v in pb.get("required_vars", [])]
        opt = [v["name"] for v in pb.get("optional_vars", [])]
        var_parts = ([f"Required: {', '.join(req)}"] if req else []) + ([f"Optional: {', '.join(opt)}"] if opt else [])
        if var_parts:
            parts.append(" · ".join(var_parts))
        if parts:
            result[pb["playbook"]] = "\n".join(parts)
    return result


def wanted_view(d, defaults, ids, derived=None):
    """The registry entry resolved to the same shape (names -> ids). `derived` = playbook -> header-derived description;
    an explicit `description:` in the registry entry overrides it. The form fields in the defaults end every form."""
    return {
        "name": d["name"],
        "playbook": d["playbook"],
        "view_id": ids["views"].get(d["view"]),
        "inventory_id": ids["inventories"].get(d["inventory"]),
        "environment_id": ids["environments"].get(d["environment"]),
        "environment_ids": [ids["environments"][d["environment"]]] if d["environment"] in ids["environments"] else [],
        "arguments": norm_args(d.get("arguments")),
        "survey": survey_view((d.get("survey") or []) + (defaults.get("survey") or [])),
        "description": norm_text(d.get("description") or (derived or {}).get(d["playbook"])),
        "suppress_success_alerts": bool(d.get("suppress_success_alerts")),
        "allow_override_args_in_task": bool(defaults.get("allow_override_args_in_task", True)),
        "allow_override_branch_in_task": bool(defaults.get("allow_override_branch_in_task", True)),
        "allow_debug": bool(d.get("allow_debug")),
        "limit": d.get("limit") or None,
        "vault": True,
    }


def follow_renames(desired, live_by_name):
    """Pure function: the live templates by the name the registry gives them.

    Templates are matched by name, so a new name alone would be a CREATE beside an EXTRA: a new number, and the run
    history gone with the prune. An entry's `renamed_from` is its old name: while no live template has the new name,
    the one with the old name takes its place here, and the plan updates it in place (the diff shows `name`)."""
    out = dict(live_by_name)
    for d in desired:
        old = d.get("renamed_from")
        if old in out and d["name"] not in out:
            out[d["name"]] = out.pop(old)
    return out


def plan(desired, defaults, live_by_name, ids, derived=None):
    """Pure function: compare the registry with the live templates. Returns action lists (no I/O)."""
    creates, updates, problems = [], [], []
    seen = set()
    for d in desired:
        name = d["name"]
        seen.add(name)
        want = wanted_view(d, defaults, ids, derived)
        for k, label in (("view_id", "view"), ("inventory_id", "inventory"), ("environment_id", "environment")):
            if want[k] is None:
                problems.append(f"{name}: unknown {label} {d[label]!r}")
        live = live_by_name.get(name)
        if live is None:
            creates.append({"name": name, "want": want})
            continue
        have = managed_view(live, ids)
        diff = {k: (have[k], want[k]) for k in want if have[k] != want[k]}
        if diff:
            updates.append({"name": name, "id": live["id"], "diff": diff, "want": want})
    extras = sorted(n for n in live_by_name if n not in seen)
    return {"creates": creates, "updates": updates, "extras": extras, "problems": problems}


def plan_schedules(desired, live_schedules, template_ids):
    """Pure function: compare each template's registry schedules with the live ones.

    Returns {"creates": [{template, cron, name, active, on_commit}],
             "updates": [{id, template, cron, diff, live, active, on_commit}],
             "extras": [{id, template, cron}], "paused": [{template, cron, reason}]}. `template_ids` maps a live
    template name to its id (templates that do not exist yet have no id, so all of their schedules are creates).

    `on_commit: true` = the schedule only looks for a new commit, and starts the job when there is one. In Semaphore that
    is a schedule with a repository.

    A registry schedule with `active: false` (and its required `paused_reason`) is a deliberate pause: wanted inactive.
    When live matches, it is listed under "paused" (informational, not drift); a live schedule that is active although
    the registry pauses it is an update to inactive, and vice versa.

    Matching, per template: registry schedules pair with live ones on an exact cron first; the leftovers then pair
    by name, then by position. A pair whose cron or name differs is an UPDATE IN PLACE (diff["cron"] / diff["name"]),
    so changing a schedule in the registry rewrites the live one instead of creating a second schedule next to the
    old one (which then needed a prune run). Only unpaired registry schedules are creates and only unpaired live
    ones are extras (deleted under --prune, within the schedule floor)."""
    by_tid = {}
    for sch in live_schedules:
        by_tid.setdefault(sch["template_id"], []).append(sch)
    creates, updates, extras, paused = [], [], [], []
    for d in desired:
        want = d.get("schedule") or []
        tid = template_ids.get(d["name"])
        live = list(by_tid.get(tid, []) if tid else [])
        pairs, free_want, free_live = [], [], list(live)
        for w in want:  # 1. exact cron
            m = next((x for x in free_live if x["cron_format"] == w["cron"]), None)
            if m is None:
                free_want.append(w)
            else:
                free_live.remove(m)
                pairs.append((w, m))
        still_want = []
        for w in free_want:  # 2. same name
            m = next((x for x in free_live if w.get("name") and x.get("name") == w["name"]), None)
            if m is None:
                still_want.append(w)
            else:
                free_live.remove(m)
                pairs.append((w, m))
        for w in still_want:  # 3. by position
            if free_live:
                pairs.append((w, free_live.pop(0)))
            else:
                creates.append({"template": d["name"], "cron": w["cron"], "name": w.get("name") or w["cron"],
                                "active": w.get("active", True) is not False, "on_commit": bool(w.get("on_commit"))})
        for w, match in pairs:
            want_active = w.get("active", True) is not False
            on_commit = bool(w.get("on_commit"))
            diff = {}
            if (match.get("repository_id") is not None) != on_commit:
                diff["on_commit"] = (not on_commit, on_commit)
            if match["cron_format"] != w["cron"]:
                diff["cron"] = (match["cron_format"], w["cron"])
            if w.get("name") and match.get("name") != w["name"]:
                diff["name"] = (match.get("name"), w["name"])
            if bool(match.get("active")) != want_active:
                diff["active"] = (bool(match.get("active")), want_active)
            if diff:
                updates.append({"id": match["id"], "template": d["name"], "cron": w["cron"], "diff": diff, "live": match,
                                "active": want_active, "on_commit": on_commit})
            elif not want_active:
                paused.append({"template": d["name"], "cron": w["cron"], "reason": w.get("paused_reason", "")})
        extras += [{"id": x["id"], "template": d["name"], "cron": x["cron_format"]} for x in free_live]
    # schedules of templates that are not in the registry at all disappear with the extra template (reported there)
    return {"creates": creates, "updates": updates, "extras": extras, "paused": paused}


def body_from(want, live=None):
    """Request body for create/update from the resolved wanted state (keeps every unmanaged field of `live`)."""
    b = dict(live or {"app": "ansible", "repository_id": 1, "type": ""})
    b.update({
        "name": want["name"], "playbook": want["playbook"], "view_id": want["view_id"], "inventory_id": want["inventory_id"],
        "environment_id": want["environment_id"], "environment_ids": want["environment_ids"],
        "arguments": want["arguments"], "description": want["description"] or "",
        "survey_vars": [{k: v for k, v in f.items() if v not in (None, "", [])} for f in want["survey"]],
        "suppress_success_alerts": want["suppress_success_alerts"],
        "allow_override_args_in_task": want["allow_override_args_in_task"],
        "allow_override_branch_in_task": want["allow_override_branch_in_task"],
    })
    tp = dict(b.get("task_params") or {})
    for key, val in (("limit", want["limit"]), ("allow_debug", want["allow_debug"] or None)):
        if val:
            tp[key] = val
        else:
            tp.pop(key, None)
    b["task_params"] = tp
    return b


def description_body(live, description):
    """PUT body for --apply-descriptions-only: a deep copy of the live template exactly as GET returned it (vaults,
    task_params, survey vars, ... included) with only `description` replaced. Deliberately NOT body_from(): that
    writes every managed field from the registry view, and this mode must never change anything but the description."""
    b = copy.deepcopy(live)
    b["description"] = description or ""
    return b


def apply_descriptions(api, updates, live_by_name, skip=()):
    """Write the description of every update whose diff includes it (names in `skip` are left alone).

    Returns (synced names, error strings, remaining updates): a written description is dropped from its update's diff
    and an update left with no diff is dropped, so `remaining` is exactly the drift that still needs reporting. A failed
    write stays in the diff and is returned as an error (never swallowed)."""
    synced, errors, remaining = [], [], []
    for u in updates:
        diff = dict(u["diff"])
        if "description" in diff and u["name"] not in skip:
            try:
                st, res = api.call("PUT", f"/templates/{u['id']}",
                                   description_body(live_by_name[u["name"]], diff["description"][1]))
            except OSError as e:
                st, res = None, str(e)
            if st in (200, 204):
                synced.append(u["name"])
                del diff["description"]
            else:
                errors.append(f"description {u['name']}: HTTP {st} {res}")
        if diff:
            remaining.append({**u, "diff": diff})
    return synced, errors, remaining


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--desired", required=True)
    ap.add_argument("--project", type=int, default=1)
    ap.add_argument("--repo-root", default=os.getcwd(), help="repo checkout (for the playbook headers descriptions derive from)")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--prune", action="store_true")
    ap.add_argument("--apply-descriptions-only", action="store_true",
                    help="write only drifted descriptions (live template + new description); report all other drift")
    ap.add_argument("--apply-objects", action="store_true",
                    help="create / fix views, inventories and environments in place (never deletes, never writes "
                         "keys, the repository or secrets)")
    args = ap.parse_args()
    if args.apply_descriptions_only and (args.apply or args.prune or args.apply_objects):
        ap.error("--apply-descriptions-only cannot be combined with --apply/--prune/--apply-objects")

    def say(m):
        print(m, file=sys.stderr)

    def fail(msg):
        """Early error: the message on stderr (callers surface the ERROR line) and the full JSON shape on stdout."""
        say(f"ERROR: {msg}")
        print(json.dumps(empty_result([msg])))
        return 1

    try:
        with open(args.desired) as fh:
            reg = json.load(fh)
        desired, defaults = reg["templates"], reg.get("defaults", {})
        desired_objects = reg.get("objects") or {}
        if not isinstance(desired_objects, dict) or any(
                not isinstance(v, list) for v in desired_objects.values() if v is not None):
            raise TypeError("objects must map a kind to a list")
    except (OSError, ValueError, KeyError, TypeError) as e:
        return fail(f"cannot read the registry {args.desired}: {e!r}")
    api = Api(args.url, os.environ.get("SEMAPHORE_TOKEN", ""), args.project)
    try:
        def get(path):
            st, res = api.call("GET", path)
            if st != 200:
                raise RuntimeError(f"GET {path} -> HTTP {st}")
            return res
        listing = get("/templates")
        with ThreadPoolExecutor(8) as ex:
            live_full = list(ex.map(lambda t: get(f"/templates/{t['id']}"), listing))
            # Two lists, and neither is complete: the project's leaves out the schedules that wait for a commit, a template's
            # has only those (Semaphore v2.20, api/projects/schedules.go). With the first alone, every run found the
            # on_commit schedule missing and made another one, which started the next run (2026-12-30).
            on_commit = list(ex.map(lambda t: get(f"/templates/{t['id']}/schedules"), listing))
        live_sched = list({s["id"]: s for part in [get("/schedules"), *on_commit] for s in part or []}.values())
        # /repositories is only read when the registry manages it (older fakes and callers never ask for it)
        live_objects = {k: get(path) for k, (path, _) in OBJECT_KINDS.items()
                        if k != "repositories" or desired_objects.get(k) is not None}
        live_objects.setdefault("repositories", [])
        op = plan_objects(desired_objects, live_objects)
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
        return fail(str(e))

    obj_errors, obj_applied = [], []
    if args.apply_objects:
        # objects first: a template the same run creates may need a view / inventory / environment made here
        ids_for = {k: {o[OBJECT_KINDS[k][1]]: o["id"] for o in live_objects[k]} for k in ("keys", "repositories")}
        for o in op["creates"] + op["updates"]:
            if any(d["kind"] == o["kind"] and d["name"] == o["name"] for d in op["duplicates"]):
                obj_errors.append(f"{object_label(o)}: not written (duplicate live name)")
                continue
            req, why = object_writes(o, ids_for, args.project)
            if req is None:
                if o["kind"] in WRITABLE_KINDS:
                    obj_errors.append(f"{object_label(o)}: not written ({why})")
                continue  # keys / repository: report only by design, already counted as drift
            try:
                st, res = api.call(*req)
            except OSError as e:
                st, res = None, str(e)
            if st in (200, 201, 204):
                obj_applied.append(object_label(o))
            else:
                obj_errors.append(f"{req[0]} {object_label(o)}: HTTP {st} {res}")
    try:
        if args.apply_objects and obj_applied:
            live_objects.update({k: get(OBJECT_KINDS[k][0]) for k in WRITABLE_KINDS})
            op = plan_objects(desired_objects, live_objects)  # what is still different after the writes
        ids = {
            "views": {v["title"]: v["id"] for v in live_objects["views"]},
            "inventories": {i["name"]: i["id"] for i in live_objects["inventories"]},
            "environments": {e["name"]: e["id"] for e in live_objects["environments"]},
            "vault": next((k["id"] for k in live_objects["keys"]
                           if k["name"] == defaults.get("vault_key", "ansible-vault")), None),
        }
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
        return fail(str(e))
    if ids["vault"] is None:
        return fail(f"vault key {defaults.get('vault_key')!r} not found in Semaphore")

    names = [t["name"] for t in live_full]
    dups = sorted({n for n in names if names.count(n) > 1})
    live_by_name = follow_renames(desired, {t["name"]: t for t in live_full})
    try:
        derived = derive_descriptions(args.repo_root)
    except (RuntimeError, OSError, ValueError) as e:
        return fail(str(e))
    try:
        p = plan(desired, defaults, live_by_name, ids, derived)
        sp = plan_schedules(desired, live_sched, {n: t["id"] for n, t in live_by_name.items()})
    except (KeyError, TypeError, ValueError) as e:
        return fail(f"the registry has a malformed entry: {e!r}")
    synced, desc_errors = [], []
    if args.apply_descriptions_only:
        synced, desc_errors, p["updates"] = apply_descriptions(api, p["updates"], live_by_name, skip=dups)

    say(f"semaphore: {len(live_full)} live template(s), {len(desired)} in the registry")
    for n in synced:
        say(f"  DESC    {n}: description synced from the playbook header")
    for c in p["creates"]:
        say(f"  CREATE  {c['name']}")
    for u in p["updates"]:
        say(f"  UPDATE  {u['name']}: " + "; ".join(f"{k}: {a!r} -> {b!r}" for k, (a, b) in u["diff"].items()))
    for n in p["extras"]:
        say(f"  EXTRA   {n}  (live, not in the registry — created outside IaC)")
    for c in sp["creates"]:
        say(f"  SCHED+  {c['template']} @ {c['cron']} ({c['name']})")
    for u in sp["updates"]:
        say(f"  SCHED~  {u['template']} @ {u['cron']}: " + "; ".join(f"{k}: {a!r} -> {b!r}" for k, (a, b) in u["diff"].items()))
    for x in sp["extras"]:
        say(f"  SCHED-EXTRA  {x['template']} @ {x['cron']}  (live schedule not in the registry)")
    for x in sp["paused"]:
        say(f"  PAUSED  {x['template']} @ {x['cron']}  (inactive by the registry: {x['reason']})")
    for n in dups:
        say(f"  DUPLICATE live name: {n}")
    for pr in p["problems"]:
        say(f"  PROBLEM {pr}")
    if desired_objects:
        say("objects: " + ", ".join(f"{len(desired_objects[k])} {k}" for k in OBJECT_KINDS
                                    if desired_objects.get(k) is not None) + " in the registry")
    for n in obj_applied:
        say(f"  OBJ-APPLIED  {n}")
    for c in op["creates"]:
        say(f"  OBJ+    {object_label(c)}  (in the registry, not live)")
    for u in op["updates"]:
        say(f"  OBJ~    {object_label(u)}: " + "; ".join(
            f"{k}: {_show(u['kind'], k, a)} -> {_show(u['kind'], k, b)}" for k, (a, b) in u["diff"].items()))
    for x in op["extras"]:
        say(f"  OBJ-EXTRA  {object_label(x)}  (live, not in the registry — created outside IaC; never deleted)")
    for x in op["duplicates"]:
        say(f"  OBJ-DUPLICATE live name: {object_label(x)}")

    obj_drift = bool(op["creates"] or op["updates"] or op["extras"] or op["duplicates"])
    drift = bool(p["creates"] or p["updates"] or p["extras"] or dups or p["problems"]
                 or sp["creates"] or sp["updates"] or sp["extras"] or obj_drift)
    result = {"drift": drift, "applied": False, "errors": list(desc_errors) + obj_errors, "deleted": [],
              "descriptions_synced": synced, "objects_applied": obj_applied,
              "counts": {**{k: len(v) for k, v in p.items()}, **{f"sched_{k}": len(v) for k, v in sp.items()},
                         **{f"obj_{k}": len(v) for k, v in op.items()}},
              "details": {"missing": [c["name"] for c in p["creates"]],
                          "changed": [f"{u['name']} ({', '.join(u['diff'])})" for u in p["updates"]],
                          "extra": p["extras"], "duplicates": dups, "problems": p["problems"],
                          "schedules_missing": [f"{c['template']} @ {c['cron']}" for c in sp["creates"]],
                          "schedules_changed": [f"{u['template']} @ {u['cron']} ({', '.join(u['diff'])})" for u in sp["updates"]],
                          "schedules_extra": [f"{x['template']} @ {x['cron']}" for x in sp["extras"]],
                          # informational, not drift: schedules the registry deliberately keeps inactive
                          "schedules_paused": [f"{x['template']} @ {x['cron']}" for x in sp["paused"]],
                          "objects_missing": [object_label(c) for c in op["creates"]],
                          "objects_changed": [f"{object_label(u)} ({', '.join(u['diff'])})" for u in op["updates"]],
                          "objects_extra": [object_label(x) for x in op["extras"]]
                          + [f"{object_label(x)} (duplicate live name)" for x in op["duplicates"]]}}

    if args.apply and p["problems"]:
        say("REFUSING to apply: the registry references unknown views/inventories/environments")
        result["errors"].append("registry has unresolved references: " + "; ".join(p["problems"]))
        for e in result["errors"]:   # the first one is what the alert says: a view that could not be made comes before this
            say(f"  ERROR {e}")
    elif args.apply:
        def apply_all():
            for c in p["creates"]:
                st, res = api.call("POST", "/templates", body_from(c["want"]) | {"name": c["name"]})
                if st not in (200, 201) or not isinstance(res, dict):
                    result["errors"].append(f"create {c['name']}: HTTP {st} {res}")
                    continue
                full = get(f"/templates/{res['id']}")
                st, res2 = api.call("PUT", f"/templates/{res['id']}",
                                    body_from(c["want"], full) | {"vaults": [{"vault_key_id": ids["vault"], "type": "password"}]})
                if st not in (200, 204):
                    result["errors"].append(f"create {c['name']} (attach vault): HTTP {st} {res2}")
            for u in p["updates"]:
                live = live_by_name[u["name"]]
                body = body_from(u["want"], live)
                body["vaults"] = [{"vault_key_id": ids["vault"], "type": "password"}]
                st, res = api.call("PUT", f"/templates/{u['id']}", body)
                if st not in (200, 204):
                    result["errors"].append(f"update {u['name']}: HTTP {st} {res}")
            # schedules (templates now exist; resolve ids fresh so newly created templates are included)
            now = get("/templates")
            tids = {t["name"]: t["id"] for t in now}
            repos = {t["name"]: t.get("repository_id") or 1 for t in now}   # 1: as in body_from
            for c in sp["creates"]:
                tid = tids.get(c["template"])
                if not tid:
                    result["errors"].append(f"schedule {c['template']} @ {c['cron']}: template not found")
                    continue
                st, res = api.call("POST", "/schedules", {"project_id": args.project, "template_id": tid,
                                                          "cron_format": c["cron"], "name": c["name"],
                                                          "active": c["active"], "type": "", "delete_after_run": False,
                                                          "repository_id": repos[c["template"]] if c["on_commit"] else None})
                if st not in (200, 201):
                    result["errors"].append(f"schedule {c['template']} @ {c['cron']}: HTTP {st} {res}")
            for u in sp["updates"]:
                body = dict(u["live"])
                body.update({"name": u["diff"].get("name", (None, u["live"].get("name")))[1], "active": u["active"],
                             "cron_format": u["cron"],
                             "repository_id": repos.get(u["template"], 1) if u["on_commit"] else None})
                st, res = api.call("PUT", f"/schedules/{u['id']}", body)
                if st not in (200, 204):
                    result["errors"].append(f"schedule update {u['template']} @ {u['cron']}: HTTP {st} {res}")
            if args.prune:
                deletable, refused = schedule_deletes(desired, sp["extras"])
                for x, why in refused:
                    say(f"REFUSING to delete schedule {x['template']} @ {x['cron']}: {why}")
                    result["errors"].append(f"schedule delete refused {x['template']} @ {x['cron']}: {why}")
                for x in deletable:
                    st, res = api.call("DELETE", f"/schedules/{x['id']}")
                    if st not in (200, 204):
                        result["errors"].append(f"schedule delete {x['template']} @ {x['cron']}: HTTP {st} {res}")
                if len(desired) < MIN_TEMPLATES:
                    say(f"REFUSING to prune: only {len(desired)} template(s) in the registry (minimum {MIN_TEMPLATES})")
                    result["errors"].append("prune refused: registry too small")
                else:
                    for n in p["extras"]:
                        st, res = api.call("DELETE", f"/templates/{live_by_name[n]['id']}")
                        (result["deleted"] if st in (200, 204) else result["errors"]).append(
                            n if st in (200, 204) else f"delete {n}: HTTP {st} {res}")

        try:
            apply_all()
        except Exception as e:  # noqa: BLE001 — any failure mid-apply must still end in the JSON result and exit 1
            result["errors"].append(f"apply aborted: {type(e).__name__}: {e}")
        result["applied"] = True
        for e in result["errors"]:
            say(f"  ERROR {e}")
    elif args.apply_descriptions_only:
        for e in result["errors"]:
            say(f"  ERROR {e}")
        if synced:
            say(f"synced {len(synced)} description(s)")
        if drift:
            say("everything else is report only — nothing else written (deploy_semaphore_templates.yaml "
                "-e semaphore_apply=true fixes it)")
    elif args.apply_objects:
        result["applied"] = True
        for e in result["errors"]:
            say(f"  ERROR {e}")
        if drift:
            say("templates are report only in this run (add --apply); keys, the repository and secrets are always "
                "report only")
    elif drift:
        say("report only — nothing written (re-run with --apply; --prune also deletes EXTRA templates; "
            "--apply-objects fixes views, inventories and environments)")

    print(json.dumps(result))
    if result["errors"]:
        return 1
    return 0 if (args.apply or not drift) else 2


if __name__ == "__main__":
    sys.exit(main())
