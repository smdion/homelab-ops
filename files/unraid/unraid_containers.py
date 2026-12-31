#!/usr/bin/env python3
"""unraid_containers: what each container on this unRAID host was created with, without any setting's value.

Run on the host by tasks/monitoring/unraid_catalog_check.yaml (ansible.builtin.script); the controller compares the
output with the stack files in vars/definitions/stacks/ (filter_plugins/unraid_catalog.py). Read only.

Environment VALUES never leave the host: many are passwords or tokens, and some hide one inside a longer string
(MeTube's YTDL_OPTIONS). Only names are printed, each with a fingerprint of its value: 8 characters of a sha256, enough to
see that a value changed and too short to work it out from. A changed start command is a sha256 for the same reason.

Output (stdout JSON): [{name, image, network, address, ports, binds, env, env_values, image_env, devices, privileged,
command_sha256 (null when the container runs its image's own command)}, ...]
"""
import hashlib
import json
import subprocess
import sys


def docker(*args):
    return subprocess.run(["docker", *args], check=True, stdout=subprocess.PIPE, universal_newlines=True).stdout


def command_hash(command):
    return hashlib.sha256(json.dumps(command).encode()).hexdigest()


def env_names(env):
    return sorted({e.split("=", 1)[0] for e in env or []})


def env_values(env):
    """{name: fingerprint}, as fingerprint() in filter_plugins/unraid_catalog.py."""
    return {e.split("=", 1)[0]: hashlib.sha256(e.encode()).hexdigest()[:8] for e in env or [] if "=" in e}


def describe(container, image_config):
    """One container's facts. image_config is its image's Config: what the container has without any template."""
    host, config = container["HostConfig"], container["Config"]
    network = host["NetworkMode"]
    if network == "default":
        network = "bridge"
    endpoint = (container["NetworkSettings"].get("Networks") or {}).get(network) or {}
    command = config.get("Cmd")
    changed = command != image_config.get("Cmd")
    return {
        "name": container["Name"].lstrip("/"),
        "image": config["Image"],
        "network": network,
        "address": (endpoint.get("IPAMConfig") or {}).get("IPv4Address"),
        "ports": sorted("%s:%s" % (b["HostPort"], port)
                        for port, binds in (host.get("PortBindings") or {}).items() for b in binds or []),
        "binds": sorted(host.get("Binds") or []),
        "env": env_names(config.get("Env")),
        "env_values": env_values(config.get("Env")),
        "image_env": env_names(image_config.get("Env")),
        "devices": sorted(d["PathOnHost"] for d in host.get("Devices") or []),
        "privileged": bool(host.get("Privileged")),
        "command_sha256": command_hash(command) if changed and command else None,
    }


def main():
    ids = docker("ps", "-aq").split()
    containers = json.loads(docker("inspect", "--type", "container", *ids)) if ids else []
    images = {i: json.loads(docker("image", "inspect", i))[0]["Config"] or {} for i in {c["Image"] for c in containers}}
    print(json.dumps([describe(c, images[c["Image"]]) for c in containers]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
