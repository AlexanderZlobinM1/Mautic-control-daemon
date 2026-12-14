from __future__ import annotations

from datetime import datetime, timezone
from contextlib import contextmanager
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import time
from typing import Any
from uuid import uuid4

from mcd_agent.upgrade_os_external import UpgradeOSExternalError, run_upgrade_os_operation

try:
    import fcntl
except Exception:  # pragma: no cover - non-POSIX development environments
    fcntl = None  # type: ignore[assignment]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scheduler_pause_flag(cfg: Any) -> Path:
    raw = str(getattr(cfg, "scheduler_pause_flag_path", "/opt/mcd/var/scheduler.pause") or "").strip()
    p = Path(raw or "/opt/mcd/var/scheduler.pause")
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def scheduler_dispatch_fence_path(cfg: Any) -> Path:
    """Return the cross-process admission fence used by MCD scheduling.

    The fence is deliberately next to the existing pause flag so an upgrade
    process and a restarted daemon share the same coordination namespace.
    """
    raw = str(getattr(cfg, "scheduler_pause_flag_path", "/opt/mcd/var/scheduler.pause") or "").strip()
    return Path(raw or "/opt/mcd/var/scheduler.pause").parent / "maintenance.dispatch.fence.lock"


@contextmanager
def scheduler_dispatch_fence(
    cfg: Any,
    *,
    exclusive: bool = False,
    blocking: bool = True,
):
    """Coordinate scheduler admission with an upgrade maintenance window.

    Upgrade owns an exclusive lock for the complete drain/upgrade window.
    Scheduler admission and external-task adoption take a non-blocking shared
    lock; when an upgrade owns the fence they skip the operation instead of
    dispatching work after the pause flag was observed.
    """
    if not str(getattr(cfg, "scheduler_pause_flag_path", "") or "").strip():
        # Lightweight unit fixtures may not model an AgentConfig. Preserve
        # their standalone admission semantics without creating production
        # paths such as /opt/mcd during a test.
        yield True
        return
    if fcntl is None:
        # The pause flag remains the best available fallback on non-POSIX
        # development environments. Production MCD hosts use POSIX flock.
        yield True
        return
    path = scheduler_dispatch_fence_path(cfg)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        # A lightweight read-only/test config may retain the production
        # default path without owning /opt/mcd. The existing pause flag check
        # remains authoritative there; do not make admission fail merely
        # because the optional lock directory cannot be created.
        yield True
        return
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    flags = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
    if not blocking:
        flags |= fcntl.LOCK_NB
    acquired = False
    try:
        try:
            fcntl.flock(fd, flags)
            acquired = True
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        if acquired:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def cron_marker_path(cfg: Any) -> Path:
    return _scheduler_pause_flag(cfg).parent / "maintenance.cron.stopped.json"


def _read_cron_marker(cfg: Any) -> dict[str, Any]:
    p = cron_marker_path(cfg)
    if not p.exists():
        return {}
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return raw if isinstance(raw, dict) else {}


def _write_cron_marker(cfg: Any, payload: dict[str, Any]) -> None:
    p = cron_marker_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(payload, ensure_ascii=True, separators=(",", ":")), encoding="utf-8")


def _clear_cron_marker(cfg: Any) -> None:
    p = cron_marker_path(cfg)
    if p.exists():
        p.unlink()


def stop_cron_service(
    cfg: Any,
    *,
    operation_id: str | None = None,
    target_php_version: str = "",
) -> dict[str, Any]:
    marker = _read_cron_marker(cfg)
    if marker:
        return {
            "ok": True,
            "requested": False,
            "unit": str(marker.get("unit", "") or ""),
            "was_active": bool(marker.get("was_active", False)),
            "cron_stopped": bool(marker.get("owned_stop", False)),
            "operation_id": str(marker.get("operation_id", "") or ""),
            "message": "cron ownership marker already present",
        }
    opid = str(operation_id or f"maintenance-{uuid4().hex}")
    receipt = run_upgrade_os_operation(
        cfg,
        component="service",
        operation="upgrade_service_transition",
        operation_input={
            "operation_id": opid,
            "target_php_version": str(target_php_version or ""),
            "action": "quiesce",
            "owned_stop": "false",
            "dry_run": "false",
        },
    )
    unit = str(receipt.get("cron_service") or "")
    was_active = bool(receipt.get("was_active", False))
    owned_stop = bool(receipt.get("owned_stop", False))
    if owned_stop:
        _write_cron_marker(
            cfg,
            {
                "operation_id": opid,
                "unit": unit,
                "was_active": was_active,
                "owned_stop": True,
                "stopped_at_utc": _utc_now_iso(),
            },
        )
    return {
        "ok": True,
        "requested": True,
        "unit": unit,
        "was_active": was_active,
        "cron_stopped": owned_stop,
        "operation_id": opid,
        "message": "",
    }


