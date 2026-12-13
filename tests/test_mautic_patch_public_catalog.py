"""One public catalog for registered/standalone cached instances and plugin reload."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading

import pytest

from test_cached_mautic_context import populated
from test_unified_patch_catalog import catalog_fixture, document
from mcd_agent.mautic_patch_public_catalog import fetch_catalog, PublicPatchCatalogError
from mcd_agent.plugins import _run_plugin_install_reload


@contextmanager
def published(value, status=200):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, dict(self.headers)))
            raw = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def log_message(self, *_):
            pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield "http://127.0.0.1:" + str(server.server_port), requests
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def configured(config, base):
    config.mcc_url = base
    config.mcc_token = "must-not-be-sent-to-public-catalog"
    config.plugins_repo_fallback_ip = None
    return config


def test_normal_public_client_uses_one_resource_without_credentials(tmp_path, monkeypatch):
    config, _ = populated(tmp_path, monkeypatch)
    value = catalog_fixture()
    with published(value) as (base, requests):
        assert fetch_catalog(configured(config, base))["sha256"] == value["sha256"]
    assert len(requests) == 1
    path, headers = requests[0]
    assert path == "/api/v1/agent/mautic-patches/catalog"
    assert headers["User-Agent"].startswith("mcd-agent/")
    assert headers["Accept"] == "application/json"
    assert "Authorization" not in headers


def test_plugin_reload_uses_same_actual_cached_instance_and_patch_engine(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    selected, neighbor = installs
    source = Path(selected.root) / "docroot/app/fixture.txt"
    source.parent.mkdir(parents=True)
    source.write_text("before\n")
    neighbor_source = Path(neighbor.root) / "neighbor"
    neighbor_source.write_text("untouched")
    calls = []
    monkeypatch.setattr("mcd_agent.plugins._run_plugin_template", lambda *a, **k: (calls.append(a[2]) or 0, "ok"))
    monkeypatch.setattr("mcd_agent.state_push.sync_patch_inventory_after_operation", lambda *a, **k: {"status": "pending"})
    with published(catalog_fixture()) as (base, _):
        _run_plugin_install_reload(configured(config, base), selected)
        assert source.read_text() == "after\n"
        _run_plugin_install_reload(config, selected)
    assert calls == ["mautic:plugin:install", "mautic:plugin:install"]
    assert neighbor_source.read_text() == "untouched"


def test_catalog_failure_and_unknown_source_block_before_plugin_reload(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    monkeypatch.setattr("mcd_agent.plugins._run_plugin_template", lambda *a, **k: pytest.fail("must not reload"))
    with published(catalog_fixture(), status=503) as (base, _):
        with pytest.raises(RuntimeError, match="public_patch_catalog_unavailable"):
            _run_plugin_install_reload(configured(config, base), installs[0])


def test_disabled_and_incompatible_records_do_not_mutate_before_reload(tmp_path, monkeypatch):
    config, installs = populated(tmp_path, monkeypatch)
    value = catalog_fixture()
    value["records"][0]["enabled"] = False
    value = document(value["records"])
    calls = []
    monkeypatch.setattr("mcd_agent.plugins._run_plugin_template", lambda *a, **k: (calls.append(a[2]) or 0, "ok"))
    monkeypatch.setattr("mcd_agent.state_push.sync_patch_inventory_after_operation", lambda *a, **k: {"status": "pending"})
    with published(value) as (base, _):
        _run_plugin_install_reload(configured(config, base), installs[0])
    assert calls == ["mautic:plugin:install"]


def test_changed_public_snapshot_is_rejected_without_transport_plan(tmp_path, monkeypatch):
    config, _ = populated(tmp_path, monkeypatch)
    value = catalog_fixture()
    with published(value) as (base, _):
        with pytest.raises(PublicPatchCatalogError, match="catalog_changed"):
            fetch_catalog(configured(config, base), expected_sha256="0" * 64)
