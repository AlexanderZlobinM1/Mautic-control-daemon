"""Periodic outbound reporting for the registered API service."""

from __future__ import annotations

import logging
from sqlite3 import Error as SQLiteError
from threading import Event

from mcd_agent.api import registration_for_state
from mcd_agent.config import load_config
from mcd_agent.state_push import push_state_now


def publish_registered_state(config_path: str, stop: Event) -> None:
    """Use local inventory and the scoped registration, without polling work."""
    while not stop.is_set():
        interval = 60
        try:
            cfg = load_config(config_path, allow_recover_from_mcc=False)
            interval = max(15, int(cfg.mcc_push_interval_sec or 60))
            if registration_for_state(cfg.state_db_path) and not stop.is_set():
                delivered, _ = push_state_now(cfg, include_signals=True, registered_only=True)
                if not delivered:
                    logging.warning("MCD registered state was not acknowledged")
        except (OSError, ValueError, RuntimeError, SQLiteError) as exc:
            logging.warning("MCD registered state tick failed (%s)", type(exc).__name__)
        stop.wait(interval)