def restore_cron_service_if_needed(cfg: Any) -> dict[str, Any]:
    marker = _read_cron_marker(cfg)
    if not marker:
        return {
            "ok": True,
            "requested": False,
            "unit": "",
            "started": False,
            "message": "cron marker not set",
        }
    unit = str(marker.get("unit", "") or "").strip()
    was_active = bool(marker.get("was_active", False))
    opid = str(marker.get("operation_id", "") or "")
    if not opid or marker.get("owned_stop") is not True:
        return {
            "ok": False,
            "requested": True,
            "unit": unit,
            "started": False,
            "message": "cron ownership marker is incomplete",
        }
    receipt = run_upgrade_os_operation(
        cfg,
        component="service",
        operation="upgrade_service_transition",
        operation_input={
            "operation_id": opid,
            "target_php_version": "",
            "action": "recover",
            "owned_stop": "true",
            "dry_run": "false",
        },
    )
    started = bool(receipt.get("recovered", False))
    ok = bool(started or not was_active)
    if ok:
        _clear_cron_marker(cfg)
    return {
        "ok": bool(ok),
        "requested": bool(was_active),
        "unit": unit,
        "started": bool(started),
        "operation_id": opid,
        "message": "" if ok else "external cron recovery did not confirm active state",
    }


def collect_maintenance_state(cfg: Any) -> dict[str, Any]:
    pause_flag = _scheduler_pause_flag(cfg)
    paused = pause_flag.exists()
    marker = _read_cron_marker(cfg)
    try:
        receipt = run_upgrade_os_operation(
            cfg,
            component="service",
            operation="upgrade_service_transition",
            operation_input={
                "operation_id": "",
                "target_php_version": "",
                "action": "status",
                "owned_stop": "false",
                "dry_run": "false",
            },
        )
    except UpgradeOSExternalError as exc:
        # Maintenance status is part of every daemon state push, including
        # standalone hosts where the optional Upgrade OS binding is absent.
        # Preserve the authoritative local pause/marker state and expose the
        # external observation as unavailable instead of terminating MCD.
        receipt = {
            "component": "service",
            "status": "unavailable",
            "reason": str(exc) or "upgrade_os_external_observation_failed",
            "operation_id": "",
            "action": "status",
            "mutation_started": False,
            "active": {},
            "command_attempts": [],
        }
    unit = str(receipt.get("cron_service") or marker.get("unit") or "")
    active = receipt.get("active")
    cron_active = active.get(unit) if isinstance(active, dict) and unit else None
    return {
        "mode": "on" if paused else "off",
        "paused": bool(paused),
        "active": bool(paused),
        "cron_stopped": bool(marker),
        "cron_service_name": unit,
        "cron_service_active": cron_active,
        "cron_marker_present": bool(marker),
        "checked_at_utc": _utc_now_iso(),
        # Preserve the typed external observation for callers that must prove
        # the configured Debian binding was actually dispatched.  The CLI
        # keeps its established summary, while the Portal generic primitive
        # can carry this bounded, secret-free receipt in its normal terminal.
        "external_receipt": receipt,
    }


