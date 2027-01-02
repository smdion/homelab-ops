#!/usr/bin/env python3
"""The unRAID container catalog is complete and would run as compose (plan PR 20a). Static: no vault, no hosts.

The stacks an unRAID server runs (vars/definitions/stacks/) record containers that unRAID's dockerman deploys, so no deploy
ever proves an entry right. This check does what it can without one:

  1. every stack is known, used by a host (`unraid_host.stacks` in hosts.yaml), has containers and is not a Compose stack
     as well; no key is also a Compose container's
  2. every entry has an image, a tag, its appdata paths (homelab.backup.paths, matching its appdata binds) and only
     fields compose.j2 renders
  3. every ${VAR} an entry uses is a stack global or has its value in `env:`, and none is there for nothing
  4. homelab.restore.app and app_definitions `containers` name the same containers
  5. two containers on one host never share a name, a published port or a fixed address, and a fixed address belongs
     to a network declared for that host in unraid_docker_networks
  6. each stack rendered through roles/docker_stacks/templates/compose.j2 is valid against the compose-spec schema

And for the Compose containers too:

  7. every homelab.* label is one that something reads, for that kind of container (a misspelled one does nothing, and
     nobody notices)

scripts/schemas/compose-spec.schema.json is an unmodified copy of schema/compose-spec.json from
github.com/compose-spec/compose-spec at commit 6b3a2a93e77c (2026-11-17, Apache-2.0).

Whether the catalog matches what runs is a live question, which this check cannot answer.

Usage: python3 scripts/check_container_catalog.py     (exit 1 with the problems listed)
"""
import ipaddress
import json
import re
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "filter_plugins")]
import definitions  # noqa: E402
import stack_env  # noqa: E402
import unraid_catalog as uc  # noqa: E402
from service_catalog import split_port_mapping  # noqa: E402

TEMPLATE = ROOT / "roles" / "docker_stacks" / "templates" / "compose.j2"
SCHEMA = ROOT / "scripts" / "schemas" / "compose-spec.schema.json"
APPDATA = ("${APPSDIR}/", "/mnt/user/appdata/", "/mnt/cache/appdata/")
GLOBALS = {"MEM_LIMIT": "0", "RESTART": "unless-stopped", "TZ": "UTC", "PUID": "99", "PGID": "100", "UMASK": "022",
           "APPSDIR": "/mnt/user/appdata"}
VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
ENTRY_FIELDS = {"image", "tag", "stack", "env", "compose"}
# The homelab.* labels something reads (vars/definitions/stacks/README.md says what each does)
SHARED_LABELS = {"backup.paths", "restore.app", "restore.health_url", "restore.health_status"}
UNRAID_LABELS = SHARED_LABELS | {"backup.keep_running", "update.exclude", "presence"}
COMPOSE_LABELS = SHARED_LABELS | {
    "backup.exclude", "health_timeout", "wait_port", "deploy_check", "deploy_check_timeout", "test.skip_health",
    "test.skip_start"} | {"proxy." + name for name in (
        "subdomain", "aliases", "auth", "external", "websocket", "buffering", "error_pages", "port", "proto",
        "upstream_name", "complex")}


def load(root=ROOT):
    defs = definitions.load(root)
    networks = yaml.safe_load((root / "vars" / "definitions" / "network_definitions.yaml").read_text())
    return {
        "containers": defs["unraid_container_definitions"],
        "stacks": defs["unraid_stack_definitions"],
        "networks": networks["unraid_docker_networks"],
        "hosts": defs["unraid_host_stacks"],
        "apps": defs["app_definitions"],
        "compose_containers": defs["container_definitions"],
        "compose_stacks": defs["stack_definitions"],
    }


def template_fields():
    """The compose: fields compose.j2 reads (`c.<field>`); anything else would be dropped without a word."""
    return set(re.findall(r"\bc\.([a-z_]+)", TEMPLATE.read_text()))


