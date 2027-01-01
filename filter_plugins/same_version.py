"""Containers that only work together on the same version: `same_version_as: <catalog key>` in a container's definition.

same_version_pairs: ["<container>=<the one it follows>"] with the live container names, for the image check of the health run
(files/docker/check_image_updates.py --same-version), which then offers only a version that both have.
same_version_problems: what is wrong with these entries. scripts/check_catalog_conflicts.py fails CI on any.
"""


def _name(key, entry):
    """The live container name, by the rule compose.j2 uses."""
    compose = entry.get('compose') or {}
    return compose.get('container_name') or compose.get('service_name') or key.replace('_', '-')


def same_version_pairs(containers):
    return [_name(key, entry) + '=' + _name(entry['same_version_as'], containers[entry['same_version_as']])
            for key, entry in (containers or {}).items() if (entry or {}).get('same_version_as')]


def same_version_problems(containers):
    problems = []
    for key, entry in (containers or {}).items():
        leader = (entry or {}).get('same_version_as')
        if not leader:
            continue
        other = containers.get(leader)
        if leader == key or not other:
            problems.append(f'container {key}: same_version_as names {leader!r}, which is not another container')
        elif other.get('same_version_as'):
            problems.append(f'container {key}: same_version_as names {leader}, which follows a third one itself')
        elif other.get('stack') != entry.get('stack'):
            problems.append(f'container {key}: {leader} is in another stack, so the two are not deployed together')
        elif str(other.get('tag')) != str(entry.get('tag')):
            problems.append(f"container {key} is on {entry.get('tag')} and {leader} on {other.get('tag')}: "
                            f'they only work together on the same version, so raise both in one change')
    return problems


class FilterModule:
    def filters(self):
        return {'same_version_pairs': same_version_pairs}
