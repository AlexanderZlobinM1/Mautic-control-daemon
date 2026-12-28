"""Periodic outbound reporting for the registered API service."""

from __future__ import annotations

import logging
from pathlib import Path
from sqlite3 import Error as SQLiteError
from threading import Event

from mcd_agent.api import registration_for_state
from mcd_agent.config import load_config
from mcd_agent.state_push import push_state_now


def publish_registered_state(config_path: str, stop: Event) -> None:
    """Use local inventory and the scoped registration, without polling work."""
    while not stop.is_set():
        interval = 60
        step = "config"
        try:
            cfg = load_config(config_path, allow_recover_from_mcc=False)
            interval = max(15, int(cfg.mcc_push_interval_sec or 60))
            step = "registration"
            if registration_for_state(cfg.state_db_path) and not stop.is_set():
                step = "publish"
                delivered, _ = push_state_now(cfg, include_signals=True)
                if not delivered:
                    logging.warning("MCD registered state was not acknowledged")
        except SQLiteError as exc:
            location = exc.__traceback__
            while location is not None and location.tb_next is not None:
                location = location.tb_next
            logging.warning(
                "MCD registered state tick failed (stage=%s sqlite=%s source=%s:%s)",
                step, getattr(exc, "sqlite_errorname", type(exc).__name__),
                Path(location.tb_frame.f_code.co_filename).name if location else "?",
                location.tb_lineno if location else 0,
            )
        except (OSError, ValueError, RuntimeError) as exc:
            logging.warning("MCD registered state tick failed (stage=%s type=%s)", step, type(exc).__name__)
        stop.wait(interval)