def stack_problems(cat):
    out = []
    used = {s for stacks in cat["hosts"].values() for s in stacks}
    for host, stacks in cat["hosts"].items():
        out += ["%s: unknown unRAID stack %s" % (host, s) for s in stacks if s not in cat["stacks"]]
    for stack in cat["stacks"]:
        if stack not in used:
            out.append("stack %s: no unRAID host runs it" % stack)
        if stack in cat["compose_stacks"]:
            out.append("stack %s: also in stack_definitions" % stack)
        if not uc.host_entries([stack], cat["containers"]):
            out.append("stack %s: no containers" % stack)
    for key, entry in cat["containers"].items():
        if entry.get("stack") not in cat["stacks"]:
            out.append("%s: unknown stack %s" % (key, entry.get("stack")))
        if key in cat["compose_containers"]:
            out.append("%s: also a key in container_definitions" % key)
    return out


def _appdata_dirs(compose):
    """The entry's appdata bind sources, as paths under /mnt/user/appdata."""
    out = []
    for bind in compose.get("volumes") or []:
        source = str(bind).replace("${APPSDIR}", "/mnt/user/appdata").split(":")[0]
        if str(bind).startswith(APPDATA):
            out.append(source.replace("/mnt/cache/", "/mnt/user/", 1).rstrip("/"))
    return out


def entry_problems(key, entry, fields):
    out = []
    compose = entry.get("compose") or {}
    for field in ("image", "tag"):
        if not entry.get(field):
            out.append("%s: no %s" % (key, field))
    unknown = sorted(set(entry) - ENTRY_FIELDS) + sorted("compose." + f for f in set(compose) - fields)
    if unknown:
        out.append("%s: field(s) nothing renders: %s" % (key, ", ".join(unknown)))

    listed = [p for p in str((compose.get("labels") or {}).get("homelab.backup.paths", "")).split(",") if p]
    binds = _appdata_dirs(compose)
    for bind in binds:
        if not any(bind == p or bind.startswith(p + "/") for p in listed):
            out.append("%s: appdata bind %s is not under homelab.backup.paths" % (key, bind))
    for path in listed:
        if not any(b == path or b.startswith(path + "/") for b in binds):
            out.append("%s: homelab.backup.paths names %s, which it does not mount" % (key, path))

    refs = set(VAR.findall(json.dumps(compose))) - set(GLOBALS)
    known = set(entry.get("env") or {})
    if refs - known:
        out.append("%s: ${%s} is not in env:" % (key, "}, ${".join(sorted(refs - known))))
    if known - refs:
        out.append("%s: listed but never used: %s" % (key, ", ".join(sorted(known - refs))))
    return out


def label_problems(cat):
    out = []
    for containers, known, kind in ((cat["containers"], UNRAID_LABELS, "an unRAID"),
                                    (cat["compose_containers"], COMPOSE_LABELS, "a Compose")):
        for key, entry in containers.items():
            labels = (entry.get("compose") or {}).get("labels") or {}
            out += ["%s: nothing reads the label %s on %s container" % (key, label, kind) for label in sorted(labels)
                    if label.startswith("homelab.") and label.removeprefix("homelab.") not in known]
    return out


def restore_problems(cat):
    """homelab.restore.app against the containers of the apps that have no compose stack."""
    labelled, declared = {}, {}
    for key, entry in cat["containers"].items():
        app = ((entry.get("compose") or {}).get("labels") or {}).get("homelab.restore.app")
        if app:
            labelled.setdefault(app, set()).add(uc.container_name(key, entry))
    for app, spec in cat["apps"].items():
        if "stack" not in spec and spec.get("containers"):
            declared[app] = set(spec["containers"])
    return ["restore app %s: labels name %s, app_definitions names %s"
            % (app, sorted(labelled.get(app, [])), sorted(declared.get(app, [])))
            for app in sorted(set(labelled) | set(declared)) if labelled.get(app) != declared.get(app)]


