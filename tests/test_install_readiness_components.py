from __future__ import annotations

from unittest.mock import patch

from mcd_agent import install_readiness


def test_optional_component_readiness_is_bounded_and_service_aware() -> None:
    def version(command: str, _args: list[str]) -> tuple[bool, str]:
        return {
            "redis-server": (True, "Redis server v=7.4.1"),
            "rabbitmq-server": (True, "RabbitMQ 4.1.0"),
            "mydumper": (True, "mydumper 0.16.7"),
            "myloader": (False, ""),
            "apache2": (True, "Server version: Apache/2.4.62"),
            "httpd": (False, ""),
        }.get(command, (False, ""))

    def run(args: list[str], *, timeout_sec: int = 8) -> tuple[int, str]:
        return {
            "redis-server": (0, "active"),
            "rabbitmq-server": (1, "inactive"),
            "apache2": (0, "active"),
        }.get(args[-1], (1, "inactive"))

    with patch.object(install_readiness, "_cmd_version", side_effect=version), patch.object(
        install_readiness, "_run", side_effect=run
    ), patch.object(install_readiness.shutil, "which", side_effect=lambda name: f"/usr/bin/{name}"):
        redis = install_readiness._service_tool_state(("redis-server", "redis"), ("redis-server", "redis"))
        rabbitmq = install_readiness._service_tool_state(("rabbitmq-server", "rabbitmqctl"), ("rabbitmq-server",))
        mydumper = install_readiness._service_tool_state(("mydumper",))
        myloader = install_readiness._service_tool_state(("myloader",))
        apache = install_readiness._service_tool_state(("apache2", "httpd"), ("apache2", "httpd"))

    assert redis == {
        "installed": True, "version": "Redis server v=7.4.1", "path": "/usr/bin/redis-server",
        "active": True, "service": "redis-server",
    }
    assert rabbitmq["installed"] is True and rabbitmq["active"] is False
    assert mydumper == {"installed": True, "version": "mydumper 0.16.7", "path": "/usr/bin/mydumper"}
    assert myloader == {"installed": False, "version": ""}
    assert apache["installed"] is True and apache["active"] is True
