#!/usr/bin/env python3
# check_image_updates — proactive "a newer version is available" detector for
# version-pinned Docker containers. Run on a docker host by maintain_health.yaml.
#
# For every RUNNING container whose image tag is a comparable version (auto-derived,
# never a hardcoded list), it asks the registry for the newest STABLE tag in the same
# version family and reports whether that is newer than what is running. Containers on
# rolling tags (latest, nightly, branch tags, …) and local/un-pullable images are
# skipped — they are handled by update_systems.yaml, not this proactive check.
#
# Registry access is via skopeo run as a throwaway container (no host install, and it
# handles pagination/auth uniformly across ghcr / docker.io / lscr):
#   docker run --rm <skopeo_image> list-tags docker://<repo>
#
# Output: a single JSON object on stdout:
#   {"results": [{"container","repo","current","latest","newer","error"}, ...]}
#   plus a top-level "error" when docker ps itself failed (results is then empty).
#   A row with "error" set (registry failure, or no upstream tag to compare with)
#   means "unknown": its newer/latest say nothing about the image.
# The fragile version parsing lives here (testable in isolation), NOT in Jinja.
#
# Usage:
#   check_image_updates.py [--skopeo-image IMG] [--exclude a,b,c] [--timeout SECS]
#                          [--same-version follower=leader,...]
#   --exclude matches a container NAME or a substring of the image ref.
#   --same-version: two containers that only work together on the same version (`same_version_as` in the definitions).
#   Only a version that BOTH images have is offered, on the leader's row (its repo names both images). The follower's
#   row is never newer, so the pair is one item, and only when it can be updated.
#   Exit code is always 0 unless argument parsing fails; per-image problems are
#   reported as {"error": ...} so one bad image never fails the health run.

import argparse
import json
import re
import subprocess

# Tags that are rolling/branch pointers, not comparable versions.
ROLLING_TAGS = {
    "latest", "stable", "edge", "develop", "dev", "devel", "main", "master",
    "nightly", "rolling", "beta", "alpha", "canary", "test", "testing",
    "insiders", "unstable", "next", "release", "current", "",
}
# Pre-release / non-stable markers that disqualify a candidate upstream tag.
PRERELEASE_RE = re.compile(
    r"(?:^|[-._])(?:rc|alpha|beta|dev|devel|nightly|snapshot|snap|pre|preview|"
    r"test|testing|canary|insiders|unstable|next|edge|m\d+|b\d+|a\d+)(?:[-._]|\d|$)",
    re.IGNORECASE,
)
# A comparable version tag: optional leading v, dotted ints, optional -suffix
# (e.g. 2026.5.3, 16-alpine, 2, v1.2.3, 16.3-alpine). The suffix must be
# non-numeric-led so "16.3" splits as version, "16-alpine" as version+suffix.
VERSION_RE = re.compile(r"^v?(\d+(?:\.\d+)*)(-[A-Za-z][\w.\-]*)?$")


def parse_version(tag):
    """Return (components:tuple[int], suffix:str) for a comparable tag, else None."""
    m = VERSION_RE.match(tag)
    if not m:
        return None
    nums = tuple(int(x) for x in m.group(1).split("."))
    suffix = m.group(2) or ""
    return nums, suffix


def split_ref(image):
    """Split a docker image reference into (repo_without_tag, tag).

    Handles optional registry[:port]/ prefix and @sha256 digests. If no tag is
    present the tag is '' (rolling — will be skipped)."""
    ref = image.split("@", 1)[0]  # drop digest
    # Separate a possible :tag from the last path segment only (registry ports
    # contain ':' but always precede a '/').
    if "/" in ref:
        head, last = ref.rsplit("/", 1)
        if ":" in last:
            name, tag = last.rsplit(":", 1)
            return f"{head}/{name}", tag
        return ref, ""
    if ":" in ref:
        name, tag = ref.rsplit(":", 1)
        return name, tag
    return ref, ""


def is_excluded(container, image, excludes):
    for ex in excludes:
        if not ex:
            continue
        if ex == container or ex in image:
            return True
    return False


