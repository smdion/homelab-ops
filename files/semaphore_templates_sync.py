#!/usr/bin/env python3
# semaphore_templates_sync — make Semaphore's templates match vars/configs/semaphore_templates.yaml.
# Run on the controller by tasks/common/semaphore_templates_sync.yaml (playbook deploy_semaphore_templates.yaml, and
# maintain_health CHECK 34 in report mode). Design: homelab-docs semaphore/index.md ("Templates are IaC").
#
# Semaphore stores templates in its own database, so a template created or edited by hand (UI, CLI, API) is invisible to
# git and lost on a rebuild. The registry is the source of truth; this compares it with the live project:
#
#   CREATE   in the registry, not live
#   UPDATE   live but a managed field differs (playbook, view, inventory, environment, arguments, description,
#            alert/override flags, debug, limit, vault attached). The description is DERIVED from the playbook header
#            (an explicit `description:` in the registry overrides it)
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
# desired.json: {"defaults": {...}, "templates": [{"name","playbook","view","inventory","environment", ...}]}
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
                        "schedules_missing": [], "schedules_changed": [], "schedules_extra": [], "schedules_paused": []}}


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


def managed_view(live, ids):
    """The comparable form of a live template (ids -> what the registry expresses)."""
    tp = live.get("task_params") or {}
    return {
        "playbook": live.get("playbook"),
        "view_id": live.get("view_id") or None,
        "inventory_id": live.get("inventory_id") or None,
        "environment_id": live.get("environment_id") or None,
        "environment_ids": list(live.get("environment_ids") or []),  # Semaphore keeps the environment in BOTH fields
        "arguments": norm_args(live.get("arguments")),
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
    an explicit `description:` in the registry entry overrides it."""
    return {
        "playbook": d["playbook"],
        "view_id": ids["views"].get(d["view"]),
        "inventory_id": ids["inventories"].get(d["inventory"]),
        "environment_id": ids["environments"].get(d["environment"]),
        "environment_ids": [ids["environments"][d["environment"]]] if d["environment"] in ids["environments"] else [],
        "arguments": norm_args(d.get("arguments")),
        "description": norm_text(d.get("description") or (derived or {}).get(d["playbook"])),
        "suppress_success_alerts": bool(d.get("suppress_success_alerts")),
        "allow_override_args_in_task": bool(defaults.get("allow_override_args_in_task", True)),
        "allow_override_branch_in_task": bool(defaults.get("allow_override_branch_in_task", True)),
        "allow_debug": bool(d.get("allow_debug")),
        "limit": d.get("limit") or None,
        "vault": True,
    }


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

    Returns {"creates": [{template, cron, name, active}], "updates": [{id, template, cron, diff, live, active}],
             "extras": [{id, template, cron}], "paused": [{template, cron, reason}]}. `template_ids` maps a live
    template name to its id (templates that do not exist yet have no id, so all of their schedules are creates).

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
                                "active": w.get("active", True) is not False})
        for w, match in pairs:
            want_active = w.get("active", True) is not False
            diff = {}
            if match["cron_format"] != w["cron"]:
                diff["cron"] = (match["cron_format"], w["cron"])
            if w.get("name") and match.get("name") != w["name"]:
                diff["name"] = (match.get("name"), w["name"])
            if bool(match.get("active")) != want_active:
                diff["active"] = (bool(match.get("active")), want_active)
            if diff:
                updates.append({"id": match["id"], "template": d["name"], "cron": w["cron"], "diff": diff, "live": match,
                                "active": want_active})
            elif not want_active:
                paused.append({"template": d["name"], "cron": w["cron"], "reason": w.get("paused_reason", "")})
        extras += [{"id": x["id"], "template": d["name"], "cron": x["cron_format"]} for x in free_live]
    # schedules of templates that are not in the registry at all disappear with the extra template (reported there)
    return {"creates": creates, "updates": updates, "extras": extras, "paused": paused}


def body_from(want, live=None):
    """Request body for create/update from the resolved wanted state (keeps every unmanaged field of `live`)."""
    b = dict(live or {"app": "ansible", "repository_id": 1, "type": ""})
    b.update({
        "playbook": want["playbook"], "view_id": want["view_id"], "inventory_id": want["inventory_id"],
        "environment_id": want["environment_id"], "environment_ids": want["environment_ids"],
        "arguments": want["arguments"], "description": want["description"] or "",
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
    args = ap.parse_args()
    if args.apply_descriptions_only and (args.apply or args.prune):
        ap.error("--apply-descriptions-only cannot be combined with --apply/--prune")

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
        live_sched = get("/schedules")
        ids = {
            "views": {v["title"]: v["id"] for v in get("/views")},
            "inventories": {i["name"]: i["id"] for i in get("/inventory")},
            "environments": {e["name"]: e["id"] for e in get("/environment")},
            "vault": next((k["id"] for k in get("/keys") if k["name"] == defaults.get("vault_key", "ansible-vault")), None),
        }
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as e:
        return fail(str(e))
    if ids["vault"] is None:
        return fail(f"vault key {defaults.get('vault_key')!r} not found in Semaphore")

    names = [t["name"] for t in live_full]
    dups = sorted({n for n in names if names.count(n) > 1})
    live_by_name = {t["name"]: t for t in live_full}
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

    drift = bool(p["creates"] or p["updates"] or p["extras"] or dups or p["problems"]
                 or sp["creates"] or sp["updates"] or sp["extras"])
    result = {"drift": drift, "applied": False, "errors": list(desc_errors), "deleted": [],
              "descriptions_synced": synced,
              "counts": {**{k: len(v) for k, v in p.items()}, **{f"sched_{k}": len(v) for k, v in sp.items()}},
              "details": {"missing": [c["name"] for c in p["creates"]],
                          "changed": [f"{u['name']} ({', '.join(u['diff'])})" for u in p["updates"]],
                          "extra": p["extras"], "duplicates": dups, "problems": p["problems"],
                          "schedules_missing": [f"{c['template']} @ {c['cron']}" for c in sp["creates"]],
                          "schedules_changed": [f"{u['template']} @ {u['cron']} ({', '.join(u['diff'])})" for u in sp["updates"]],
                          "schedules_extra": [f"{x['template']} @ {x['cron']}" for x in sp["extras"]],
                          # informational, not drift: schedules the registry deliberately keeps inactive
                          "schedules_paused": [f"{x['template']} @ {x['cron']}" for x in sp["paused"]]}}

    if args.apply and p["problems"]:
        say("REFUSING to apply: the registry references unknown views/inventories/environments")
        result["errors"].append("registry has unresolved references")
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
            tids = {t["name"]: t["id"] for t in get("/templates")}
            for c in sp["creates"]:
                tid = tids.get(c["template"])
                if not tid:
                    result["errors"].append(f"schedule {c['template']} @ {c['cron']}: template not found")
                    continue
                st, res = api.call("POST", "/schedules", {"project_id": args.project, "template_id": tid,
                                                          "cron_format": c["cron"], "name": c["name"],
                                                          "active": c["active"], "type": "", "delete_after_run": False})
                if st not in (200, 201):
                    result["errors"].append(f"schedule {c['template']} @ {c['cron']}: HTTP {st} {res}")
            for u in sp["updates"]:
                body = dict(u["live"])
                body.update({"name": u["diff"].get("name", (None, u["live"].get("name")))[1], "active": u["active"],
                             "cron_format": u["cron"]})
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
    elif drift:
        say("report only — nothing written (re-run with --apply; --prune also deletes EXTRA templates)")

    print(json.dumps(result))
    if result["errors"]:
        return 1
    return 0 if (args.apply or not drift) else 2


if __name__ == "__main__":
    sys.exit(main())