def _is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _kill_pid(pid: int, grace_sec: int) -> str:
    if not _is_pid_alive(pid):
        return "already-exited"
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return "already-exited"
    deadline = time.time() + max(0, int(grace_sec))
    while time.time() < deadline:
        if not _is_pid_alive(pid):
            return "terminated"
        time.sleep(0.2)
    if _is_pid_alive(pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            return "terminated"
    return "killed" if not _is_pid_alive(pid) else "failed"


def _tracked_running_tasks(cfg: Any, *, strict: bool = False) -> list[dict[str, object]]:
    try:
        from mcd_agent.daemon import TaskStore

        store = TaskStore(cfg.state_db_path, cfg)
        return [
            {
                "id": int(r.get("id") or 0),
                "root": str(r.get("root") or ""),
                "task_type": str(r.get("task_type") or ""),
                "entity_id": r.get("entity_id"),
                "pid": int(r.get("pid") or 0),
                "command_str": str(r.get("command_str") or ""),
            }
            for r in store.running_task_summaries()
        ]
    except Exception:
        if strict:
            raise
        return []


def _managed_instance_roots(cfg: Any, *, strict: bool = False) -> list[str]:
    try:
        from mcd_agent.inventory import InstanceInventory, ensure_seeded

        inventory = InstanceInventory(cfg.state_db_path)
        ensure_seeded(inventory, cfg)
        return [
            str(getattr(inst, "root", "") or "").strip()
            for inst in inventory.list_instances()
            if str(getattr(inst, "root", "") or "").strip()
        ]
    except Exception:
        if strict:
            raise
        return []


def _external_running_tasks(cfg: Any, tracked: list[dict[str, object]] | None = None, *, strict: bool = False) -> list[dict[str, object]]:
    tracked_rows = tracked if tracked is not None else _tracked_running_tasks(cfg)
    tracked_pids = {int(row.get("pid") or 0) for row in tracked_rows if int(row.get("pid") or 0) > 0}
    roots = _managed_instance_roots(cfg, strict=True) if strict else _managed_instance_roots(cfg)
    if not roots:
        return []
    try:
        from mcd_agent.daemon import list_external_runtime_task_summaries

        return list_external_runtime_task_summaries(roots, tracked_tasks=tracked_rows, tracked_pids=tracked_pids)
    except Exception:
        if strict:
            raise
        return []


def observed_running_tasks(cfg: Any, *, strict: bool = False) -> tuple[list[dict[str, object]], list[dict[str, object]]]:
    tracked = _tracked_running_tasks(cfg, strict=True) if strict else _tracked_running_tasks(cfg)
    external = _external_running_tasks(cfg, tracked, strict=True) if strict else _external_running_tasks(cfg, tracked)
    return tracked, external


def _reconcile_exited_tracked_tasks(cfg: Any) -> list[dict[str, object]]:
    """Release durable running rows whose process already exited.

    Upgrade maintenance cannot safely carry a dead lease into its quiescence
    decision.  The normal daemon reconciler will also emit its richer receipt;
    this bounded pass exists for the CLI/daemon race where the upgrade guard
    owns the exclusive fence and the daemon cannot run another cycle.
    """
    try:
        from mcd_agent.daemon import TaskStore

        store = TaskStore(cfg.state_db_path, cfg)
    except Exception:
        return []
    released: list[dict[str, object]] = []
    try:
        for row in store.running_task_summaries():
            pid = int(row.get("pid") or 0)
            if pid > 0 and _is_pid_alive(pid):
                continue
            row_id = int(row.get("id") or 0)
            if row_id <= 0:
                continue
            store.finish(row_id, state="lost", rc=None, note="maintenance_stale:pid_not_alive")
            released.append(
                {
                    "root": str(row.get("root") or ""),
                    "task_type": str(row.get("task_type") or ""),
                    "entity_id": row.get("entity_id"),
                    "pid": pid,
                    "reason": "pid_not_alive",
                }
            )
    except Exception:
        return released
    finally:
        try:
            store.close()
        except Exception:
            pass
    return released


def list_mautic_console_processes() -> list[tuple[int, str]]:
    proc = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        return []
    out: list[tuple[int, str]] = []
    for raw in proc.stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        args = parts[1]
        if "bin/console" in args and "mautic:" in args:
            out.append((pid, args))
    return out


def stop_running_tasks_for_maintenance(
    cfg: Any,
    *,
    grace_sec: int = 30,
    kill_orphans: bool = True,
    stable_snapshots: int = 3,
    stable_interval_sec: float = 0.2,
    drain_timeout_sec: int = 30,
) -> dict[str, Any]:
    stable_required = max(2, int(stable_snapshots))
    deadline = time.monotonic() + max(1.0, float(drain_timeout_sec))
    stopped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    released_stale: list[dict[str, object]] = []
    attempts = 0
    stable_count = 0
    tracked: list[dict[str, object]] = []
    external: list[dict[str, object]] = []
    consoles: list[tuple[int, str]] = []

    while True:
        attempts += 1
        tracked, external = observed_running_tasks(cfg)
        released_stale.extend(_reconcile_exited_tracked_tasks(cfg))
        if released_stale:
            tracked, external = observed_running_tasks(cfg)
        managed = tracked + external
        seen_pids: set[int] = set()

        for task in managed:
            pid = int(task.get("pid") or 0)
            if pid <= 0 or pid in seen_pids:
                continue
            seen_pids.add(pid)
            res = _kill_pid(pid, int(grace_sec))
            row = {
                "pid": pid,
                "task_type": str(task.get("task_type") or ""),
                "entity_id": task.get("entity_id"),
                "result": res,
            }
            if res in {"terminated", "killed", "already-exited"}:
                stopped.append(row)
            else:
                failed.append(row)

        if kill_orphans:
            tracked_pids = {
                int(x.get("pid") or 0)
                for x in managed
                if int(x.get("pid") or 0) > 0
            }
            for pid, cmd in list_mautic_console_processes():
                if pid in tracked_pids or pid == os.getpid():
                    continue
                res = _kill_pid(pid, int(grace_sec))
                row = {"pid": pid, "task_type": "orphan_console", "command": cmd, "result": res}
                if res in {"terminated", "killed", "already-exited"}:
                    stopped.append(row)
                else:
                    failed.append(row)

        tracked_after, external_after = observed_running_tasks(cfg)
        consoles = list_mautic_console_processes()
        remaining = tracked_after + external_after
        if not remaining and not consoles:
            stable_count += 1
        else:
            stable_count = 0
        if stable_count >= stable_required:
            tracked, external = tracked_after, external_after
            break
        if time.monotonic() >= deadline:
            tracked, external = tracked_after, external_after
            break
        time.sleep(max(0.01, float(stable_interval_sec)))
    return {
        "ok": not failed and not (tracked or external or consoles),
        "stopped": len(stopped),
        "stop_failed": len(failed),
        "stopped_tasks": stopped,
        "failed_tasks": failed,
        "tracked_running": len(tracked),
        "external_running": len(external),
        "managed_running": len(tracked) + len(external),
        "mautic_console_total": len(consoles),
        "tracked_tasks": [
            {
                "root": str(row.get("root") or ""),
                "task_type": str(row.get("task_type") or ""),
                "entity_id": row.get("entity_id"),
                "pid": int(row.get("pid") or 0),
            }
            for row in tracked[:100]
        ],
        "external_tasks": [
            {
                "root": str(row.get("root") or ""),
                "task_type": str(row.get("task_type") or ""),
                "entity_id": row.get("entity_id"),
                "pid": int(row.get("pid") or 0),
            }
            for row in external[:100]
        ],
        "stable_snapshots": stable_count,
        "stable_snapshots_required": stable_required,
        "drain_attempts": attempts,
        "drain_timed_out": bool(time.monotonic() >= deadline and (tracked or external or consoles)),
        "released_stale_tasks": released_stale[:100],
    }


# Instance scope extends the same maintenance/admission boundary. It never
# changes the host pause flag or cron and never resets task/queue state.
INSTANCE_MAINTENANCE_SCHEMA = "mcd-instance-maintenance-v1"
INSTANCE_MAINTENANCE_TASK_CLASSES = (
    "segment", "campaign_update", "campaign_rebuild", "campaign_trigger",
    "import", "plugin_operation", "ordinary", "service_cleanup",
)


class InstanceMaintenanceError(RuntimeError):
    pass


def _instance_maintenance_paths(cfg: Any, root: str) -> tuple[Path, Path]:
    import hashlib
    base = scheduler_dispatch_fence_path(cfg).parent / "maintenance.instances"
    identity = hashlib.sha256(os.fsencode(str(Path(root).resolve()))).hexdigest()
    return base / (identity + ".json"), base / (identity + ".lock")


def _read_instance_maintenance(cfg: Any, root: str) -> dict[str, Any]:
    path, _ = _instance_maintenance_paths(cfg, root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise InstanceMaintenanceError("instance_maintenance_state_unavailable") from exc
    try:
        import stat
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 16384:
            raise InstanceMaintenanceError("instance_maintenance_state_invalid")
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            fd = -1
            value = json.load(stream)
        if (not isinstance(value, dict) or value.get("schema") != INSTANCE_MAINTENANCE_SCHEMA
                or value.get("root") != str(Path(root).resolve())
                or type(value.get("active")) is not bool
                or not isinstance(value.get("instance_uid"), str) or not value["instance_uid"]
                or not isinstance(value.get("domain"), str) or not value["domain"]):
            raise InstanceMaintenanceError("instance_maintenance_state_invalid")
        return value
    except (ValueError, UnicodeError, OSError) as exc:
        raise InstanceMaintenanceError("instance_maintenance_state_invalid") from exc
    finally:
        if fd != -1:
            os.close(fd)


@contextmanager
def instance_dispatch_fence(cfg: Any, root: str, *, exclusive: bool = False, exclusive_wait_sec: float = 0):
    """Serialize one root's admission against its maintenance transition.

    Shared locks cover only admission, never a running process lifetime.
    Adoption/monitoring of an already running process remains permitted.
    """
    if not str(getattr(cfg, "scheduler_pause_flag_path", "") or "").strip():
        yield not exclusive
        return
    if fcntl is None:
        if exclusive:
            raise InstanceMaintenanceError("instance_maintenance_lock_unavailable")
        yield False
        return
    _, path = _instance_maintenance_paths(cfg, root)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    locked = False
    try:
        # Only an explicitly waiting maintenance transition retries. Scheduler
        # shared admission remains non-blocking, and the same descriptor/inode
        # is retained throughout; no lock-file removal or ownership takeover.
        import math
        if not math.isfinite(exclusive_wait_sec) or not 0 <= exclusive_wait_sec <= 5:
            raise InstanceMaintenanceError("instance_maintenance_wait_invalid")
        deadline = time.monotonic() + (exclusive_wait_sec if exclusive else 0)
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                locked = True
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if exclusive and remaining > 0:
                    time.sleep(min(0.05, remaining))
                    continue
                if exclusive:
                    raise InstanceMaintenanceError("instance_maintenance_admission_busy")
                yield False
                return
        if exclusive:
            yield True
        else:
            try:
                state = _read_instance_maintenance(cfg, root)
                admitted = not state.get("active", False)
            except InstanceMaintenanceError:
                admitted = False
            yield admitted
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def instance_maintenance_paused(cfg: Any, root: str) -> bool:
    try:
        return bool(_read_instance_maintenance(cfg, root).get("active", False))
    except InstanceMaintenanceError:
        return True


def instance_maintenance(
    cfg: Any, inst: Any, *, action: str = "status", expected_root: str = "", expected_domain: str = "",
    operation_id: str | None = None, expected_operation_id: str | None = None,
    exclusive_wait_sec: float = 0,
) -> dict[str, Any]:
    """One focused handler shared by interactive/API and migration callers."""
    uid = str(getattr(inst, "instance_uid", "") or "").strip()
    root = str(getattr(inst, "root", "") or "").strip()
    domain = str(getattr(inst, "primary_domain", "") or "").strip().lower().rstrip(".")
    if not domain:
        domains = getattr(inst, "domains", None) or []
        domain = str(domains[0] if domains else "").strip().lower().rstrip(".")
    if not uid or not root or not Path(root).is_absolute() or not domain:
        raise InstanceMaintenanceError("instance_maintenance_binding_unavailable")
    canonical_root = str(Path(root).resolve(strict=True))
    if canonical_root != root or not Path(root).is_dir():
        raise InstanceMaintenanceError("instance_maintenance_root_mismatch")
    if (expected_root and expected_root != root) or (expected_domain and expected_domain.lower().rstrip(".") != domain):
        raise InstanceMaintenanceError("instance_maintenance_binding_mismatch")
    if action not in {"on", "off", "status"}:
        raise InstanceMaintenanceError("instance_maintenance_action_invalid")
    def observe() -> dict[str, Any]:
        state = _read_instance_maintenance(cfg, root)
        if state and (state["instance_uid"] != uid or state["domain"] != domain):
            raise InstanceMaintenanceError("instance_maintenance_identity_drift")
        return state
    changed = False
    if action == "status":
        state = observe()
    else:
        with instance_dispatch_fence(cfg, root, exclusive=True, exclusive_wait_sec=exclusive_wait_sec):
            state = observe()
            active = action == "on"
            if expected_operation_id is not None and state.get("operation_id") != expected_operation_id:
                raise InstanceMaintenanceError("instance_maintenance_owner_changed")
            if active and operation_id is not None and state.get("active") and state.get("operation_id") != operation_id:
                raise InstanceMaintenanceError("instance_maintenance_already_owned")
            changed = state.get("active", False) != active
            if changed:
                import tempfile
                path, _ = _instance_maintenance_paths(cfg, root)
                state = {"schema": INSTANCE_MAINTENANCE_SCHEMA, "instance_uid": uid,
                         "root": root, "domain": domain, "active": active, "changed_at": _utc_now_iso()}
                if operation_id is not None:
                    state["operation_id"] = operation_id
                fd, temporary = tempfile.mkstemp(prefix=".maintenance-", dir=path.parent)
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as stream:
                        json.dump(state, stream, sort_keys=True, separators=(",", ":"))
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, path)
                    directory = os.open(path.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                finally:
                    if os.path.exists(temporary):
                        os.unlink(temporary)
    active = bool(state.get("active", False))
    from mcd_agent import __version__
    return {"schema": INSTANCE_MAINTENANCE_SCHEMA, "agent_version": __version__, "status": "ok", "scope": "instance",
            "instance_uid": uid, "root": root, "domain": domain, "action": action,
            "active": active, "paused": active, "changed": changed,
            "admission": "blocked" if active else "open", "no_new_tasks": active,
            "affected_task_classes": list(INSTANCE_MAINTENANCE_TASK_CLASSES),
            "already_running_action": "preserve", "cron_stopped": False,
            "neighbors_affected": False, "durable_task_state": "preserved",
            "changed_at": state.get("changed_at"), "reason": "",
            "running_tasks": {"tracked": None, "external": None, "sql": None},
            "running_observation_complete": False, "drained": False, "observation_error": "not_requested"}


def instance_admission_gate(*, root_from: str = "root", config_from: str = "config", blocked=None, owner_admission=None):
    """Apply the same focused fence to an existing admission entry point."""
    from functools import wraps
    from inspect import signature
    def decorate(function):
        parameters = signature(function)
        @wraps(function)
        def guarded(*args, **kwargs):
            bound = parameters.bind(*args, **kwargs)
            bound.apply_defaults()
            config = bound.arguments[config_from]
            if config is None:
                return function(*args, **kwargs)
            selected = bound.arguments[root_from]
            root = selected if isinstance(selected, (str, Path)) else getattr(selected, "root", "")
            with instance_dispatch_fence(config, str(root)) as admitted:
                if not admitted and owner_admission is not None:
                    # The callback is a native handler, never a caller flag.
                    # It must bind the live operation to this exact root.
                    try:
                        admitted = bool(owner_admission(config, str(root), bound.arguments.get("operation_id")))
                    except (OSError, ValueError, RuntimeError, sqlite3.Error):
                        admitted = False
                if not admitted:
                    if blocked is not None:
                        return blocked()
                    raise InstanceMaintenanceError("instance_maintenance_admission_blocked")
                return function(*args, **kwargs)
        return guarded
    return decorate


def focused_running_observation(cfg: Any, root: str) -> dict[str, Any]:
    """Use existing task/process observations; never kill, adopt or reset."""
    try:
        tracked, external = observed_running_tasks(cfg, strict=True)
        from mcd_agent.daemon import TaskStore
        store = TaskStore(cfg.state_db_path, cfg)
        try:
            sql = sum(1 for _, row in store.list_runtime_sync("segment_sql_state:")
                      if row.get("root") == root and row.get("status") == "running")
        finally:
            store.close()
        counts = {"tracked": sum(row.get("root") == root for row in tracked),
                  "external": sum(row.get("root") == root for row in external), "sql": sql}
        return {"running_tasks": counts, "running_observation_complete": True,
                "drained": not any(counts.values()), "observation_error": ""}
    except Exception:
        return {"running_tasks": {"tracked": None, "external": None, "sql": None},
                "running_observation_complete": False, "drained": False,
                "observation_error": "instance_maintenance_running_observation_unavailable"}


def collect_instance_maintenance(cfg: Any, inst: Any) -> dict[str, Any]:
    """Publish the same focused state without another process or DB scan."""
    try:
        return instance_maintenance(cfg, inst, action="status")
    except (InstanceMaintenanceError, OSError):
        return {"schema": INSTANCE_MAINTENANCE_SCHEMA, "status": "error", "scope": "instance",
                "instance_uid": str(getattr(inst, "instance_uid", "") or ""),
                "root": str(getattr(inst, "root", "") or ""),
                "reason": "instance_maintenance_observation_unavailable"}
