"""Generic Linux process probes used before scheduler re-adoption."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
import os
from pathlib import Path
import signal
import subprocess
import time

from mcd_scheduler_core.model import RunningTask


def spawn_if_admitted(
    admission_lock: AbstractContextManager[None],
    is_paused: Callable[[], bool],
    spawn: Callable[[], subprocess.Popen[bytes]],
) -> subprocess.Popen[bytes] | None:
    """Keep the persisted pause check and the process launch in one lease."""
    with admission_lock:
        if is_paused():
            return None
        return spawn()


def task_ownership_env(
    *, root: str, task_key: str, task_type: str, entity_id: int | None, timeout_sec: int,
) -> dict[str, object]:
    return {
        "key": task_key,
        "root": root,
        "type": task_type,
        "entity_id": "" if entity_id is None else int(entity_id),
        "timeout_sec": max(0, int(timeout_sec or 0)),
    }


def spawn_command(
    *,
    root: str,
    args: list[str],
    stdout_path: str = "",
    stderr_path: str = "",
    ownership: Mapping[str, object] | None = None,
) -> subprocess.Popen[bytes]:
    child_env = os.environ.copy()
    if ownership:
        child_env["MCD_TASK_OWNER"] = "mcd"
        for key, value in ownership.items():
            child_env[f"MCD_TASK_{str(key).upper()}"] = str(value)
    with ExitStack() as redirects:
        stdout = redirects.enter_context(open(stdout_path, "wb")) if stdout_path else subprocess.DEVNULL
        stderr = redirects.enter_context(open(stderr_path, "wb")) if stderr_path else subprocess.DEVNULL
        return subprocess.Popen(
            args, cwd=root, env=child_env, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
            start_new_session=True,
        )


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def pid_cmdline_args(pid: int) -> list[str]:
    if pid <= 0:
        return []
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except Exception:
        return []
    if not raw:
        return []
    args: list[str] = []
    for chunk in raw.split(b"\x00"):
        if not chunk:
            continue
        try:
            args.append(chunk.decode("utf-8", errors="replace"))
        except Exception:
            continue
    return args


def process_identity(pid: int, *, alive: Callable[[int], bool] = is_pid_alive) -> dict[str, object]:
    """Read the PID identity and kernel state used by external-task fencing.

    ``os.kill(pid, 0)`` is only an existence check.  A PID can be recycled,
    and a process can remain alive in uninterruptible sleep (``D``) while it
    makes no scheduler progress.  Keep this probe small and read-only so the
    watchdog can prove that a later signal still targets the process that was
    observed originally.
    """

    value: dict[str, object] = {"pid": int(pid or 0)}
    if int(pid or 0) <= 0:
        return value
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        stat_tail = raw.rsplit(")", 1)[-1].split()
        # The tail starts at field 3 (state); field 22 (starttime) is index 19.
        if len(stat_tail) > 19:
            value["process_state"] = str(stat_tail[0] or "")
            value["parent_process_id"] = int(stat_tail[1])
            value["process_group_id"] = int(stat_tail[2])
            value["session_id"] = int(stat_tail[3])
            value["pid_start_time"] = int(stat_tail[19])
    except (OSError, TypeError, ValueError, IndexError):
        pass
    try:
        wchan = Path(f"/proc/{int(pid)}/wchan").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        wchan = ""
    if wchan:
        value["process_wchan"] = wchan[:200]
    value["pid_alive"] = alive(int(pid))
    pgid = int(value.get("process_group_id") or 0)
    if pgid <= 0:
        try:
            pgid = int(os.getpgid(int(pid)))
        except (OSError, TypeError, ValueError):
            pgid = 0
        if pgid > 0:
            value["process_group_id"] = pgid
    if pgid > 1:
        try:
            os.killpg(pgid, 0)
            value["process_group_alive"] = True
        except (OSError, ProcessLookupError, PermissionError):
            value["process_group_alive"] = False
    else:
        value["process_group_alive"] = bool(value.get("pid_alive"))
    return value


def process_progress(pid: int) -> dict[str, object]:
    """Read independent CPU/IO counters for a live process.

    A PID and the scheduler's own runtime marker are ownership evidence, not
    progress evidence.  These kernel counters are independent of MCD state
    and therefore may extend a task lease when they advance.
    """

    if int(pid or 0) <= 0:
        return {}
    signal: dict[str, object] = {}
    try:
        stat_raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
        stat_tail = stat_raw.rsplit(")", 1)[-1].split()
        if len(stat_tail) > 12:
            signal["cpu_progress"] = (int(stat_tail[11]), int(stat_tail[12]))
    except (OSError, TypeError, ValueError, IndexError):
        pass
    try:
        io_values: dict[str, int] = {}
        for line in Path(f"/proc/{int(pid)}/io").read_text(encoding="utf-8", errors="replace").splitlines():
            name, sep, raw_value = line.partition(":")
            if not sep or name.strip() not in {"read_bytes", "write_bytes", "rchar", "wchar"}:
                continue
            try:
                io_values[name.strip()] = int(raw_value.strip())
            except ValueError:
                continue
        if io_values:
            signal["io_progress"] = tuple(sorted(io_values.items()))
    except OSError:
        pass
    return signal


def task_identity_evidence(task: RunningTask, observe: Callable[[int], dict[str, object]]) -> dict[str, object]:
    """Verify that an observed task still owns the same PID/process group."""

    current = observe(task.pid)
    expected_start = int(task.pid_start_time or 0)
    expected_pgid = int(task.process_group_id or 0)
    expected_sid = int(task.session_id or 0)
    current_start = int(current.get("pid_start_time") or 0)
    current_pgid = int(current.get("process_group_id") or 0)
    current_sid = int(current.get("session_id") or 0)
    if expected_start <= 0 and current_start > 0:
        task.pid_start_time = current_start
        expected_start = current_start
    if expected_pgid <= 0 and current_pgid > 0:
        task.process_group_id = current_pgid
        expected_pgid = current_pgid
    if expected_sid <= 0 and current_sid > 0:
        task.session_id = current_sid
        expected_sid = current_sid
    current["pid_start_identity_match"] = bool(
        expected_start > 0 and current_start > 0 and expected_start == current_start
    )
    current["process_group_identity_match"] = bool(
        expected_pgid > 0 and current_pgid > 0 and expected_pgid == current_pgid
    )
    current["session_identity_match"] = bool(
        expected_sid > 0 and current_sid > 0 and expected_sid == current_sid
    )
    current["task_identity_match"] = bool(
        current.get("pid_alive")
        and current["pid_start_identity_match"]
        and current["process_group_identity_match"]
        and current["session_identity_match"]
    )
    current["expected_pid_start_time"] = expected_start
    current["expected_process_group_id"] = expected_pgid
    current["expected_session_id"] = expected_sid
    return current


def terminate_observed_task(
    task: RunningTask,
    *,
    grace_sec: int,
    whole_group: bool = True,
    observe: Callable[[RunningTask], dict[str, object]],
    pid_alive: Callable[[int], bool],
    pid_start_time: Callable[[int], int | None],
) -> dict[str, object]:
    """Signal only the observed task identity.

    The result distinguishes a successful group disappearance from a signal
    request that is still pending in kernel ``D`` state.  Callers must not
    claim a terminal process result when the target remains present.  A child
    inside a sequential batch is signalled as a PID only: its process group
    also contains the live batch owner.
    """

    evidence = observe(task)
    expected_pgid = int(evidence.get("expected_process_group_id") or 0)
    safe_target = bool(
        evidence.get("task_identity_match")
        and (
            not whole_group
            or (expected_pgid > 1 and expected_pgid != os.getpgrp())
        )
    )
    if not safe_target:
        evidence["termination"] = "identity_unproven"
        return evidence

    def target_alive() -> bool:
        if not whole_group:
            return pid_alive(int(task.pid))
        if expected_pgid == task.pid:
            current_start = pid_start_time(expected_pgid)
            if current_start is not None and current_start != evidence["expected_pid_start_time"]:
                return False
        try:
            os.killpg(expected_pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except (OSError, PermissionError):
            return True

    def signal_target(sig: int) -> None:
        if whole_group:
            os.killpg(expected_pgid, sig)
        else:
            os.kill(int(task.pid), sig)

    try:
        signal_target(signal.SIGTERM)
        evidence["signals_sent"] = ["SIGTERM"]
    except ProcessLookupError:
        evidence["termination"] = "already_exited"
        evidence["process_group_alive_after"] = False
        evidence["termination_scope"] = "process_group" if whole_group else "process"
        return evidence
    except OSError as exc:
        evidence["termination"] = "signal_failed"
        evidence["termination_error"] = str(exc)
        evidence["process_group_alive_after"] = target_alive()
        evidence["termination_scope"] = "process_group" if whole_group else "process"
        return evidence

    deadline = time.time() + max(0, int(grace_sec))
    while time.time() < deadline and target_alive():
        time.sleep(0.2)
    if target_alive():
        try:
            signal_target(signal.SIGKILL)
            evidence["signals_sent"].append("SIGKILL")
        except ProcessLookupError:
            pass
        except OSError as exc:
            evidence["termination_error"] = str(exc)
    evidence["process_group_alive_after"] = target_alive()
    evidence["termination_scope"] = "process_group" if whole_group else "process"
    evidence["termination"] = (
        "terminated" if not evidence["process_group_alive_after"] else "termination_pending"
    )
    return evidence
