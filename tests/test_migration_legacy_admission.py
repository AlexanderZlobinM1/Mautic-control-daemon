import json
import sys

import pytest
from mcd_agent import cli, instance_migrate


def test_legacy_cli_fails_before_loading_config_or_credentials(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda *a, **kw: pytest.fail("retired route must not load config"))
    monkeypatch.setattr(cli, "run_target_pull_migration", lambda *a, **kw: pytest.fail("retired implementation must not run"))
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "instance-migrate", "target-pull", "--config", str(tmp_path / "absent.toml"), "--json"])
    assert cli.main() == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error_code"] == "migration_legacy_route_disabled"
    assert result["ok"] is False and result["mutation_started"] is False


def test_relative_target_preflight_never_reaches_probe_or_adapter(monkeypatch):
    monkeypatch.setattr(instance_migrate, "_target_db_exists", lambda *a: pytest.fail("relative root must not query DB"))
    monkeypatch.setattr(instance_migrate, "run_runtime_adapter", lambda *a, **kw: pytest.fail("relative root must not launch adapter"))
    with pytest.raises(RuntimeError, match="target root must be absolute"):
        instance_migrate.preflight_target_relay(target_root="relative/root", target_db_name="db_allocated", runtime_adapter="fixture")
