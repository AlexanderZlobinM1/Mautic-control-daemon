"""Provider declarations for this runtime; no execution or retrieval here."""
from __future__ import annotations

from typing import Any


def native_operations():
    # Concrete fresh installation is external in this line. Parser presence
    # of a compatibility entrypoint is not proof of a ready local handler.
    from mcd_agent.operation_support_native_commands import native_mautic_operations
    return native_mautic_operations()


def scenario_operations(config: Any):
    from mcd_agent.scenario_rules import load_local_command_rules
    return load_local_command_rules(config)