def skopeo_tags(repo, skopeo_image, timeout):
    """Return list of upstream tags for repo, or raise on failure."""
    proc = subprocess.run(
        ["docker", "run", "--rm", skopeo_image, "list-tags", f"docker://{repo}"],
        capture_output=True, text=True, timeout=timeout,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise RuntimeError(err[-1] if err else f"skopeo exit {proc.returncode}")
    return json.loads(proc.stdout).get("Tags", [])


def at_precision(nums, width):
    """nums cut or zero-padded to `width` components: the pin's own precision.

    A pin is a pointer at its own precision: `16-alpine` follows every 16.x, so a
    `16.4-alpine` (16 at that precision) is inside its line, not newer. A shorter
    candidate is zero-padded (`27.0` against `26.8.1` is 27.0.0), so a release
    published with fewer components is still compared, not skipped (remediation #18).
    """
    return tuple(nums[:width]) + (0,) * (width - len(nums))


def newest_in_family(cur_nums, cur_suffix, tags):
    """Newest stable upstream version tag in the same family (same suffix) as the
    current pin, compared at the pin's precision (at_precision). On a tie the tag
    with the pin's own shape wins, then the longer version. Returns (tag, key) or
    None when no upstream tag is comparable; key is the tag at the pin's precision."""
    best = None
    width = len(cur_nums)
    for t in tags:
        if PRERELEASE_RE.search(t):
            continue
        parsed = parse_version(t)
        if not parsed:
            continue
        nums, suffix = parsed
        if suffix != cur_suffix:
            continue
        rank = (at_precision(nums, width), len(nums) == width, nums)
        if best is None or rank > best[1]:
            best = (t, rank)
    return (best[0], best[1][0]) if best else None


def check_container(container, image, args, follower_image=None):
    """One result row, or None for a tag that is no version. With follower_image (the image of the container that must run
    the same version) only the tags both repositories have count."""
    repo, tag = split_ref(image)
    if tag.lower() in ROLLING_TAGS:
        return None  # rolling — not our concern
    parsed = parse_version(tag)
    if not parsed:
        return None  # branch/word tag (e.g. preview-OIDC) — skip
    cur_nums, cur_suffix = parsed
    result = {"container": container, "repo": repo, "current": tag,
              "latest": tag, "newer": False, "error": None}
    try:
        tags = skopeo_tags(repo, args.skopeo_image, args.timeout)
        if follower_image:
            follower_repo = split_ref(follower_image)[0]
            result["repo"] = f"{repo} + {follower_repo}"
            both = set(skopeo_tags(follower_repo, args.skopeo_image, args.timeout))
            tags = [t for t in tags if t in both]
    except subprocess.TimeoutExpired:
        result["error"] = "skopeo timeout"
        return result
    except Exception as e:  # noqa: BLE001 — any registry/parse failure is non-fatal
        result["error"] = str(e)[:200]
        return result
    best = newest_in_family(cur_nums, cur_suffix, tags)
    if best is None:
        # Nothing upstream to compare with: unknown, never "up to date" (remediation #18).
        result["error"] = "no comparable tag in this version family"
        return result
    result["latest"] = best[0]
    result["newer"] = best[1] > cur_nums
    return result


def running_containers():
    """Return ([(name, image), ...], error). error is None when docker ps worked, else its last error line
    (e.g. a socket permission error when not run as root on unRAID), so a failure is not mistaken for no
    containers."""
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{.Names}}\t{{.Image}}"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return [], f"docker ps: {e}"[:200]
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip().splitlines()
        return [], (f"docker ps exit {proc.returncode}: " + (err[-1] if err else ""))[:200]
    out = []
    for line in proc.stdout.splitlines():
        if "\t" in line:
            name, image = line.split("\t", 1)
            out.append((name.strip(), image.strip()))
    return out, None


def follower_row(container, image):
    """The row of a container whose leader carries the pair's update: known, and nothing to do here."""
    repo, tag = split_ref(image)
    return {"container": container, "repo": repo, "current": tag, "latest": tag, "newer": False, "error": None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--skopeo-image", default="quay.io/skopeo/stable")
    ap.add_argument("--exclude", default="", help="comma list of container names or image substrings")
    ap.add_argument("--same-version", default="", help="comma list of follower=leader container names")
    ap.add_argument("--timeout", type=int, default=60, help="per-image skopeo timeout (s)")
    # Test hook: check a single image ref without docker ps.
    ap.add_argument("--image", help="check one image ref (container name defaults to '_test')")
    ap.add_argument("--container", default="_test")
    args = ap.parse_args()
    excludes = [e.strip() for e in args.exclude.split(",") if e.strip()]

    error = None
    if args.image:
        pairs = [(args.container, args.image)]
    else:
        pairs, error = running_containers()

    checked = {name: image for name, image in pairs if not is_excluded(name, image, excludes)}
    # Only pairs that both run here; a follower alone is checked like any other container
    leader_of = {follower: leader for follower, _, leader in (p.strip().partition("=") for p in args.same_version.split(","))
                 if follower in checked and leader in checked}
    follower_of = {leader: follower for follower, leader in leader_of.items()}

    results = []
    for name, image in checked.items():
        if name in leader_of:
            r = follower_row(name, image)
        else:
            r = check_container(name, image, args, checked.get(follower_of.get(name)))
        if r is not None:
            results.append(r)
    output = {"results": results}
    if error:
        output["error"] = error
    print(json.dumps(output))


if __name__ == "__main__":
    main()
