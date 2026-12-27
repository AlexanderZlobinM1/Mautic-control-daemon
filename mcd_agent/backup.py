"""Compatibility import for the backup implementation now supplied by its provider."""

import sys

from mcd_backup_provider import backup as _provider

sys.modules[__name__] = _provider
