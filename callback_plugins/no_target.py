# Fail a run that was told where to work and reached no machine there.
#
# Ansible skips a play whose hosts match nothing ("skipping: no hosts matched") and still ends with success: a group name
# with a typo, or a --limit that leaves out the chosen machine, then looks like a finished backup or update.
#
# Enabled in ansible.cfg (callbacks_enabled = change_log, no_target). It must come last there: it ends the run, and the
# other plugins clean up at the same moment.
#
# The run fails when both are true:
#   - a play matched no host although the target was given for this run: `hosts:` is filled from a variable, or --limit is set
#   - no play of the run had another target than localhost
# A play with a fixed group that happens to be empty is not a mistake and stays allowed.

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = """
    name: no_target
    type: notification
    short_description: Fail a run whose chosen target matched no machine
    description:
        - Ends the run with exit code 1 when its hosts came from a variable or --limit and no machine was matched.
    requirements:
        - enable with callbacks_enabled = no_target, as the last one
"""

import sys

from ansible import context
from ansible.plugins.callback import CallbackBase


def _pattern(hosts):
    return ":".join(hosts) if isinstance(hosts, (list, tuple)) else str(hosts)


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "no_target"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, *args, **kwargs):
        super(CallbackModule, self).__init__(*args, **kwargs)
        self._play = None      # the current play: (hosts pattern, was the target given for this run)
        self._matched = []     # patterns of the plays that had hosts
        self._missed = []      # patterns of the plays that had none, target given

    def _close_play(self):
        if self._play:
            self._matched.append(self._play[0])
        self._play = None

    def v2_playbook_on_play_start(self, play):
        self._close_play()
        source = (play.get_ds() or {}).get("hosts", "")
        self._play = (_pattern(play.hosts), "{{" in _pattern(source) or bool(context.CLIARGS.get("subset")))

    def v2_playbook_on_no_hosts_matched(self):
        pattern, given = self._play or ("", False)
        self._play = None      # Ansible announces the play first, then that nothing matched
        if given and pattern != "localhost":
            self._missed.append(pattern)

    def v2_playbook_on_stats(self, stats):
        self._close_play()
        if not self._missed or any(p != "localhost" for p in self._matched):
            return
        limit = context.CLIARGS.get("subset")
        self._display.error("No machine matches %s%s. No machine was touched, so this run counts as failed." % (
            " or ".join("'%s'" % p for p in dict.fromkeys(self._missed)),
            " within --limit '%s'" % limit if limit else ""))
        # Not an exception: Ansible turns those from a callback into a warning
        sys.exit(1)
