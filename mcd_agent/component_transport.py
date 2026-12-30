"""Read an external component selected for this registered MCD."""

from __future__ import annotations

import argparse
import json
import logging
from sqlite3 import Error as SQLiteError
from urllib import request
from urllib.parse import quote, urlsplit

from mcd_agent import __version__
from mcd_agent.enrollment import _NoRedirect
from mcd_agent.mcc_transport import mcc_request

MAX_METADATA_BYTES = 2 * 1024 * 1024


class RegisteredComponentTransport:
    def __init__(self, registration: dict, identity: str) -> None:
        origin = registration["mcc_origin"]
        url = urlsplit(origin)
        if (url.scheme != "https" or not url.hostname or url.username or url.password or url.path
                or url.query or url.fragment or not registration.get("catalog_credential")):
            raise ValueError("registered_component_transport_unavailable")
        self._base = origin + f"/api/v1/agent/custom-components/{quote(identity, safe='')}/"
        self._headers = {"Authorization": f"Bearer {registration['catalog_credential']}",
                         "X-MCD-Agent-Version": __version__}
        self._opener = request.build_opener(_NoRedirect())

    def _open(self, resource: str, *, timeout: float):
        return self._opener.open(mcc_request(self._base + resource, headers=self._headers), timeout=timeout)

    def metadata(self, resource: str) -> dict:
        with self._open(resource, timeout=12) as response:
            data = response.read(MAX_METADATA_BYTES + 1)
        if len(data) > MAX_METADATA_BYTES:
            raise ValueError("registered_component_metadata_too_large")
        data = json.loads(data)
        if not isinstance(data, dict):
            raise ValueError("registered_component_metadata_invalid")
        return data

    def download(self, digest: str, size: int, destination) -> None:
        with self._open("artifacts/" + digest, timeout=120) as response:
            remaining = size + 1
            while remaining:
                chunk = response.read(min(remaining, 64 * 1024))
                if not chunk:
                    break
                destination.write(chunk)
                remaining -= len(chunk)


def main() -> int:
    from mcd_agent.config import load_config
    from mcd_agent.scheduled_external_plugin import refresh_installed_plugins

    parser = argparse.ArgumentParser(description="Refresh selected installed-plugin components")
    parser.add_argument("--config", required=True)
    parser.add_argument("--advanced-permissions-settings", action="store_true")
    args = parser.parse_args()
    try:
        cfg = load_config(args.config, allow_recover_from_mcc=False)
        refresh_installed_plugins(cfg)
        if args.advanced_permissions_settings:
            from mcd_agent.api import registration_for_state
            from mcd_agent.custom_scripts import external_component_preflight
            from mcd_agent.registered_settings_sync import IDENTITY, installed

            registration = registration_for_state(cfg.state_db_path)
            if registration and registration.get("catalog_credential") and not installed(cfg):
                external_component_preflight(cfg, identity=IDENTITY, update_plugins=True,
                                             registered_catalog=registration)
    except (OSError, ValueError, RuntimeError, SQLiteError) as exc:
        logging.warning("MCD external component refresh failed (%s)", type(exc).__name__)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
