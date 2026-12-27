"""Compatibility adapter from the MCD ingress to the existing manual queue."""

from contextlib import closing
from pathlib import Path
import sqlite3
from typing import Any, Mapping

from mcd_agent.executor import build_mautic_exec_args
from mcd_agent.maintenance_mode import instance_maintenance_paused
from mcd_agent.mautic_local_context import load_cached_install
from mcd_agent.state_backend import normalized_state_backend


_TASKS = {
    "segments-update": ("segments:update", "segment", "segment_id"),
    "campaigns-rebuild": ("campaigns:rebuild", "campaign_rebuild", "campaign_id"),
    "campaign-trigger": ("campaign:trigger", "campaign_trigger", "campaign_id"),
    "cache-clear": ("cache:clear", "cache_clear", None),
    "cache-warm": ("cache:warmup", "cache_warm", None),
}


def available(cfg: Any) -> bool:
    return normalized_state_backend(cfg) == "sqlite"


def request_key(receipt: Mapping[str, Any]) -> str:
    return f"mcd-api:{receipt['generation']}:{receipt['operation_id']}"


def enqueue(cfg: Any, instance_uid: str, payload: Mapping[str, Any], key: str) -> None:
    from mcd_agent.daemon import TaskStore, _CMD_SEP

    if not available(cfg):
        raise ValueError("mautic_task_backend_unsupported")
    task = payload.get("task")
    if not isinstance(task, str) or task not in _TASKS:
        raise ValueError("mcd_task_not_supported")
    command, task_type, argument = _TASKS[task]
    arguments = payload.get("arguments", {})
    if not isinstance(arguments, dict) or set(arguments) != ({argument} if argument else set()):
        raise ValueError("mcd_task_arguments_invalid")
    entity_id = arguments[argument] if argument else None
    if argument and (type(entity_id) is not int or not 1 <= entity_id <= 2**63 - 1):
        raise ValueError("mcd_task_arguments_invalid")
    try:
        install = load_cached_install(cfg, instance_uid=instance_uid)
    except (OSError, sqlite3.Error, ValueError):
        raise ValueError("mautic_task_instance_unavailable") from None
    root = Path(install.root)
    if str(install.runtime or "host") != "host" or not root.is_absolute() or str(root.resolve()) != str(root):
        raise ValueError("mautic_task_runtime_unavailable")
    if instance_maintenance_paused(cfg, str(root)):
        raise ValueError("instance_maintenance_admission_blocked")
    if str(getattr(cfg, "profile_name", "") or "").strip().lower() == "passive":
        raise ValueError("passive_profile_user_dispatch_disabled")
    php = install.runtime_php_bin or getattr(cfg, "php_bin", "")
    user = install.runtime_user or getattr(cfg, "mautic_run_as_user", "")
    console = Path(install.console_path)
    if not Path(php).is_absolute() or not user or not console.is_absolute():
        raise ValueError("mautic_task_runtime_unavailable")
    argv = build_mautic_exec_args(
        php_bin=php, root=str(root), command=command, instance_id=entity_id,
        run_as_user=user, console_path=str(console),
    )
    if any(_CMD_SEP in arg or "\x00" in arg for arg in argv):
        raise ValueError("mautic_task_runtime_unavailable")
    with closing(TaskStore(cfg.state_db_path, cfg)) as store:
        store.enqueue_manual_request(
            root=str(root), task_type=task_type, entity_id=entity_id,
            command_str=_CMD_SEP.join(argv), timeout_sec=cfg.command_timeout_sec,
            request_key=key, request_instance_uid=install.instance_uid,
        )


def read_queue_row(state_db_path: Path, key: str) -> dict[str, Any] | None:
    if not state_db_path.is_file():
        return None
    with closing(sqlite3.connect(state_db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(manual_requests)")}
        if "request_key" not in columns:
            return None
        row = conn.execute(
            "SELECT status,launched_at,finished_at FROM manual_requests WHERE request_key=?", (key,)
        ).fetchone()
        return dict(row) if row else None
