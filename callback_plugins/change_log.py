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
#
# A second file (ANSIBLE_RUN_LOG) is for the alerts (tasks/common/notify.yaml, filter_plugins/run_log.py): host ->
# {"changes": [...], "failures": [{"task", "reason"}, ...]}, the changes since an alert last listed them and the failures
# since the host's last alert, so an alert can say what changed and which step failed with which error. Ignored failures
# are left out. A no_log task gives its name only: Ansible hands callbacks a censored result.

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
import re
import tempfile

from ansible.plugins.callback import CallbackBase

_MAX_ITEMS = 4
_REASON_MAX = 300
_TOLD = "Start a new record for the next alert"   # tasks/common/notify.yaml: what was recorded before it has been told
# Alerts leave the house: mask what looks like a login in an error text (user:password@host, token=..., Bearer ...).
_SECRETS = [(re.compile(r"(://[^/\s:@]+:)[^@\s/]+@"), r"\1***@"),
            (re.compile(r"(?i)\b((?:api[_-]?key|token|password|passwd|secret|authorization)[\"']?\s*[=:]\s*[\"']?)"
                        r"(?:bearer\s+)?[^\s\"',;&}]+"), r"\1***"),
            (re.compile(r"(?i)\bbearer\s+[^\s\"',;]+"), "Bearer ***")]


def _reason(result):
    """Why a task failed, in one short text: its message, or the end of the error output when that says nothing."""
    if "censored" in result:
        return "the error is hidden, because the step handles a password or key"
    msg = str(result.get("msg") or "").strip()
    err = str(result.get("stderr") or result.get("module_stderr") or "").strip()
    if not err and str(result.get("rc", 0)) not in ("0", "None"):
        err = str(result.get("stdout") or "").strip()
    if err and (not msg or msg.startswith(("non-zero return code", "MODULE FAILURE"))):
        err = " ".join(err.split())
        msg = "%s%s" % ("exit code %s: " % result["rc"] if result.get("rc") is not None else "",
                        err if len(err) <= _REASON_MAX else "…" + err[-_REASON_MAX:])
    msg = " ".join(msg.split()) or "no reason given"
    for pattern, new in _SECRETS:
        msg = pattern.sub(new, msg)
    return msg if len(msg) <= _REASON_MAX + 40 else msg[:_REASON_MAX] + "…"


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
        self._run = {}
        self._failed_items = {}
        self._run_path = None

    def v2_playbook_on_start(self, playbook):
        fd, self._path = tempfile.mkstemp(prefix="ansible-change-log-", suffix=".json")
        os.close(fd)
        os.environ["ANSIBLE_CHANGE_LOG"] = self._path
        fd, self._run_path = tempfile.mkstemp(prefix="ansible-run-log-", suffix=".json")
        os.close(fd)
        os.environ["ANSIBLE_RUN_LOG"] = self._run_path
        self._write()

    def _write(self):
        for path, data in ((self._path, self._log), (self._run_path, self._run)):
            if not path:
                continue
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, path)

    def _record(self, result, kind, entry):
        host = self._run.setdefault(result._host.get_name(), {"changes": [], "failures": []})
        host[kind].append(entry)
        self._write()

    def _told(self, result):
        """An alert was sent for the host: the next one starts from here. Changes it did not list stay for a later one, so a
        warning in the middle of a run does not swallow what the alert at its end has to tell."""
        host = self._run.get(result._host.get_name())
        if not host or not result._task.get_name().strip().endswith(_TOLD):
            return
        host["failures"] = []
        if (result._result.get("ansible_facts") or {}).get("_notify_told_changes"):
            host["changes"] = []
        self._write()

    def v2_runner_item_on_failed(self, result):
        label = result._result.get("_ansible_item_label", result._result.get("item"))
        label = "" if isinstance(label, (dict, list)) or label is None else "%s: " % label
        self._failed_items.setdefault(self._key(result), []).append(label + _reason(result._result))

    def v2_runner_on_failed(self, result, ignore_errors=False):
        items = self._failed_items.pop(self._key(result), [])
        self._items.pop(self._key(result), None)
        if ignore_errors:
            return
        reason = _reason(result._result)
        if items and "censored" not in result._result:
            reason = "; ".join(items[:_MAX_ITEMS])
            if len(items) > _MAX_ITEMS:
                reason += " (+%d more)" % (len(items) - _MAX_ITEMS)
        self._record(result, "failures", {"task": result._task.get_name().strip(), "reason": reason})

    def v2_runner_on_unreachable(self, result):
        if not result._task.ignore_unreachable:
            self._record(result, "failures", {"task": result._task.get_name().strip(),
                                              "reason": "no answer over SSH: " + _reason(result._result)})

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
        self._told(result)
        self._failed_items.pop(self._key(result), None)
        if not result._result.get("changed"):
            return
        task = result._task
        # set_fact / add_host / debug report changed for bookkeeping only, not a change on the host; so does a row written to
        # the logging database or an alert sent to Discord.
        if task.action in ("set_fact", "ansible.builtin.set_fact", "add_host", "ansible.builtin.add_host",
                           "debug", "ansible.builtin.debug", "include_vars", "ansible.builtin.include_vars",
                           "ansible.mariadb.mariadb_query", "community.general.discord"):
            self._items.pop(self._key(result), None)
            return
        name = task.get_name().strip()
        items = self._items.pop(self._key(result), [])
        if items:
            shown = ", ".join(items[:_MAX_ITEMS])
            if len(items) > _MAX_ITEMS:
                shown += " (+%d more)" % (len(items) - _MAX_ITEMS)
            name = "%s: %s" % (name, shown)
        self._log.setdefault(result._host.get_name(), []).append(name)
        self._record(result, "changes", name)

    def v2_playbook_on_stats(self, stats):
        for path in (self._path, self._run_path):
            if path:
                try:
                    os.remove(path)
                except OSError:
                    pass
