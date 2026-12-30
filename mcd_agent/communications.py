"""Regular and event-driven outbound reports for the registered API service."""

from __future__ import annotations

import logging
from pathlib import Path
from sqlite3 import Error as SQLiteError
import subprocess
import sys
from threading import Event
from time import monotonic

from mcd_agent.api import registration_for_state
from mcd_agent.config import load_config
from mcd_agent.instance_settings_push import InstanceSettingsPush
from mcd_agent.registered_settings_sync import RegisteredSettingsSync
from mcd_agent.state_push import push_state_now


def publish_registered_state(config_path: str, stop: Event) -> None:
    """Use local inventory and the scoped registration, without polling work."""
    settings = InstanceSettingsPush()
    settings_sync = RegisteredSettingsSync()
    telemetry_due = 0.0
    component_updater = None
    component_refresh_due = 0.0
    try:
        while not stop.is_set():
            if component_updater is not None and component_updater.poll() is not None:
                component_updater = None
            now = monotonic()
            periodic = now >= telemetry_due
            if periodic:
                telemetry_due = now + 60
            step = "config"
            delivered = False
            try:
                cfg = load_config(config_path, allow_recover_from_mcc=False)
                if periodic:
                    telemetry_due = now + max(15, int(cfg.mcc_push_interval_sec or 60))
                step = "registration"
                registration = registration_for_state(cfg.state_db_path)
                if registration and not stop.is_set():
                    step = "publish"
                    delivered, _ = push_state_now(cfg, include_signals=periodic, settings_push=settings,
                                                  settings_sync=settings_sync)
                    if not delivered:
                        logging.warning("MCD registered state was not acknowledged")
                    elif (periodic and registration.get("catalog_credential")
                          and (getattr(cfg, "plugin_operations", None) or settings_sync.needs_component)
                          and not stop.is_set() and now >= component_refresh_due and component_updater is None):
                        component_refresh_due = now + 300
                        step = "component_update"
                        argv = [sys.executable, "-I", "-m", "mcd_agent.component_transport", "--config", config_path]
                        if settings_sync.needs_component:
                            argv.append("--advanced-permissions-settings")
                        component_updater = subprocess.Popen(
                            argv,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True,
                        )
                else:
                    settings.watch.update(set())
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
            delay = max(0.0, telemetry_due - monotonic())
            if settings.pending or (not periodic and not delivered):
                delay = min(delay, 5.0)
            settings.watch.wait(stop, delay)
    finally:
        settings_sync.close()
        settings.watch.close()
