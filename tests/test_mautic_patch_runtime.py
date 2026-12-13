from pathlib import Path

import pytest

from mcd_agent import mautic_patch_runtime as runtime
from test_cached_mautic_context import populated
from test_unified_patch_catalog import catalog_fixture, document


def test_background_uses_same_cached_catalog_executor_and_normal_observation(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    selected = installs[0]
    config.mcc_url = "https://fixture.invalid"
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: catalog_fixture())
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *a, **k: pytest.fail("must use cache"))
    calls = []
    monkeypatch.setattr("mcd_agent.state_push.sync_patch_inventory_after_operation",
        lambda cfg, **kwargs: calls.append(kwargs) or {"status": "ok"})
    result = runtime.run(config, selected, phase="before_plugin_reload", run_id="background-fixture")
    assert result["schema"] == "mcd-mautic-patch-operation-v1"
    assert result["status"] == "success", result
    assert source.read_text() == "after\n"
    assert result["records"][0]["decision"] == "applied"
    assert result["inventory_reconciliation"]["status"] == "ok"
    assert calls[0]["instance_uid"] == selected.instance_uid
    assert result["run_id"] == "background-fixture"


def test_disabled_published_record_does_not_use_any_legacy_payload(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    config.mcc_url = "https://fixture.invalid"
    selected = installs[0]
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    records = catalog_fixture()["records"]
    records[0]["enabled"] = False
    monkeypatch.setattr("mcd_agent.plugins._fetch_json", lambda *a, **k: document(records))
    result = runtime.run(config, selected, phase="before_plugin_reload")
    assert result["status"] == "success" and result["selected"] == []
    assert source.read_text() == "before\n"


def test_unknown_cached_context_is_not_replaced_by_ad_hoc_discovery(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    from mcd_agent.inventory import InstanceInventory
    with InstanceInventory(config.state_db_path) as inventory:
        inventory.conn.execute("UPDATE instances SET mautic_context_json=NULL")
        inventory.conn.commit()
    monkeypatch.setattr("mcd_agent.discovery.discover_mautic", lambda *a, **k: pytest.fail("must not rediscover"))
    result = runtime.run(config, installs[0], phase="before_plugin_reload")
    assert result["status"] == "error"
    assert result["reason"] == "cached_instance_context_unavailable"
