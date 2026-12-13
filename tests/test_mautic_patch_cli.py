import json
from pathlib import Path
import sys

import pytest

from test_cached_mautic_context import populated
from test_unified_patch_catalog import catalog_fixture
from mcd_agent import cli


def test_cli_all_applies_published_record_and_reports_original_operation(tmp_path, monkeypatch, capsys):
    config, installs = populated(tmp_path, monkeypatch)
    selected = installs[0]
    config.mcc_url = "https://example.invalid"
    value = catalog_fixture()
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    monkeypatch.setattr(cli, "load_config", lambda *a, **k: config)
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: value)
    monkeypatch.setattr("mcd_agent.state_push.sync_patch_inventory_after_operation", lambda *a, **k: {"status": "pending"})
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "mautic-patch", "apply", "--all",
        "--instance-uid", selected.instance_uid, "--run-id", "cli-all-fixture", "--json",
        "--config", str(tmp_path / "not-read-by-fixture")])
    assert cli.main() == 0
    result = json.loads(capsys.readouterr().out)
    assert result["schema"] == "mcd-mautic-patch-operation-v1"
    assert result["instance_uid"] == selected.instance_uid and result["run_id"] == "cli-all-fixture"
    assert result["selected"] == [value["records"][0]["id"]]
    assert [row["id"] for row in result["records"]] == result["selected"]
    assert result["catalog_sha256"] == value["sha256"] and result["status"] == "success"
    assert result["receipt_persistence"]["status"] == "saved"
    assert result["inventory_reconciliation"]["status"] == "pending"
    assert source.read_text() == "after\n"


@pytest.mark.parametrize("extra", [["--plan-json", "{}"], ["--plan-file", "/must-not-read"]])
def test_cli_has_no_inline_or_file_patch_transfer(extra):
    with pytest.raises(SystemExit):
        cli._build_parser().parse_args(["mautic-patch", "apply", "--instance-uid", "selected", "--all"] + extra)


def test_cli_all_and_selected_id_are_explicit_alternatives():
    parser = cli._build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["mautic-patch", "apply", "--instance-uid", "selected", "--all", "--patch-id", "PATCH-1"])
    args = parser.parse_args(["mautic-patch", "apply", "--instance-uid", "selected", "--all"])
    assert args.all and args.run_id is None


def test_cli_menu_is_a_consumer_of_the_same_status_and_apply_operation(monkeypatch):
    from mcd_agent import mautic_patch_operation
    calls = []
    def operation(config, **inputs):
        calls.append(inputs)
        return {"status": "success", "records": [{"id": "PATCH-1", "decision": "missing"}]}
    monkeypatch.setattr(mautic_patch_operation, "run", operation)
    answers = iter(["1", "0"])
    assert mautic_patch_operation.interactive(object(), "selected", ask=lambda _: next(answers), display=lambda _: None) == 0
    assert [call["operation"] for call in calls] == ["status", "apply", "status"]
    assert calls[1]["instance_uid"] == "selected" and calls[1]["patch_ids"] == ["PATCH-1"]
