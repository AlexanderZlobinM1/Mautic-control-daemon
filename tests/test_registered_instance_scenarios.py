from contextlib import closing, nullcontext
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from mcd_agent import api_instance_scenarios as scenarios
from mcd_agent import apt_jobs, daemon, scenario_command_runtime
from mcd_agent.api import MCDAPIService
from mcd_agent.enrollment import EnrollmentResult
from mcd_mautic_queue_provider.state import HybridTaskStore
from test_mcd_api import _config


CATALOG_SHA = "1" * 64
ROOT = "/var/www/disposable/public_html"
DOMAIN = "instance.fixture"


def _rules(module, names):
    return {"scenario_id": module, "catalog_sha256": CATALOG_SHA, "rules": {
        "module": {"id": module, "capability": "apply"},
        "command": {"tokens": [module, "apply"], "inputs": {
            "required": [{"name": name} for name in names], "optional": [],
        }},
        "context": {"bindings": {name: f"command.inputs.{name}" for name in names}},
        "argv_translation": {"required": [{"from": f"context.{name}"} for name in names], "optional": []},
    }}


def _composer_rules():
    active = _rules(scenarios.COMPOSER_SCENARIO, sorted(scenarios._COMPOSER_INPUTS))
    active["rules"]["execution"] = {"replay_policy": "never", "operation_id": "command.inputs.run_id"}
    active["rules"]["receipt"] = {"schema": scenarios.COMPOSER_RECEIPT_SCHEMA}
    return active


@pytest.fixture
def bound_controller(monkeypatch, tmp_path):
    cfg = _config(tmp_path)
    monkeypatch.setattr(scenarios, "instance_dispatch_fence", lambda *_args, **_kw: nullcontext(True))
    monkeypatch.setattr(scenarios, "focused_running_observation",
                        lambda *_args: {"drained": True, "running_observation_complete": True})
    cfg.command_timeout_sec = 10
    monkeypatch.setattr(scenarios, "_reconcile_composer_placement", lambda *_args: {"status": "ok"})
    service = MCDAPIService(cfg)
    service.credentials.install_registration(EnrollmentResult(
        "registration", "fixture-host", "fixture-agent", 5,
        "https://agent.example.test/api/v1/agent", "enrolled", "https://mcc.example.test",
        "fixture-state", "fixture-catalog",
    ), "fixture-inbound")
    instance = SimpleNamespace(instance_uid=DOMAIN, root=ROOT, primary_domain=DOMAIN, runtime="host",
                               install_type="zip", mautic_major=7)
    monkeypatch.setattr(scenarios, "load_cached_install", lambda *_args, **_kwargs: instance)
    monkeypatch.setattr(scenarios, "cached_local_context", lambda _instance: {"source_version": "7.2.3"})
    # The catalog loader is the already-tested rules-verification boundary.
    monkeypatch.setattr(scenarios, "command_identity", lambda rules: tuple(rules["command"]["tokens"]))
    monkeypatch.setattr(scenarios, "capability_id", lambda rules: rules["module"]["id"].replace("-", "_"))
    headers = {"Authorization": "Bearer fixture-inbound"}
    return service, cfg, headers


def _body(operation, operation_id, **inputs):
    return {"schema": "mcd-agent-operation-request-v1", "operation": operation,
            "operation_id": operation_id, "run_id": operation_id, "idempotency_key": operation_id,
            "scope": {"host_uid": "fixture-host", "instance_uid": DOMAIN}, "artifact_pins": [],
            "input": {"expected_root": ROOT, "expected_domain": DOMAIN, **inputs}}


