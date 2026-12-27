"""Compatibility import for the external queue provider."""

import sys

from mcd_mautic_queue_provider import queue

sys.modules[__name__] = queue
