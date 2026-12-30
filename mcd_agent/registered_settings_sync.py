"""Dispatch Advanced Permissions work from accepted registered settings reports."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
from pathlib import Path
import re
from sqlite3 import Error as SQLiteError
from threading import Event
from uuid import UUID

from mcd_agent.instance_settings_push import ACK_KEY, BUNDLE, KIND

CAPABILITY = "registered-settings-sync-advanced-permissions-v1"
IDENTITY = "advanced-permissions-sync-component"
OPERATION = "reconcile-settings"
_FIELDS = {"instance_uid", "root", "mode", "template_id", "sha256", "bootstrap_sha256", "bootstrap_enabled"}
_SHA256 = re.compile(r"[a-f0-9]{64}")


def _version(value) -> tuple[int, int, int]:
    match = re.fullmatch(r"v?(\d{1,6})\.(\d{1,6})\.(\d{1,6})", str(value or ""))
    return tuple(map(int, match.groups())) if match else (0, 0, 0)


def _eligible(instances: list) -> dict:
    targets = {}
    duplicates = set()
    for row in instances:
        if row.get("runtime") != "host" or (row.get("plugin_inventory") or {}).get("status") != "ok":
            continue
        uid, root = row.get("instance_uid"), row.get("root")
        if not isinstance(uid, str) or not uid or not isinstance(root, str) or not Path(root).is_absolute():
            continue
        plugin = next((item for item in row.get("plugins", ()) if item.get("bundle") == BUNDLE), None)
        version = _version(plugin.get("version")) if plugin else (0, 0, 0)
        if version < (1, 4, 1):
            continue
        if uid in targets:
            duplicates.add(uid)
        targets[uid] = (root, version >= (1, 5, 0))
    return {uid: target for uid, target in targets.items() if uid not in duplicates}


def installed(config) -> bool:
    from mcd_agent.custom_scripts import external_component_operation_input_fields, external_component_preflight

    try:
        status = external_component_preflight(config, identity=IDENTITY, refresh=False, repair_cache=False)
        if status.get("status") != "ready" or status.get("descriptor", {}).get("descriptor_schema") != "mcd-external-plugin-v1":
            return False
        return set(external_component_operation_input_fields(config, identity=IDENTITY, operation=OPERATION)) == _FIELDS
    except (KeyError, OSError, RuntimeError, ValueError):
        return False


def _sha(value) -> bool:
    return isinstance(value, str) and bool(_SHA256.fullmatch(value))


def _assignment(row, targets: dict) -> dict | None:
    if not isinstance(row, dict) or row.get("type") != KIND:
        return None
    uid, root = row.get("instance_uid"), row.get("root")
    if not isinstance(uid, str) or uid not in targets or root != targets[uid][0]:
        return None
    if not {"template_id", "sha256"}.issubset(row):
        return None
    template, digest, attachment = row["template_id"], row["sha256"], row.get("bootstrap_sha256")
    try:
        if template is not None and (not isinstance(template, str) or str(UUID(template)) != template):
            return None
    except ValueError:
        return None
    if (digest is not None and (template is None or not _sha(digest))
            or attachment is not None and (digest is None or not _sha(attachment))):
        return None
    return {"instance_uid": uid, "root": root, "mode": "receiver", "template_id": template or "",
            "sha256": digest or "", "bootstrap_sha256": attachment or "",
            "bootstrap_enabled": "true" if targets[uid][1] else "false"}


def _master_jobs(runtime_store, binding: dict, targets: dict) -> list[dict]:
    saved = runtime_store.get_runtime_sync(ACK_KEY)
    if not isinstance(saved, dict) or saved.get("binding") != binding:
        return []
    markers = saved.get("instances")
    if not isinstance(markers, dict):
        return []
    return [
        {"instance_uid": uid, "root": root, "mode": "master", "template_id": "",
         "sha256": marker["sha256"], "bootstrap_sha256": "", "bootstrap_enabled": "true"}
        for uid, (root, bootstrap) in targets.items()
        if bootstrap and isinstance(marker := markers.get(uid), dict)
        and marker.get("root") == root and marker.get("mode") == "master" and _sha(marker.get("sha256"))
    ]


class RegisteredSettingsSync:
    def __init__(self) -> None:
        self.needs_component = False
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcd-settings-sync")
        self._stop = Event()
        self._work = None
        self._settled = set()

    def advertise(self, config, payload: dict) -> bool:
        eligible = _eligible(payload["instances"])
        available = bool(eligible) and installed(config)
        self.needs_component = bool(eligible) and not available
        return available

    def accept(self, config, payload: dict, registration: dict, reply: dict, runtime_store) -> None:
        desired = reply.get("synchronization_desired")
        if (reply.get("status") != "ok" or reply.get("sequence") != registration["sequence"]
                or not isinstance(desired, list) or (self._work is not None and not self._work.done())):
            return
        binding = {key: registration.get(key) for key in ("registration_id", "host_uid", "agent_id", "generation")}
        targets = _eligible(payload["instances"])
        receivers = {}
        ambiguous = set()
        for row in desired:
            if (job := _assignment(row, targets)) is not None:
                uid = job["instance_uid"]
                if uid in receivers:
                    ambiguous.add(uid)
                receivers[uid] = job
        masters = _master_jobs(runtime_store, binding, targets)
        jobs = [job for uid, job in receivers.items() if uid not in ambiguous]
        jobs.extend(job for job in masters if job["instance_uid"] not in receivers)
        if jobs:
            self._work = self._executor.submit(self._run, config, binding, jobs)

    def _run(self, config, binding: dict, jobs: list[dict]) -> None:
        from mcd_agent.api import registration_for_state
        from mcd_agent.custom_scripts import run_external_component_operation
        from mcd_agent.mautic_local_context import load_cached_install

        candidates = set()
        for job in jobs:
            if self._stop.is_set():
                return
            uid, root = job["instance_uid"], job["root"]
            try:
                current = registration_for_state(config.state_db_path)
                if current is None or any(current.get(key) != value for key, value in binding.items()):
                    return
                install = load_cached_install(config, instance_uid=uid, root=root)
                if install.root != root or install.runtime != "host":
                    continue
                detach = job["mode"] == "receiver" and not job["template_id"]
                key = (*binding.values(), uid, root, job["mode"], job["sha256"])
                if detach:
                    candidates.add(key)
                    if key in self._settled:
                        continue
                rc, result = run_external_component_operation(
                    config, identity=IDENTITY, operation=OPERATION, operation_input=job, installed_only=True,
                )
                if rc:
                    logging.warning("MCD Advanced Permissions settings reconciliation failed")
                elif detach:
                    outcome = json.loads(result)
                    if isinstance(outcome, dict) and outcome.get("status") == "unassigned":
                        self._settled.add(key)
            except (OSError, SQLiteError, ValueError, RuntimeError):
                logging.warning("MCD Advanced Permissions settings reconciliation unavailable")
        self._settled.intersection_update(candidates)

    def close(self) -> None:
        self._stop.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