def _worker(monkeypatch, service, cfg, headers, body):
    status, admitted = service.operation(body, headers)
    assert status == 202, admitted
    status, queued = service.operation(body, headers)
    assert status == 202 and queued["status"] == "queued"
    launched = []
    monkeypatch.setattr(daemon, "_submit_if_slot", lambda **kwargs: launched.append(kwargs) or True)
    with closing(HybridTaskStore(cfg.state_db_path, cfg)) as store:
        row, = store.pending_manual_requests(apt_jobs.host_task_root(cfg.state_db_path))
        daemon._dispatch_host_manual_requests(config=cfg, store=store, running={}, popens={})
        job, = launched
        assert job["args"] == scenarios.command(cfg, body["operation_id"], 5)
        assert job["manual_request_id"] == row["id"]
        assert job["stdout_path"] is None and job["stderr_path"] is None
        outcome = scenarios.execute(cfg, body["operation_id"], 5, service.credentials.registration())
        assert scenarios.execute(cfg, body["operation_id"], 5, service.credentials.registration()) == outcome
        store.finish_manual_request(row["id"], "done" if outcome["status"] == "succeeded" else "failed")
    path = "/api/v1/agent/receipts/" + body["operation_id"]
    _, receipt = service.request("GET", path, headers=headers)
    assert service.operation(body, headers) == (200, receipt)
    return receipt


def test_registered_upgrade_reuses_native_rules_and_queue(monkeypatch, bound_controller):
    service, cfg, headers = bound_controller
    active = _rules("mautic-upgrade", ("instance_uid", "target", "run_id"))
    monkeypatch.setattr(scenarios, "load_local_command_rules", lambda *_args, **_kw: [active])
    calls = []

    def execute(job, *, config):
        assert config is cfg
        calls.append(job)
        return {"status": "succeeded", "terminal_receipt": {
            "schema": "mcd-self-hosted-terminal-receipt-v2", "status": "succeeded", "final_version": "7.2.4",
        }}

    monkeypatch.setattr(scenario_command_runtime, "execute", execute)
    body = _body(scenarios.UPGRADE, "upgrade-1", target_version="7.2.4", scenario_catalog_sha256=CATALOG_SHA)
    assert _worker(monkeypatch, service, cfg, headers, body)["status"] == "succeeded"
    call, = calls
    assert call["input"] == {"instance_uid": DOMAIN, "target": "7.2.4", "run_id": "upgrade-1"}
    assert call["scenario_catalog_sha256"] == CATALOG_SHA


