from __future__ import annotations

import os
from pathlib import Path
import socket
import tempfile

import pytest

from mcd_agent.mysql_transport import MySQLTransportError, resolve_mysql_transport


def _unix_socket(directory: str, name: str = "mysqld.sock") -> tuple[socket.socket, Path]:
    path = Path(directory) / name
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    return listener, path


def test_localhost_resolves_symlink_equivalent_socket_to_canonical_identity():
    with tempfile.TemporaryDirectory(prefix="mcd-mysql-", dir="/tmp") as directory:
        listener, path = _unix_socket(directory)
        alias = Path(directory) / "mysql.sock"
        alias.symlink_to(path)
        try:
            result = resolve_mysql_transport(
                "localhost",
                3306,
                socket_candidates=[str(alias), str(path)],
            )
        finally:
            listener.close()
        assert result.connect == {"unix_socket": str(path.resolve())}
        assert result.identity["transport"] == "unix_socket"
        assert result.identity["configured_host"] == "localhost"
        assert result.identity["socket_path"] == str(path.resolve())
        assert result.identity["socket_device"] == os.stat(path).st_dev
        assert result.identity["socket_inode"] == os.stat(path).st_ino


def test_localhost_without_verified_socket_fails_closed():
    with pytest.raises(MySQLTransportError, match="mysql_localhost_socket_unavailable"):
        resolve_mysql_transport("localhost", 3306, socket_candidates=[])


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "db.internal.example"])
def test_non_localhost_hosts_remain_exact_tcp(host):
    result = resolve_mysql_transport(host, 4406, socket_candidates=[])
    assert result.connect == {"host": host, "port": 4406}
    assert result.identity == {"transport": "tcp", "host": host, "port": 4406}


def test_multiple_distinct_localhost_sockets_are_ambiguous():
    with tempfile.TemporaryDirectory(prefix="mcd-mysql-", dir="/tmp") as directory:
        first, first_path = _unix_socket(directory, "mysql.sock")
        second, second_path = _unix_socket(directory, "mysqld.sock")
        try:
            with pytest.raises(MySQLTransportError, match="mysql_localhost_socket_ambiguous"):
                resolve_mysql_transport(
                    "localhost",
                    3306,
                    socket_candidates=[str(first_path), str(second_path)],
                )
        finally:
            first.close()
            second.close()
