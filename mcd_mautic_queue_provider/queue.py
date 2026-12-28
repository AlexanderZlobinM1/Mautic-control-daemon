"""Compatibility adapter from the MCD ingress to the existing manual queue."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from typing import Any, Mapping

from mcd_scheduler_core import sqlite_lifecycle
from mcd_scheduler_core.model import COMMAND_SEPARATOR
from mcd_scheduler_core.store import SQLiteTaskStore

from mcd_agent.executor import build_mautic_exec_args
from mcd_agent.maintenance_mode import instance_maintenance_paused
from mcd_agent.mautic_local_context import load_cached_install
from mcd_agent.state_backend import normalized_state_backend
from mcd_mautic_queue_provider.twig_cache import TASK as TWIG_CACHE_TASK, cache_directory


_TASKS = {
    "segments-update": ("segments:update", "segment", "segment_id"),
    "campaigns-update": ("campaigns:update", "campaign_rebuild", "campaign_id"),
    "campaigns-rebuild": ("campaigns:rebuild", "campaign_rebuild", "campaign_id"),
    "campaign-trigger": ("campaign:trigger", "campaign_trigger", "campaign_id"),
    "import": ("import", "import", "import_id"),
    "cache-clear": ("cache:clear", "cache_clear", None),
    "cache-warm": ("cache:warmup", "cache_warm", None),
}
_FILESYSTEM_TASKS = {"cache-hard": "cache_hard", "permissions-repair": "permissions_fix", TWIG_CACHE_TASK: "cache_twig"}


def available(cfg: Any) -> bool:
    return normalized_state_backend(cfg) == "sqlite"


def _passive(cfg: Any) -> bool:
    return str(getattr(cfg, "profile_name", "") or "").strip().lower() == "passive"


def capability(cfg: Any) -> dict[str, Any]:
    eligible = available(cfg) and not _passive(cfg)
    return {
        "schema": "mcd-agent-operation-capabilities-v1",
        "mautic_tasks": sorted(_TASKS.keys() | _FILESYSTEM_TASKS.keys()) if eligible else [],
        "run_all_tasks": sorted(task for task, (_, _, argument) in _TASKS.items() if argument) if eligible else [],
    }


def request_key(receipt: Mapping[str, Any]) -> str:
    return f"mcd-api:{receipt['generation']}:{receipt['operation_id']}"


def enqueue(cfg: Any, instance_uid: str, payload: Mapping[str, Any], key: str) -> None:
    if not available(cfg):
        raise ValueError("mautic_task_backend_unsupported")
    task = payload.get("task")
    if not isinstance(task, str) or (task not in _TASKS and task not in _FILESYSTEM_TASKS):
        raise ValueError("mcd_task_not_supported")
    filesystem = task in _FILESYSTEM_TASKS
    command, task_type, argument = (None, _FILESYSTEM_TASKS[task], None) if filesystem else _TASKS[task]
    arguments = payload.get("arguments", {})
    if not isinstance(arguments, dict) or set(arguments) - ({argument} if argument else set()):
        raise ValueError("mcd_task_arguments_invalid")
    entity_id = arguments.get(argument) if argument else None
    if arguments and (type(entity_id) is not int or not 1 <= entity_id <= 2**63 - 1):
        raise ValueError("mcd_task_arguments_invalid")
    try:
        install = load_cached_install(cfg, instance_uid=instance_uid)
    except (OSError, sqlite3.Error, ValueError):
        raise ValueError("mautic_task_instance_unavailable") from None
    root = Path(install.root)
    if (
        str(install.runtime or "host") != "host"
        or not root.is_absolute()
        or root == Path("/")
        or root.resolve() != root
    ):
        raise ValueError("mautic_task_runtime_unavailable")
    if instance_maintenance_paused(cfg, str(root)):
        raise ValueError("instance_maintenance_admission_blocked")
    if _passive(cfg):
        raise ValueError("passive_profile_user_dispatch_disabled")
    if task == TWIG_CACHE_TASK:
        cache_directory(install.root, str(install.runtime or "host"))
    if filesystem:
        cfg_path = Path(str(cfg.config_file_path or ""))
        if not cfg_path.is_file():
            raise ValueError("mautic_task_runtime_unavailable")
        argv = [
            sys.executable, "-I", "-m", "mcd_mautic_queue_provider.filesystem",
            task, str(cfg_path.resolve()), str(root), install.instance_uid,
        ]
    else:
        php = install.runtime_php_bin or getattr(cfg, "php_bin", "")
        user = install.runtime_user or getattr(cfg, "mautic_run_as_user", "")
        console = Path(install.console_path)
        if not Path(php).is_absolute() or not user or not console.is_absolute():
            raise ValueError("mautic_task_runtime_unavailable")
        argv = build_mautic_exec_args(
            php_bin=php, root=str(root), command=command, instance_id=entity_id,
            run_as_user=user, console_path=str(console),
        )
    if any(COMMAND_SEPARATOR in arg or "\x00" in arg for arg in argv):
        raise ValueError("mautic_task_runtime_unavailable")
    with closing(SQLiteTaskStore(cfg.state_db_path)) as store:
        store.enqueue_bound_request(
            root=str(root), task_type=task_type, entity_id=entity_id,
            command_str=COMMAND_SEPARATOR.join(argv), timeout_sec=cfg.command_timeout_sec,
            request_key=key, subject_id=install.instance_uid,
        )


def read_queue_row(state_db_path: Path, key: str) -> dict[str, Any] | None:
    if not state_db_path.is_file():
        return None
    with closing(sqlite3.connect(state_db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        return sqlite_lifecycle.read_bound(conn, key)
