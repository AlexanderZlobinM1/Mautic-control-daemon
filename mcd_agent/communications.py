"""Periodic outbound reporting for the registered API service."""

from __future__ import annotations

import logging
from pathlib import Path
from sqlite3 import Error as SQLiteError
from threading import Event, Thread
from time import monotonic

from mcd_agent.api import registration_for_state
from mcd_agent.config import load_config
from mcd_agent.state_push import push_state_now
from mcd_agent.scheduled_external_plugin import refresh_installed_plugins


def publish_registered_state(config_path: str, stop: Event) -> None:
    """Use local inventory and the scoped registration, without polling work."""
    component_updater = None
    component_refresh_due = 0.0
    while not stop.is_set():
        interval = 60
        step = "config"
        try:
            cfg = load_config(config_path, allow_recover_from_mcc=False)
            interval = max(15, int(cfg.mcc_push_interval_sec or 60))
            step = "registration"
            registration = registration_for_state(cfg.state_db_path)
            if registration and not stop.is_set():
                step = "publish"
                delivered, _ = push_state_now(cfg, include_signals=True)
                if not delivered:
                    logging.warning("MCD registered state was not acknowledged")
                elif (registration.get("catalog_credential") and getattr(cfg, "plugin_operations", None)
                      and not stop.is_set() and monotonic() >= component_refresh_due
                      and (component_updater is None or not component_updater.is_alive())):
                    component_refresh_due = monotonic() + 300
                    component_updater = Thread(target=refresh_installed_plugins, args=(cfg,),
                                               name="mcd-external-component-sync", daemon=True)
                    component_updater.start()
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
