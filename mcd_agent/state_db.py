"""Compatibility import for the shared scheduler database policy."""

import sys

from mcd_scheduler_core import state_db

sys.modules[__name__] = state_db
