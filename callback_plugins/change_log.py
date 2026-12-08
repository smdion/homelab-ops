# Record which tasks changed something, per host, so a play can report what a run actually did
# (e.g. the "Detail" of build_ubuntu.yaml's bootstrap notification) instead of a static list.
#
# Enabled in ansible.cfg (callbacks_enabled = change_log). Records only: it prints nothing and never
# changes a result.
#
# How a play reads it: at playbook start the plugin picks a JSON file and puts its path in the
# environment as ANSIBLE_CHANGE_LOG (workers are forked later, so lookups see it). The file maps
# host -> ordered list of "<task name>" or "<task name>: <item label>, ..." entries. Read the list
# length before a section and slice after it to get that section's changes:
#   lookup('file', lookup('env', 'ANSIBLE_CHANGE_LOG')) | from_json
# Without the plugin (env var empty) a play must fall back to its own text.

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = """
    name: change_log
    type: notification
    short_description: Record changed task names per host to a JSON file
    description:
        - Writes host -> [changed task names] to a temp JSON file whose path is exported as ANSIBLE_CHANGE_LOG.
        - Item labels of changed loop items are appended to the task entry (first few only).
    requirements:
        - enable with callbacks_enabled = change_log
"""

import json
import os
import tempfile

from ansible.plugins.callback import CallbackBase

_MAX_ITEMS = 4


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "change_log"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, *args, **kwargs):
        super(CallbackModule, self).__init__(*args, **kwargs)
        self._log = {}
        self._items = {}
        self._path = None

    def v2_playbook_on_start(self, playbook):
        fd, self._path = tempfile.mkstemp(prefix="ansible-change-log-", suffix=".json")
        os.close(fd)
        os.environ["ANSIBLE_CHANGE_LOG"] = self._path
        self._write()

    def _write(self):
        if not self._path:
            return
        tmp = self._path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._log, f)
        os.replace(tmp, self._path)

    @staticmethod
    def _key(result):
        return (result._host.get_name(), result._task._uuid)

    def v2_runner_item_on_ok(self, result):
        if not result._result.get("changed"):
            return
        label = result._result.get("_ansible_item_label", result._result.get("item"))
        if isinstance(label, (dict, list)):
            label = None
        if label is not None:
            self._items.setdefault(self._key(result), []).append(str(label))

    def v2_runner_on_ok(self, result):
        if not result._result.get("changed"):
            return
        task = result._task
        # set_fact / add_host / debug report changed for bookkeeping only, not a change on the host.
        if task.action in ("set_fact", "ansible.builtin.set_fact", "add_host", "ansible.builtin.add_host",
                           "debug", "ansible.builtin.debug", "include_vars", "ansible.builtin.include_vars"):
            return
        name = task.get_name().strip()
        items = self._items.pop(self._key(result), [])
        if items:
            shown = ", ".join(items[:_MAX_ITEMS])
            if len(items) > _MAX_ITEMS:
                shown += " (+%d more)" % (len(items) - _MAX_ITEMS)
            name = "%s: %s" % (name, shown)
        self._log.setdefault(result._host.get_name(), []).append(name)
        self._write()

    def v2_playbook_on_stats(self, stats):
        if self._path:
            try:
                os.remove(self._path)
            except OSError:
                pass
