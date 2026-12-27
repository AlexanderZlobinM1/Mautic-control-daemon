"""Compatibility import for the shared scheduler ring operations."""

import sys

from mcd_scheduler_core import rings

sys.modules[__name__] = rings
