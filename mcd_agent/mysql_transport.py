"""Fail-closed MySQL transport resolution shared by typed database observers."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import stat
from typing import Any, Iterable


_SYSTEM_SOCKET_PATHS = (
    "/run/mysqld/mysqld.sock",
    "/var/run/mysqld/mysqld.sock",
    "/tmp/mysql.sock",
    "/var/lib/mysql/mysql.sock",
)


class MySQLTransportError(RuntimeError):
    """A configured MySQL endpoint cannot be bound to one safe transport."""


@dataclass(frozen=True)
class ResolvedMySQLTransport:
    identity: dict[str, Any]
    connect: dict[str, Any]


def _system_socket_paths() -> list[str]:
    candidates = list(_SYSTEM_SOCKET_PATHS)
    for parent, pattern in (
        ("/run/mysqld", "*.sock"),
        ("/var/run/mysqld", "*.sock"),
        ("/tmp", "mysql*.sock"),
        ("/var/lib/mysql", "*.sock"),
    ):
        try:
            candidates.extend(str(path) for path in Path(parent).glob(pattern))
        except OSError:
            continue
    try:
        for line in Path("/proc/net/unix").read_text(encoding="utf-8", errors="ignore").splitlines()[1:]:
            fields = line.split()
            if len(fields) >= 8 and fields[-1].startswith("/") and Path(fields[-1]).name in {
                "mysql.sock",
                "mysqld.sock",
            }:
                candidates.append(fields[-1])
    except OSError:
        pass
    return candidates


def _verified_socket_identities(candidates: Iterable[str]) -> list[dict[str, Any]]:
    identities: dict[tuple[int, int], dict[str, Any]] = {}
    for raw in candidates:
        value = str(raw or "").strip()
        if not value or not Path(value).is_absolute():
            continue
        try:
            path = Path(value).resolve(strict=True)
            metadata = path.stat()
        except OSError:
            continue
        if not stat.S_ISSOCK(metadata.st_mode):
            continue
        key = (int(metadata.st_dev), int(metadata.st_ino))
        identities.setdefault(
            key,
            {
                "socket_path": str(path),
                "socket_device": key[0],
                "socket_inode": key[1],
            },
        )
    return sorted(identities.values(), key=lambda row: row["socket_path"])


def resolve_mysql_transport(
    host: str,
    port: int,
    *,
    explicit_socket: str | None = None,
    socket_candidates: Iterable[str] | None = None,
) -> ResolvedMySQLTransport:
    configured_host = str(host or "").strip()
    configured_port = int(port or 3306)
    if configured_host.lower() != "localhost":
        identity = {
            "transport": "tcp",
            "host": configured_host,
            "port": configured_port,
        }
        return ResolvedMySQLTransport(
            identity=identity,
            connect={"host": configured_host, "port": configured_port},
        )

    explicit = str(explicit_socket or "").strip()
    candidates = (
        [explicit]
        if explicit
        else list(_system_socket_paths() if socket_candidates is None else socket_candidates)
    )
    sockets = _verified_socket_identities(candidates)
    if not sockets:
        raise MySQLTransportError("mysql_localhost_socket_unavailable")
    if len(sockets) != 1:
        raise MySQLTransportError("mysql_localhost_socket_ambiguous")
    socket = sockets[0]
    identity = {
        "transport": "unix_socket",
        "configured_host": "localhost",
        **socket,
    }
    return ResolvedMySQLTransport(
        identity=identity,
        connect={"unix_socket": socket["socket_path"]},
    )
