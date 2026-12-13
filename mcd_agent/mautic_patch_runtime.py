"""Background and operator entry points use the same published catalog facade."""
from __future__ import annotations

from pathlib import Path
from typing import Any
import uuid
import json
import os
import tempfile


def run(config: Any, install: Any, *, phase: str, operation: str = "apply",
        trigger: str = "daemon_reconcile", run_id: str | None = None) -> dict[str, Any]:
    from mcd_agent.mautic_patch_operation import run as operation_run
    if operation == "rollback" and not run_id:
        return {"status": "error", "reason": "rollback_run_id_required", "root": install.root}
    if config is None:
        return {"status": "error", "reason": "catalog_configuration_required", "root": install.root}
    if not getattr(install, "instance_uid", None):
        return {"status": "error", "reason": "cached_instance_uid_required", "root": install.root}
    result = operation_run(config, instance_uid=install.instance_uid,
        run_id=run_id or uuid.uuid4().hex, phase=phase, operation=operation, trigger=trigger)
    return dict(result, root=install.root, patches=result.get("records", []))


def reconcile(config: Any, installs: list[Any], *, phase: str) -> list[dict[str, Any]]:
    pause = Path(getattr(config, "scheduler_pause_flag_path", "/opt/mcd/var/scheduler.pause"))
    results = []
    for install in installs:
        if pause.exists():
            break
        results.append(run(config, install, phase=phase))
    return results


def _save_local_receipt(root: Path, run_id: str, receipt: dict[str, Any]) -> Path:
    directory = root / ".mcd" / "patch-plan-v3"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory / f"{run_id}.evidence.json"
    fd, temporary = tempfile.mkstemp(prefix=f".{run_id}.", suffix=".tmp", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return path