def test_registered_delete_requires_provider_to_enforce_plan_pin(monkeypatch, bound_controller):
    service, cfg, headers = bound_controller
    names = ("instance_uid", "host_address", "run_id", "operation", "expected_root", "expected_domain")
    active = _rules("mautic-delete", names)
    monkeypatch.setattr(scenarios, "load_local_command_rules", lambda *_args, **_kw: [active])
    calls = []
    provider_pin = "d" * 64
    policy_pin = "e" * 64
    scope = {"instance_uid": DOMAIN, "root": ROOT, "domain": DOMAIN,
             "host_address": "agent.example.test", "dns": "not_touched"}

    def execute(job, *, config):
        calls.append(job["input"])
        mode = job["input"]["operation"]
        return {"status": "succeeded", "terminal_receipt": {
            "scope": scope, "mode": mode, "schema": "mcc-mautic-delete-terminal-receipt-v1",
            "status": "succeeded", "mutation_started": mode == "apply", "run_id": job["input"]["run_id"],
            "delete_plan_sha256": provider_pin, "backup_contract_sha256": job["input"]["backup_contract_sha256"],
            "delete_plan": {"delete_resources": job["input"]["delete_resources"].split(","),
                            "delete_flags": dict(files=True, vhost=True, certificates=True, database=True, database_user=True)},
        }}

    monkeypatch.setattr(scenario_command_runtime, "execute", execute)
    options = dict(scenario_catalog_sha256=CATALOG_SHA, delete_files=True, delete_vhost=True, delete_db=True,
                   backup_enabled=True, backup_required=True, backup_contract_sha256=policy_pin,
                   backup_profile_sha256="b" * 64)
    plan = _body(scenarios.DELETE_PLAN, "plan-1", **options)
    status, rejected = service.operation(plan, headers)
    assert status == 422 and rejected["error_code"] == "instance_scenario_catalog_pin_unavailable"
    assert calls == []

    active = _rules("mautic-delete", (*names, "expected_delete_plan_sha256", "delete_resources",
                                    "backup_contract_sha256"))
    plan = _body(scenarios.DELETE_PLAN, "plan-2", **options)
    receipt = _worker(monkeypatch, service, cfg, headers, plan)
    assert receipt["status"] == "succeeded"
    pin = receipt["result"]["instance_scenario"]["delete_plan_sha256"]
    assert pin == provider_pin
    commit_options = {**options, "plan_operation_id": "plan-2", "confirm": True}
    changed_policy = {**commit_options, "backup_contract_sha256": "a" * 64}
    mismatch = _body(scenarios.DELETE, "changed-policy", **changed_policy, delete_plan_sha256=pin)
    status, rejected = service.operation(mismatch, headers)
    assert status == 422 and rejected["error_code"] == "instance_delete_plan_mismatch"
    stale = _body(scenarios.DELETE, "stale-1", **commit_options, delete_plan_sha256="b" * 64)
    status, rejected = service.operation(stale, headers)
    assert status == 422 and rejected["error_code"] == "instance_delete_plan_mismatch"
    monkeypatch.setattr(scenarios, "_predelete_backup", lambda *_args: {
        "status": "failed", "error_code": "predelete_backup_failed",
    })
    blocked = _body(scenarios.DELETE, "backup-blocked-1", **commit_options, delete_plan_sha256=pin)
    receipt = _worker(monkeypatch, service, cfg, headers, blocked)
    assert receipt["status"] == "blocked" and receipt["error_code"] == "predelete_backup_failed"
    assert [call["operation"] for call in calls] == ["preflight"]

    monkeypatch.setattr(scenarios, "_predelete_backup", lambda *_args: {
        "status": "succeeded", "backup_id": "backup-fixture", "sha256": "f" * 64,
    })
    commit = _body(scenarios.DELETE, "commit-1", **commit_options, delete_plan_sha256=pin)
    assert _worker(monkeypatch, service, cfg, headers, commit)["status"] == "succeeded"
    preflight, apply = calls
    assert preflight["host_address"] == "agent.example.test"
    assert apply["operation"] == "apply" and apply["expected_delete_plan_sha256"] == pin
    assert apply["delete_resources"] == "files,vhost,db"
    assert preflight["backup_contract_sha256"] == apply["backup_contract_sha256"] == policy_pin


def test_delete_plan_rejects_a_provider_attempting_unselected_resources(monkeypatch, bound_controller):
    service, cfg, headers = bound_controller
    active = _rules("mautic-delete", ("instance_uid", "host_address", "run_id", "operation", "expected_root",
                                    "expected_domain", "expected_delete_plan_sha256", "delete_resources",
                                    "backup_contract_sha256"))
    monkeypatch.setattr(scenarios, "load_local_command_rules", lambda *_args, **_kw: [active])
    monkeypatch.setattr(scenario_command_runtime, "execute", lambda job, *, config: {
        "status": "succeeded", "terminal_receipt": {
            "schema": "mcc-mautic-delete-terminal-receipt-v1", "status": "succeeded", "mode": "preflight",
            "scope": {"instance_uid": DOMAIN, "root": ROOT, "domain": DOMAIN,
                      "host_address": "agent.example.test", "dns": "not_touched"},
            "run_id": job["input"]["run_id"], "mutation_started": False, "delete_plan_sha256": "d" * 64,
            "backup_contract_sha256": "e" * 64,
            "delete_plan": {"delete_resources": ["db"], "delete_flags": {
                "files": True, "vhost": False, "certificates": False, "database": True, "database_user": False,
            }},
        },
    })
    request = _body(scenarios.DELETE_PLAN, "db-only", scenario_catalog_sha256=CATALOG_SHA, delete_files=False,
                    delete_vhost=False, delete_db=True, backup_enabled=False, backup_required=False,
                    backup_contract_sha256="e" * 64, backup_profile_sha256=None)
    receipt = _worker(monkeypatch, service, cfg, headers, request)
    assert receipt["status"] == "failed"
    assert receipt["error_code"] == "instance_delete_plan_resource_scope_invalid"
    assert "delete_plan_sha256" not in receipt["result"]["instance_scenario"]


