# Stop a run that was asked to be a dry run and would not be one.
#
# Every job's form in Semaphore has the field "Dry run" (semaphore_template_defaults in vars/configs/semaphore_templates.yaml);
# it arrives as the extra var dry_run=yes or no. inventory_plugins/homelab_definitions.py turns yes into check mode, so
# there is one kind of dry run and no playbook reads the option. This is the safety net under it: another inventory, or an
# Ansible that reads check mode earlier, would otherwise do the work for real.
#
# Enabled in ansible.cfg (callbacks_enabled). It looks while Ansible loads it, after the inventory and before any plugin has
# begun: change_log makes its files when the playbook starts, and nobody would delete them.

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = """
    name: dry_run
    type: notification
    short_description: Stop a run whose dry_run option is not honoured
    description:
        - Ends the run with exit code 1 when dry_run=yes did not switch check mode on, or when it is not yes or no.
    requirements:
        - enable with callbacks_enabled = dry_run
"""

import sys

from ansible import context
from ansible.parsing.dataloader import DataLoader
from ansible.plugins.callback import CallbackBase
from ansible.utils.vars import load_extra_vars


class CallbackModule(CallbackBase):
    CALLBACK_VERSION = 2.0
    CALLBACK_TYPE = "notification"
    CALLBACK_NAME = "dry_run"
    CALLBACK_NEEDS_ENABLED = True

    def __init__(self, *args, **kwargs):
        super(CallbackModule, self).__init__(*args, **kwargs)
        asked = load_extra_vars(DataLoader()).get("dry_run", "no")
        if asked not in ("yes", "no"):   # only the text: the queries on Semaphore's task table look for it too
            self._stop("dry_run is %r, and it can only be yes or no." % (asked,))
        if asked == "yes" and not context.CLIARGS.get("check"):
            self._stop("dry_run=yes did not switch the dry run on (only inventory.yaml does that). Use --check.")

    def _stop(self, why):
        self._display.error("Nothing was changed: %s" % why)
        # Not an exception: Ansible turns those from a callback into a warning
        sys.exit(1)
