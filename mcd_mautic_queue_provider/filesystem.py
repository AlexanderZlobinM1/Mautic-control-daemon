"""Rebind queued filesystem actions before calling the local Mautic handlers."""

import argparse
from pathlib import Path
import sqlite3
import sys

from mcd_agent.config import load_config
from mcd_agent.fs_permissions import normalize_guard_paths
from mcd_agent.maintenance_mode import instance_maintenance_paused
from mcd_agent.mautic_local_context import load_cached_install
from mcd_mautic_queue_provider.twig_cache import TASK as TWIG_CACHE_TASK, clear_twig_cache


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=("cache-hard", "permissions-repair", TWIG_CACHE_TASK))
    parser.add_argument("config")
    parser.add_argument("root")
    parser.add_argument("instance_uid")
    args = parser.parse_args(argv)
    try:
        cfg = load_config(args.config, allow_recover_from_mcc=False)
        install = load_cached_install(cfg, instance_uid=args.instance_uid, root=args.root)
        root = Path(install.root)
        if (install.root != args.root or str(install.runtime or "host") != "host"
                or not root.is_absolute() or root == Path("/") or not root.is_dir()
                or root.resolve() != root):
            raise ValueError("instance_binding_changed")
        if instance_maintenance_paused(cfg, str(root)):
            raise ValueError("instance_maintenance_admission_blocked")
        user = install.runtime_user or cfg.mautic_run_as_user
        if not user:
            raise ValueError("mautic_task_runtime_unavailable")

        if args.task == TWIG_CACHE_TASK:
            removed = clear_twig_cache(install.root, str(install.runtime or "host"))
            print(f"Twig cache entries removed: {removed}")
            return 0

        if args.task == "cache-hard":
            from mcd_agent.cli import _run_cache_hard_clear

            cache = root / "var/cache/prod"
            if cache.resolve() != cache:
                raise ValueError("instance_operation_cache_path_invalid")
            return _run_cache_hard_clear(cfg, str(root), run_as_user=user)[0]

        from mcd_agent.cli import _run_permissions_fix

        paths = normalize_guard_paths(cfg.fs_permissions_guard_paths)
        if cfg.fs_permissions_guard_fix_console_exec:
            paths.append(cfg.fs_permissions_guard_console_relpath or "bin/console")
        for path in paths:
            relative = Path(path)
            target = root / relative
            if relative.is_absolute() or ".." in relative.parts or not target.resolve().is_relative_to(root):
                raise ValueError("instance_operation_permissions_path_invalid")
        return _run_permissions_fix(cfg, str(root), run_as_user=user)[0]
    except (OSError, sqlite3.Error, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