def test_registered_composer_reuses_pinned_archive(monkeypatch, bound_controller):
    from mcd_agent import instance_runtime

    service, cfg, headers = bound_controller
    assert scenarios.COMPOSER not in scenarios.available_operations(cfg, service.credentials.registration())
    active = _composer_rules()
    monkeypatch.setattr(scenarios, "load_local_command_rules", lambda *_args, **_kwargs: [active])
    monkeypatch.setattr(instance_runtime, "composer_php_binding",
                        lambda install, **kwargs: ("8.5", Path("/fixture/vhost"), Path("/fixture/active")))
    assert scenarios.COMPOSER_PHP_CAPABILITY in scenarios.capabilities(cfg, service.credentials.registration())
    contents = b"disposable composer skeleton"
    digest = sha256(contents).hexdigest()
    base = "https://mcc.example.test/api/v1/agent/mautic-skeletons/7.2.3/8.5"
    metadata = dict(component_kind="composer", webroot="docroot", ready=True, mautic_version="7.2.3",
                    build_php="8.5", runtime_php="8.5", runtime_match="exact_build_php_minor",
                    artifact=dict(download_url=f"{base}/artifact/{digest}", sha256=digest, size_bytes=len(contents)))
    reads = []

    def open_request(req, *, timeout):
        assert req.get_header("Authorization") == "Bearer fixture-catalog"
        reads.append(req.full_url)
        return BytesIO(json.dumps(metadata).encode() if req.full_url == base else contents)

    def run_scenario(job, *, config):
        assert config is cfg
        assert job["command"] == {"command_id": "apply"}
        assert job["capability"] == {"capability_id": "mautic_composer_move"}
        assert job["scenario_catalog_sha256"] == CATALOG_SHA
        selected = job["input"]
        assert set(selected) == scenarios._COMPOSER_INPUTS
        assert (selected["instance_uid"], selected["expected_root"], selected["expected_domain"]) == (DOMAIN, ROOT, DOMAIN)
        assert selected["php_minor"] == "8.5"
        assert Path(selected["skeleton_archive"]).read_bytes() == contents
        return {"status": "succeeded", "terminal_receipt": {
            "schema": scenarios.COMPOSER_RECEIPT_SCHEMA, "status": "succeeded", "exit_code": 0,
            "run_id": selected["run_id"], "scope": {"instance_uid": DOMAIN, "root": ROOT, "domain": DOMAIN},
            "target_root": "/var/www/disposable-composer/public_html", "final_version": "7.2.3",
            "php_minor": "8.5", "skeleton_sha256": digest, "source_retained": True, "database_changed": False,
        }}

    monkeypatch.setattr(scenarios.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    monkeypatch.setattr(scenario_command_runtime, "execute", run_scenario)
    kwargs = dict(target_version="7.2.3", php_minor="8.5", skeleton_sha256=digest, skeleton_size_bytes=len(contents), confirm=True)
    status, rejected = service.operation(
        _body(scenarios.COMPOSER, "move-wrong-php", **{**kwargs, "php_minor": "8.4"}), headers,
    )
    assert status == 422 and rejected["error_code"] == "composer_move_php_minor_mismatch"
    assert reads == []
    status, rejected = service.operation(
        _body(scenarios.COMPOSER, "move-wrong-pin", **kwargs, scenario_catalog_sha256="b" * 64), headers,
    )
    assert status == 422 and rejected["error_code"] == "instance_scenario_catalog_pin_unavailable"
    assert reads == []
    receipt = _worker(monkeypatch, service, cfg, headers, _body(scenarios.COMPOSER, "move-1", **kwargs))
    assert receipt["status"] == "succeeded"
    assert receipt["result"]["instance_scenario"]["composer_move"]["php_minor"] == "8.5"
    assert receipt["result"]["instance_scenario"]["composer_move"]["skeleton_sha256"] == digest
    assert reads == [base, f"{base}/artifact/{digest}"]
    assert scenarios._selected_skeleton(cfg, kwargs, service.credentials.registration())[0].read_bytes() == contents
    assert len(reads) == 2
    automatic = {"target_version": "7.2.3", "php_minor": "8.5"}
    assert scenarios._selected_skeleton(cfg, automatic, service.credentials.registration())[1:] == (digest, len(contents))
    # Resolve the current catalog pin without fetching already-verified bytes.
    assert reads == [base, f"{base}/artifact/{digest}", base]

    metadata["artifact"]["download_url"] = "https://other.example.test/artifact"
    Path(cfg.state_db_path).with_name("registered-composer-skeletons").joinpath(digest + ".tar.gz").unlink()
    with pytest.raises(ValueError, match="composer_skeleton_pin_mismatch"):
        scenarios._selected_skeleton(cfg, kwargs, service.credentials.registration())
    assert reads[-1] == base


def test_registered_composer_launches_verified_local_scenario(monkeypatch, bound_controller, tmp_path):
    import sys

    from mcd_agent import instance_runtime, scenario_sync, state_push
    from test_scenario_rules import _rules as rules_fixture

    service, cfg, headers = bound_controller
    bundle = scenario_sync.runtime_root(cfg) / scenarios.COMPOSER_SCENARIO / "fixture"
    bundle.mkdir(parents=True)
    entrypoint = bundle / "scenario.py"
    entrypoint.write_text(f"#!{sys.executable}\n" + """
import json
from hashlib import sha256
from pathlib import Path
import sys
args = dict(zip(sys.argv[1::2], sys.argv[2::2], strict=True))
assert Path(args['--skeleton-archive']).read_bytes() == b'verified input'
assert sha256(b'verified input').hexdigest() == args['--skeleton-sha256']
assert int(args['--skeleton-size-bytes']) == len(b'verified input')
assert args['--php-minor'] == '9.2'
assert args['--target-version'] == '99.12.3'
print(json.dumps({
    'schema': 'mcc-mautic-composer-move-terminal-receipt-v1', 'status': 'succeeded', 'exit_code': 0,
    'run_id': args['--run-id'], 'scope': {'instance_uid': args['--instance-uid'],
        'root': args['--expected-root'], 'domain': args['--expected-domain']},
    'final_version': args['--target-version'], 'php_minor': args['--php-minor'],
    'skeleton_sha256': args['--skeleton-sha256'], 'target_root': '/srv/converted', 'mutation_started': True,
    'source_retained': True, 'database_changed': False,
}))
""", encoding="utf-8")
    entry = {"path": entrypoint.name, "size": entrypoint.stat().st_size,
             "sha256": sha256(entrypoint.read_bytes()).hexdigest(), "executable": True}
    rules = rules_fixture()
    rules["module"]["id"] = scenarios.COMPOSER_SCENARIO
    rules["command"]["tokens"] = [scenarios.COMPOSER_SCENARIO, "apply"]
    fields = [{
        "name": name, "flag": "--" + name.replace("_", "-"),
        "type": {"target_version": "semver", "expected_root": "path", "skeleton_archive": "path"}.get(name, "string"),
    } for name in sorted(scenarios._COMPOSER_INPUTS)]
    rules["command"]["inputs"].update(required=fields, optional=[])
    rules["context"]["bindings"] = {field["name"]: f"command.inputs.{field['name']}" for field in fields}
    rules["argv_translation"].update(executable=entry, required=[
        {"flag": field["flag"], "type": field["type"], "from": f"context.{field['name']}", "authority": "mcd_context"}
        for field in fields
    ])
    rules["execution"] = {"replay_policy": "never", "operation_id": "command.inputs.run_id"}
    rules["receipt"]["schema"] = scenarios.COMPOSER_RECEIPT_SCHEMA
    rules_raw = json.dumps(rules).encode()
    (bundle / "rules.json").write_bytes(rules_raw)
    catalog = json.dumps({"schema": "mcc-standalone-scenario-manifest-v1", "publication": {"status": "active"},
                          "entrypoint": entry, "files": [entry]}).encode()
    (bundle / "standalone.json").write_bytes(catalog)
    (bundle / "manifest.json").write_text(json.dumps({
        "schema": "mcc-mcd-scenario-manifest-v1", "id": scenarios.COMPOSER_SCENARIO, "version": "1.0.0",
        "scenario_catalog": "standalone.json",
        "command_rules": {"file": "rules.json", "size": len(rules_raw), "sha256": sha256(rules_raw).hexdigest()},
    }))
    archive = tmp_path / "verified.tar.gz"
    archive.write_bytes(b"verified input")
    monkeypatch.setattr(scenarios, "_selected_skeleton", lambda *_args: (
        archive, sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size,
    ))
    monkeypatch.setattr(instance_runtime, "composer_php_binding",
                        lambda *_args, **_kwargs: ("9.2", Path("/fixture/vhost"), Path("/fixture/active")))
    monkeypatch.setattr(scenarios, "cached_local_context", lambda _instance: {"source_version": "99.12.3"})
    monkeypatch.setattr(state_push, "sync_patch_inventory_after_operation", lambda *_args, **_kwargs: {"status": "ok"})
    receipt = _worker(monkeypatch, service, cfg, headers, _body(
        scenarios.COMPOSER, "move-verified-cli", confirm=True,
    ))
    assert receipt["status"] == "succeeded", receipt
    outcome = receipt["result"]["instance_scenario"]
    assert outcome["scenario"]["id"] == scenarios.COMPOSER_SCENARIO
    assert outcome["composer_move"]["target_root"] == "/srv/converted"


def test_composer_cli_exists_only_with_verified_rules(bound_controller, monkeypatch, capsys):
    import sys

    from mcd_agent import cli

    _service, cfg, _headers = bound_controller
    Path(cfg.config_file_path).write_text("", encoding="utf-8")
    monkeypatch.setattr(cli, "load_config", lambda *args, **kwargs: cfg)
    monkeypatch.setattr(cli, "load_local_command_rules", lambda *args, **kwargs: [])
    monkeypatch.setattr(sys, "argv", ["mcd-cli", "composer-move", "--config", cfg.config_file_path,
                                    "--instance-uid", DOMAIN, "--yes", "--json"])
    assert cli.main() == 2
    assert "invalid choice" in capsys.readouterr().err

    monkeypatch.setattr(cli, "load_local_command_rules", lambda *args, **kwargs: [_composer_rules()])
    calls = []

    def run(config, **kwargs):
        calls.append((config, kwargs))
        return {"status": "succeeded"}

    monkeypatch.setattr(scenarios, "run_local_composer", run)
    assert cli.main() == 0
    assert calls == [(cfg, {"instance_uid": DOMAIN, "root": None, "domain": None, "major": None, "confirm": True})]
    assert json.loads(capsys.readouterr().out)["status"] == "succeeded"


@pytest.mark.parametrize("state_accepted", [False, True])
def test_failed_composer_callback_survives_state_failure(monkeypatch, bound_controller, tmp_path, state_accepted):
    from mcd_agent import api, instance_runtime, nginx_external, service_profiles, state_push

    service, cfg, headers = bound_controller
    monkeypatch.setattr(scenarios, "load_local_command_rules", lambda *_args, **_kwargs: [_composer_rules()])
    cfg.custom_cache_dir = str(tmp_path / "custom")
    monkeypatch.setattr(instance_runtime, "composer_php_binding",
                        lambda *_args, **_kwargs: ("8.5", Path("/fixture/vhost"), Path("/fixture/active")))
    monkeypatch.setattr(scenarios, "_selected_skeleton", lambda *_args: (tmp_path / "verified-skeleton.tar.gz", CATALOG_SHA, 100))
    monkeypatch.setattr(service_profiles, "fetch_service_profile", lambda *_args, **_kwargs: {"status": "ok"})

    def run_scenario(_job, *, config):
        with pytest.raises(nginx_external.CustomSelectedTaskError) as error:
            nginx_external.prepare_registered_vhost(config, "write_switched_vhost", {
                "source_root": ROOT, "nginx_root": "/fixture/composer/docroot", "php_version": "8.5",
                "site_available": "/fixture/vhost", "site_enabled": "/fixture/active",
            }, service.credentials.registration())
        return {"status": "failed", "terminal_receipt": {"status": "failed", "error_code": str(error.value)}}

    monkeypatch.setattr(scenario_command_runtime, "execute", run_scenario)
    operation_id = "move-handler-missing"
    body = _body(scenarios.COMPOSER, operation_id, target_version="7.2.3", php_minor="8.5",
                 skeleton_sha256=CATALOG_SHA, skeleton_size_bytes=100, confirm=True)
    assert service.operation(body, headers)[0] == 202
    with closing(HybridTaskStore(cfg.state_db_path, cfg)) as store:
        row, = store.pending_manual_requests(apt_jobs.host_task_root(cfg.state_db_path))
        store.mark_manual_request_launched(row["id"], "fixture")
        outcome = scenarios.execute(cfg, operation_id, 5, service.credentials.registration())
        assert outcome["reason"] == "nginx_registered_handler_not_selected"
        store.finish_manual_request(row["id"], "failed")
    assert service.receipts.get(operation_id)["status"] == "accepted"

    events = []

    def post(registration, path, payload, *, timeout):
        assert registration["state_credential"] == "fixture-state"
        events.append(path)
        if path == "/api/v1/agent/state" and not state_accepted:
            return False, "http_409"
        if path.endswith(operation_id):
            assert payload["status"] == "failed"
            assert payload["started_at"] and payload["completed_at"]
            assert payload["error_code"] == "nginx_registered_handler_not_selected"
        return True, "http_200"

    def acknowledge(*_args):
        raise OSError("fixture: local plugin inventory unavailable")

    monkeypatch.setattr(api, "post_registration_message", post)
    monkeypatch.setattr(state_push, "_ack_plugin_inventory_sync", acknowledge)
    pusher = state_push.MCCStatePusher.__new__(state_push.MCCStatePusher)
    pusher.cfg = cfg
    pusher.runtime_store = None
    if state_accepted:
        with pytest.raises(OSError, match="local plugin inventory unavailable"):
            pusher.send({})
    else:
        assert pusher.send({}) == (False, "http_409")
    assert events == ["/api/v1/agent/state", f"/api/v1/agent/receipts/{operation_id}"]
    assert service.receipts._path(operation_id).with_suffix(".ack").exists()
    assert service.request("GET", events[-1], headers=headers)[1]["status"] == "failed"


def test_upgrade_release_requests_use_registered_origin_and_catalog_credential(monkeypatch, bound_controller):
    from mcd_agent import mautic_upgrade_release

    _service, cfg, _headers = bound_controller
    cfg.mcc_url = "https://legacy.example.test"
    cfg.mcc_token = "old-credential"
    requests = []

    def open_request(req, *, timeout):
        requests.append((req.full_url, req.get_method(), req.get_header("Authorization"), req.data))
        return BytesIO(b"{}")

    monkeypatch.setattr(mautic_upgrade_release.request, "build_opener", lambda *_: SimpleNamespace(open=open_request))
    assert mautic_upgrade_release._mcc_json(cfg, "") == {}
    assert mautic_upgrade_release._mcc_json(cfg, "/transition-check", payload={"instance_uid": DOMAIN}) == {}
    assert requests == [
        ("https://mcc.example.test/api/v1/agent/mautic/releases", "GET", "Bearer fixture-catalog", None),
        ("https://mcc.example.test/api/v1/agent/mautic/releases/transition-check", "POST",
         "Bearer fixture-catalog", json.dumps({"instance_uid": DOMAIN}, separators=(",", ":")).encode()),
    ]
