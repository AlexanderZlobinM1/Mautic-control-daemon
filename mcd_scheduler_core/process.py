"""Generic Linux process probes used before scheduler re-adoption."""

from collections.abc import Callable, Mapping
from contextlib import ExitStack
import os
from pathlib import Path
import subprocess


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