def host_problems(cat):
    out = []
    for host, stacks in cat["hosts"].items():
        seen = {}
        for key, entry in uc.host_entries(stacks, cat["containers"]).items():
            compose = entry.get("compose") or {}
            claims = ["name " + uc.container_name(key, entry)]
            for port in compose.get("ports") or []:
                published, _, proto = split_port_mapping(port)
                if published:
                    claims.append("port %s/%s" % (published, proto))
            address = compose.get("static_ip")
            if address:
                claims.append("address " + address)
                network = (cat["stacks"].get(entry["stack"]) or {}).get("network")
                declared = (cat["networks"].get(host) or {}).get(network)
                if not declared:
                    out.append("%s: %s has a static_ip but %s has no network %s in unraid_docker_networks"
                               % (host, key, host, network))
                elif ipaddress.ip_address(address) not in ipaddress.ip_network(declared["subnet"]):
                    out.append("%s: %s static_ip %s is outside %s" % (host, key, address, declared["subnet"]))
            for claim in claims:
                if claim in seen:
                    out.append("%s: %s and %s share %s" % (host, seen[claim], key, claim))
                seen.setdefault(claim, key)
    return out


def render_stack(stack, cat):
    """The stack as compose would read it: compose.j2 rendered as Ansible does, ${VARS} filled in."""
    from jinja2 import Environment, StrictUndefined
    env = Environment(trim_blocks=True, undefined=StrictUndefined)
    env.filters["to_json"] = json.dumps
    env.filters["bool"] = lambda v: str(v).lower() in ("true", "yes", "1")
    text = env.from_string(TEMPLATE.read_text()).render(
        container_definitions=cat["containers"], stack_definitions=cat["stacks"], _current_stack=stack)
    values = dict(GLOBALS)
    for entry_key, entry in uc.host_entries([stack], cat["containers"]).items():
        prefix = stack_env.image_prefix(entry_key, entry)
        values[prefix + "_IMAGE"], values[prefix + "_TAG"] = entry["image"], entry["tag"]

    def fill(node):
        # After parsing, as compose does: filled in before, an unquoted 022 would become the number 18.
        if isinstance(node, dict):
            return {k: fill(v) for k, v in node.items()}
        if isinstance(node, list):
            return [fill(v) for v in node]
        # An unknown name becomes "value": entry_problems reports it.
        return VAR.sub(lambda m: values.get(m.group(1), "value"), node) if isinstance(node, str) else node
    return fill(yaml.safe_load(text))


def compose_problems(cat):
    try:
        import jsonschema
    except ImportError:
        return ["jsonschema is not installed (it comes with ansible-lint in CI)"]
    validator = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text()))
    out = []
    for stack in cat["stacks"]:
        try:
            compose = render_stack(stack, cat)
        except Exception as e:  # noqa: BLE001 - any render or parse failure is the finding
            out.append("stack %s: does not render: %s" % (stack, str(e).splitlines()[0]))
            continue
        out += ["stack %s: %s: %s" % (stack, "/".join(str(p) for p in err.path), err.message)
                for err in validator.iter_errors(compose)]
    return out


def run(cat=None):
    cat = cat or load()
    problems = stack_problems(cat)
    fields = template_fields()
    for key, entry in cat["containers"].items():
        problems += entry_problems(key, entry, fields)
    return problems + label_problems(cat) + restore_problems(cat) + host_problems(cat) + compose_problems(cat)


def main():
    cat = load()
    problems = run(cat)
    if problems:
        print("check_container_catalog: %d problem(s)" % len(problems))
        for p in problems:
            print("  - " + p)
        return 1
    n = sum(len(uc.host_entries(s, cat["containers"])) for s in cat["hosts"].values())
    print("check_container_catalog: ok (%d containers on %d unRAID hosts)" % (n, len(cat["hosts"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
