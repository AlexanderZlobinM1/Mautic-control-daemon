import json
import sys
from types import SimpleNamespace

import pytest

from mcd_agent import cli


@pytest.mark.parametrize(("ok", "catchup_ok", "expected_rc"), [(True, True, 0), (False, False, 1), (True, False, 1)])
@pytest.mark.parametrize("as_json", [True, False])
def test_target_finalize_terminal_receipt_owns_json_stdout(
    tmp_path, monkeypatch, capsys, ok, catchup_ok, expected_rc, as_json
):
    """Progress and nested receipts cannot become part of the terminal JSON."""
    cfg = SimpleNamespace(state_db_path=str(tmp_path / "state.db"))
    monkeypatch.setattr(cli, "load_config", lambda *a, **kw: cfg)
    monkeypatch.setattr(cli, "load_local_command_rules", lambda *a, **kw: [], raising=False)
    payload = {
        "schema": "mcd-instance-migration-result-v2",
        "ok": ok, "catchup_ok": catchup_ok, "phase": "target_prepared",
        "migration_complete": False, "next_operation": "target-issue-certificate",
        "target_root": str(tmp_path / "target"), "target_db_name": "allocated_db",
    }
    calls = []

    def finalize(config, **kwargs):
        assert config is cfg
        assert kwargs["target_db_password"] == "private-fixture"
        print("progress: 88 target web config")
        print(json.dumps({"schema": "nested-component-receipt", "ok": True}, indent=2))
        print("progress: 94 target healthcheck")
        return payload

    def push(config, reason, **kwargs):
        calls.append((reason, kwargs["root"]))
        print(json.dumps({"schema": "state-push-receipt", "ok": True}))

    monkeypatch.setattr(cli, "finalize_target_relay", finalize)
    monkeypatch.setattr(cli, "_push_state_after_change", push)
    monkeypatch.setenv("MCD_MIGRATION_TARGET_DB_PASSWORD", "private-fixture")
    args = [
        "mcd-cli", "instance-migrate", "target-finalize", "--config", str(tmp_path / "missing.toml"),
        "--target-root", payload["target_root"], "--target-db-name", "allocated_db",
        "--target-db-user", "allocated_user",
    ]
    monkeypatch.setattr(sys, "argv", args + (["--json"] if as_json else []))
    assert cli.main() == expected_rc
    output = capsys.readouterr()
    assert "private-fixture" not in output.out + output.err
    assert bool(calls) is (ok and catchup_ok)
    if as_json:
        assert json.loads(output.out) == payload
        assert len(output.out.splitlines()) == 1
        assert "nested-component-receipt" in output.err
        assert "progress: 94" in output.err
        assert ("state-push-receipt" in output.err) is (ok and catchup_ok)
    else:
        assert "progress: 94" in output.out
        assert "nested-component-receipt" in output.out
        assert '"migration_complete": false' in output.out


def test_target_finalize_exception_has_no_success_receipt(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "load_config", lambda *a, **kw: SimpleNamespace())
    monkeypatch.setattr(cli, "load_local_command_rules", lambda *a, **kw: [], raising=False)
    def fail(*a, **kw):
        print('{"schema":"partial-step","ok":true}')
        raise RuntimeError("healthcheck failed")
    monkeypatch.setattr(cli, "finalize_target_relay", fail)
    monkeypatch.setenv("MCD_MIGRATION_TARGET_DB_PASSWORD", "fixture")
    monkeypatch.setattr(sys, "argv", [
        "mcd-cli", "instance-migrate", "target-finalize", "--json",
        "--config", str(tmp_path / "missing.toml"), "--target-root", str(tmp_path / "target"),
        "--target-db-name", "allocated_db", "--target-db-user", "allocated_user",
    ])
    with pytest.raises(RuntimeError, match="healthcheck failed"):
        cli.main()
    output = capsys.readouterr()
    assert output.out == ""
    assert "partial-step" in output.err
