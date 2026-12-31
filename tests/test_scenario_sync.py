from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

from mcd_agent import scenario_sync


def _payload(package: bytes) -> dict[str, object]:
    row = {
        "id": "mautic-upgrade",
        "version": "7.2.3",
        "entrypoint": "scenario.py",
        "package": {"file": "mautic-upgrade-7.2.3.sh", "sha256": "sha256:" + hashlib.sha256(package).hexdigest(), "size": len(package)},
        "dependencies": [],
        "download_url": "https://mcc.example/api/v1/agent/scenarios/debian/mautic-upgrade/7.2.3/artifact",
    }
    projection = scenario_sync._manifest_projection(family="debian", rows=[row])
    return {
        "schema": scenario_sync.SYNC_SCHEMA,
        "contract_version": scenario_sync.CONTRACT_VERSION,
        "family": "debian",
        "runtime_directory": "scenario",
        "replace": True,
        "manifest_sha256": "sha256:" + hashlib.sha256(scenario_sync._canonical(projection)).hexdigest(),
        "scenarios": [row],
    }


def _config(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        state_db_path=str(tmp_path / "var" / "mcd-state.db"),
        mcd_install_dir=str(tmp_path / "opt" / "mcd"),
        mcc_url="https://mcc.example",
        mcc_token="token",
    )


def test_state_sync_accepts_authenticated_https_artifact_origin_with_legacy_mcc_transport(tmp_path):
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)
    payload["scenarios"][0]["download_url"] = (
        "https://servercontrol.sales-snap.com/api/v1/agent/scenarios/"
        "debian/mautic-upgrade/7.2.3/artifact"
    )
    config = _config(tmp_path)
    config.mcc_url = "http://65.21.54.91"

    family, manifest_sha, rows = scenario_sync._validate_sync(config, payload)

    assert family == "debian"
    assert manifest_sha == payload["manifest_sha256"]
    assert rows[0]["download_url"].startswith("https://servercontrol.sales-snap.com/")


def test_state_sync_rejects_artifact_url_outside_authenticated_https_boundary(tmp_path):
    package = b"#!/bin/sh\nexit 0\n"
    config = _config(tmp_path)
    config.mcc_url = "http://65.21.54.91"

    invalid_urls = (
        "http://servercontrol.sales-snap.com/api/v1/agent/scenarios/debian/mautic-upgrade/7.2.3/artifact",
        "https://user:secret@servercontrol.sales-snap.com/api/v1/agent/scenarios/debian/mautic-upgrade/7.2.3/artifact",
        "https://servercontrol.sales-snap.com/api/v1/agent/scenarios/debian/mautic-upgrade/7.2.3/artifact?token=secret",
        "https://servercontrol.sales-snap.com/api/v1/agent/scenarios/debian/mautic-upgrade/7.2.3/artifact#fragment",
    )
    for url in invalid_urls:
        payload = _payload(package)
        payload["scenarios"][0]["download_url"] = url
        try:
            scenario_sync._validate_sync(config, payload)
        except scenario_sync.ScenarioSyncError as exc:
            assert exc.code == "scenario_sync_download_url_invalid"
        else:
            raise AssertionError(f"unsafe artifact URL accepted: {url}")


def test_state_sync_rejects_https_artifact_url_outside_exact_scenario_path(tmp_path):
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)
    payload["scenarios"][0]["download_url"] = (
        "https://servercontrol.sales-snap.com/api/v1/agent/scenarios/"
        "debian/mautic-upgrade/7.2.3/other"
    )

    try:
        scenario_sync._validate_sync(_config(tmp_path), payload)
    except scenario_sync.ScenarioSyncError as exc:
        assert exc.code == "scenario_sync_download_path_invalid"
    else:
        raise AssertionError("artifact URL outside exact scenario path accepted")


def _runtime_release_fixture(root: Path) -> None:
    files: list[Path] = []
    for relative in (
        "mcd_agent/__init__.py",
        "mcd_agent/daemon.py",
        "mcd_agent/state_push.py",
        "mcd_agent/mcd_control.py",
        "requirements.txt",
        "wheel/mcd_agent.whl",
    ):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"runtime fixture\n")
        files.append(path)
    manifest = {
        "schema": "mcd-runtime-package-v1",
        "version": "1.7.48",
        "wheel": "wheel/mcd_agent.whl",
        "requirements": "requirements.txt",
        "payload_sha256": {
            path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in files
        },
    }
    (root / "mcd-runtime-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


def test_state_sync_verifies_and_activates_then_reuses_exact_cache(tmp_path, monkeypatch):
    config = _config(tmp_path)
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, *_args):
            return package

    calls = []
    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: calls.append(True) or Response())
    first = scenario_sync.apply_sync(config, payload)
    assert first["status"] == "activated"
    assert calls == [True]
    runtime = scenario_sync.read_runtime(config)
    assert runtime["manifest_sha256"] == payload["manifest_sha256"]
    local = scenario_sync.local_scenario(config, "mautic-upgrade")
    assert local["pin"]["artifact_media_type"] == "application/x-sh"
    assert local["pin"]["artifact_digest"] == "sha256:" + hashlib.sha256(package).hexdigest()

    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("cache miss")))
    second = scenario_sync.apply_sync(config, payload)
    assert second["status"] == "already_current"


def test_state_sync_preserves_standalone_cli_catalog_references(tmp_path, monkeypatch):
    config = _config(tmp_path)
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)
    payload["scenarios"][0].update({
        "execution_contract": "standalone-cli-v1",
        "scenario_catalog": "/opt/mcd/catalog/mautic-upgrade/manifest.json",
        "patch_catalog": "/opt/mcd/catalog/mautic-upgrade/patch-catalog.json",
    })
    projection = scenario_sync._manifest_projection(family="debian", rows=scenario_sync._runtime_rows(payload))
    payload["manifest_sha256"] = "sha256:" + hashlib.sha256(scenario_sync._canonical(projection)).hexdigest()

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, *_args):
            return package

    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: Response())
    assert scenario_sync.apply_sync(config, payload)["status"] == "activated"
    local = scenario_sync.local_scenario(config, "mautic-upgrade")
    assert local["pin"]["execution_contract"] == "standalone-cli-v1"
    assert local["pin"]["scenario_catalog"].endswith("manifest.json")
    assert local["pin"]["patch_catalog"].endswith("patch-catalog.json")


def test_synced_scenario_cache_does_not_break_next_config_load(tmp_path, monkeypatch):
    from mcd_agent import config as config_module

    config = _config(tmp_path)
    runtime = Path(config.mcd_install_dir) / "runtime"
    _runtime_release_fixture(runtime)
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, *_args):
            return package

    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: Response())
    assert scenario_sync.apply_sync(config, payload)["status"] == "activated"
    monkeypatch.setattr(config_module, "DEFAULT_RUNTIME_ARTIFACT_DIR", str(runtime))
    config_path = tmp_path / "mcd.toml"
    config_path.write_text(
        "[mcc]\nurl=\"https://mcc.example\"\ntoken=\"token\"\n"
        "[state]\nbackend=\"sqlite\"\n",
        encoding="utf-8",
    )

    loaded = config_module.load_config(str(config_path), allow_recover_from_mcc=False)

    assert loaded.mcc_url == "https://mcc.example"
    assert scenario_sync.local_scenario(config, "mautic-upgrade")["pin"]["artifact_digest"].startswith("sha256:")


def test_state_sync_does_not_replace_active_runtime_after_digest_failure(tmp_path, monkeypatch):
    config = _config(tmp_path)
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def read(self, *_args):
            return package

    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: Response())
    assert scenario_sync.apply_sync(config, payload)["status"] == "activated"
    original = scenario_sync.read_runtime(config)

    changed = json.loads(json.dumps(payload))
    changed["scenarios"][0]["version"] = "7.2.4"
    changed["scenarios"][0]["package"]["sha256"] = "0" * 64
    changed["manifest_sha256"] = "sha256:" + hashlib.sha256(scenario_sync._canonical(scenario_sync._manifest_projection(family="debian", rows=changed["scenarios"]))).hexdigest()
    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: Response())
    failed = scenario_sync.apply_sync(config, changed)
    assert failed["status"] == "failed"
    assert scenario_sync.read_runtime(config)["manifest_sha256"] == original["manifest_sha256"]


def test_inflight_sync_and_retired_catalog_do_not_poison_ready_runtime(tmp_path, monkeypatch):
    """A config read during download must see a ready package, not checkout drift."""
    from mcd_agent import config as config_module, self_update

    config = _config(tmp_path)
    runtime = Path(config.mcd_install_dir) / "runtime"
    _runtime_release_fixture(runtime)
    monkeypatch.setattr(config_module, "DEFAULT_RUNTIME_ARTIFACT_DIR", str(runtime))
    config_path = tmp_path / "mcd.toml"
    config_path.write_text('[mcc]\nurl="https://mcc.example"\ntoken="token"\n[state]\nbackend="sqlite"\n')
    package = b"#!/bin/sh\nexit 0\n"
    payload = _payload(package)
    checks = []

    class Response:
        def __enter__(self):
            stage = next(runtime.glob(".scenario-sync-*"))
            (stage / "manifest.json").write_text("{}")
            retired = runtime / (".scenario-old-" + "a" * 16)
            retired.mkdir(exist_ok=True)
            (retired / "manifest.json").write_text("{}")
            assert self_update._runtime_manifest(runtime, allow_runtime_cache=True)
            assert config_module.load_config(str(config_path), allow_recover_from_mcc=False).mcc_url == "https://mcc.example"
            checks.append(True)
            return self

        def __exit__(self, *_args):
            return None

        def read(self, *_args):
            return package

    monkeypatch.setattr(scenario_sync.request, "urlopen", lambda *_args, **_kwargs: Response())
    assert scenario_sync.apply_sync(config, payload)["status"] == "activated"
    assert checks == [True]
    assert scenario_sync.read_runtime(config)["manifest_sha256"] == payload["manifest_sha256"]
    # Detached install packages still reject transport staging/cache contents.
    import pytest
    with pytest.raises(RuntimeError, match="mutable cache directory"):
        self_update._runtime_manifest(runtime)
    (runtime / ".scenario-other").mkdir()
    (runtime / ".scenario-other" / "payload.py").write_text("unexpected")
    with pytest.raises(RuntimeError, match="unlisted payload"):
        self_update._runtime_manifest(runtime, allow_runtime_cache=True)


def test_runtime_rejects_symlink_in_place_of_sync_staging_directory(tmp_path):
    import pytest
    from mcd_agent import self_update

    runtime = tmp_path / "runtime"
    _runtime_release_fixture(runtime)
    outside = tmp_path / "outside"
    outside.mkdir()
    (runtime / ".scenario-sync-abcdefgh").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError, match="mutable cache path is invalid"):
        self_update._runtime_manifest(runtime, allow_runtime_cache=True)


def test_sync_transaction_can_start_during_runtime_file_walk(tmp_path, monkeypatch):
    from mcd_agent import self_update

    runtime = tmp_path / "runtime"
    _runtime_release_fixture(runtime)
    original = Path.rglob

    def walk(path, pattern):
        if path == runtime:
            stage = runtime / ".scenario-sync-abcdefgh"
            stage.mkdir(exist_ok=True)
            (stage / "manifest.json").write_text("{}")
        return original(path, pattern)

    monkeypatch.setattr(Path, "rglob", walk)
    assert self_update._runtime_manifest(runtime, allow_runtime_cache=True)
    # Interrupted staging is not update state and must never be replayed/carried.
    destination = tmp_path / "next"
    destination.mkdir()
    assert self_update._preserve_runtime_cache(runtime, destination) == []
    assert list(destination.iterdir()) == []


def _next_publication(package, version, scenario_id="mautic-upgrade"):
    payload = _payload(package)
    row = payload["scenarios"][0]
    row.update(id=scenario_id, version=version,
               download_url=f"https://mcc.example/api/v1/agent/scenarios/debian/{scenario_id}/{version}/artifact")
    row["package"]["file"] = f"{scenario_id}-{version}.sh"
    projection = scenario_sync._manifest_projection(family="debian", rows=[row])
    payload["manifest_sha256"] = "sha256:" + hashlib.sha256(scenario_sync._canonical(projection)).hexdigest()
    return payload


def test_auto_updates_only_new_revisions_and_absent_publication_keeps_local_selection(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    objects = {}
    def download(_cfg, row, destination):
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(objects[scenario_sync._raw_sha(row["package"]["sha256"])])
    monkeypatch.setattr(scenario_sync, "_download", download)
    for payload in (_next_publication(b"old", "7.2.3"), _next_publication(b"new", "7.2.4"), _next_publication(b"other", "1.0.0", "other")):
        objects[scenario_sync._raw_sha(payload["scenarios"][0]["package"]["sha256"])] = {"7.2.3": b"old", "7.2.4": b"new", "1.0.0": b"other"}[payload["scenarios"][0]["version"]]
        receipt = scenario_sync.apply_sync(cfg, payload)
        assert receipt["status"] == "activated", receipt
    runtime = scenario_sync.read_runtime(cfg)
    assert {(row["id"], row["version"]) for row in runtime["scenarios"]} == {("mautic-upgrade", "7.2.4"), ("other", "1.0.0")}
    # Publishing an older revision is not a request to downgrade the local cache.
    older = _next_publication(b"old", "7.2.3")
    assert scenario_sync.apply_sync(cfg, older)["status"] == "activated"
    assert {row["version"] for row in scenario_sync.read_runtime(cfg)["scenarios"] if row["id"] == "mautic-upgrade"} == {"7.2.4"}


def test_host_scenario_hold_keeps_current_bytes_without_fetch_and_unhold_updates(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    old = _next_publication(b"old", "7.2.3")
    new = _next_publication(b"new", "7.2.4")
    fetched = []
    def download(_cfg, row, destination):
        fetched.append(row["version"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(b"old" if row["version"] == "7.2.3" else b"new")
    monkeypatch.setattr(scenario_sync, "_download", download)
    assert scenario_sync.apply_sync(cfg, old)["status"] == "activated"
    cfg.scenario_update_holds = ["mautic-upgrade"]
    held = scenario_sync.apply_sync(cfg, new)
    assert held["status"] == "activated" and fetched == ["7.2.3"]
    runtime = scenario_sync.read_runtime(cfg)
    assert runtime["scenarios"][0]["version"] == "7.2.3"
    assert runtime["publication_manifest_sha256"] == new["manifest_sha256"]
    assert runtime["update_policy"] == {"default": "auto", "held": ["mautic-upgrade"]}
    assert scenario_sync.apply_sync(cfg, new)["status"] == "already_current"
    cfg.scenario_update_holds = []
    assert "publication_manifest_sha256" not in scenario_sync.read_runtime(cfg)
    assert scenario_sync.apply_sync(cfg, new)["status"] == "activated"
    assert scenario_sync.read_runtime(cfg)["scenarios"][0]["version"] == "7.2.4"
    assert fetched == ["7.2.3", "7.2.4"]


def test_hold_without_local_copy_does_not_claim_loaded_support_or_download(tmp_path, monkeypatch):
    cfg = _config(tmp_path)
    cfg.scenario_update_holds = ["mautic-upgrade"]
    monkeypatch.setattr(scenario_sync, "_download", lambda *_: (_ for _ in ()).throw(AssertionError("held scenario must not download")))
    assert scenario_sync.apply_sync(cfg, _next_publication(b"new", "7.2.4"))["status"] == "activated"
    runtime = scenario_sync.read_runtime(cfg)
    assert runtime["scenarios"] == [] and runtime["update_policy"]["held"] == ["mautic-upgrade"]


def test_hold_is_an_existing_host_runtime_setting_and_does_not_change_other_values():
    from dataclasses import dataclass, field
    import pytest
    from mcd_agent.config import apply_runtime_overrides, runtime_effective_map, runtime_supported_keys
    @dataclass(frozen=True)
    class Settings:
        scenario_update_holds: list[str] = field(default_factory=list)
        php_bin: str = "/operator/php"
    before = Settings()
    after, applied, unsupported, blocked = apply_runtime_overrides(before, {"scenario_update_holds": ["one", "one", "two"]})
    assert applied == ["scenario_update_holds"] and unsupported == blocked == []
    assert before.scenario_update_holds == [] and after.scenario_update_holds == ["one", "two"]
    assert after.php_bin == before.php_bin
    assert runtime_effective_map(after)["scenario_update_holds"] == ["one", "two"]
    assert "scenario_update_holds" in runtime_supported_keys()
    for invalid in ("one", ["../escape"], [None]):
        with pytest.raises(ValueError, match="scenario_update_holds_invalid"):
            apply_runtime_overrides(before, {"scenario_update_holds": invalid})


def test_enrolled_agent_refuses_unsigned_or_modified_signed_publications(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from mcd_agent import mcc_instance_operations

    config = _config(tmp_path)
    package = b"#!/bin/sh\nexit 0\n"
    offer = _payload(package)
    enrolled = {"origin": config.mcc_url, "token": "sandbox-token", "host_name": "enrolled",
                "agent_id": "agent", "host_fingerprint": "fingerprint"}
    monkeypatch.setattr(mcc_instance_operations, "local_enrollment", lambda _: enrolled)
    downloads = []

    class Response:
        def __enter__(self):
            return self
        def __exit__(self, *_exc):
            return None
        def read(self, _size):
            return package

    def download(req, *, timeout):
        downloads.append(req)
        return Response()

    monkeypatch.setattr(mcc_instance_operations, "open_enrolled_request", download)
    publisher = Ed25519PrivateKey.generate()
    control = Path(config.state_db_path).parent
    control.mkdir()
    (control / "scenario-publisher.pub").write_text(publisher.public_key().public_bytes_raw().hex())

    assert scenario_sync.apply_sync(config, offer)["reason"] == "scenario_sync_publisher_untrusted"
    unsigned_bytes = b"mcd-scenario-publication-v1\x00" + scenario_sync._canonical(offer)
    signed = {**offer, "publisher_signature": publisher.sign(unsigned_bytes).hex()}
    assert scenario_sync.apply_sync(config, {**signed, "family": "ubuntu"})["reason"] == "scenario_sync_publisher_untrusted"
    attacker = Ed25519PrivateKey.generate()
    forged = {**offer, "publisher_signature": attacker.sign(unsigned_bytes).hex()}
    assert scenario_sync.apply_sync(config, forged)["reason"] == "scenario_sync_publisher_untrusted"
    assert downloads == []

    assert scenario_sync.apply_sync(config, signed)["status"] == "activated"
    assert len(downloads) == 1
    headers = {key.lower(): value for key, value in downloads[0].header_items()}
    assert headers["x-mcd-enrollment-token"] == enrolled["token"]
    assert headers["x-mcd-enrolled-host"] == enrolled["host_name"]
    assert "authorization" not in headers
    assert scenario_sync.apply_sync(config, signed)["status"] == "already_current"
    assert scenario_sync.local_scenario(config, "mautic-upgrade")["version"] == "7.2.3"


def test_registered_state_scenario_sync_uses_scoped_credentials_and_preserves_unmentioned_rows(tmp_path, monkeypatch):
    from io import BytesIO

    cfg = _config(tmp_path)
    root = scenario_sync.runtime_root(cfg)
    old = _payload(b"unrelated installed runtime")
    old_row = old["scenarios"][0]
    existing = scenario_sync._package_path(root, old_row)
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"unrelated installed runtime")
    prior = scenario_sync._manifest_projection(family="debian", rows=[old_row])
    (root / "manifest.json").write_text(json.dumps({**prior, "manifest_sha256": old["manifest_sha256"]}))

    registration = {"sequence": 7, "generation": 2, "host_uid": "fixture-host", "agent_id": "fixture-agent",
                    "mcc_origin": "https://mcc.example", "catalog_credential": "fixture-catalog"}
    monkeypatch.setattr("mcd_agent.api.registration_for_state", lambda *_args, **_kw: registration)
    Path(cfg.state_db_path).parent.mkdir(parents=True, exist_ok=True)
    pin = lambda byte_string: {"sha256": hashlib.sha256(byte_string).hexdigest(), "size": len(byte_string)}
    artifact = b"#!/bin/sh\nexit 0\n"
    scenario_name = scenario_sync.MIGRATION_SCENARIO
    file_name = f"{scenario_name}-1.0.12.sh"
    base = f"https://mcc.example/api/v1/agent/scenarios/debian/{scenario_name}/1.0.12"
    item = {"path": "scenarios/migration-os.sh", **pin(artifact)}
    catalog = json.dumps({
        "schema": "mcc-standalone-scenario-manifest-v1", "scenario_id": scenario_name,
        "publication": {"status": "published"}, "files": [item],
        "entrypoint": {**item, "executable": True},
    }).encode()
    row = {"id": scenario_name, "version": "1.0.12", "entrypoint": file_name, "dependencies": [],
           "package": {"file": file_name, **pin(artifact)}, "download_url": base + "/artifact",
           "execution_contract": "standalone-cli-v1", "scenario_catalog_integrity": pin(catalog),
           "scenario_catalog": base + "/catalog/standalone-manifest.json"}
    rows = scenario_sync._runtime_rows({"scenarios": [row]})
    projection = scenario_sync._manifest_projection(family="debian", rows=rows)
    offer = {**old, "scenarios": [row], "manifest_sha256":
             "sha256:" + hashlib.sha256(scenario_sync._canonical(projection)).hexdigest()}
    calls = []

    def download(req, *, timeout):
        assert req.get_header("Authorization") == "Bearer fixture-catalog"
        assert req.get_header("X-mcd-enrollment-token") is None
        calls.append(req.full_url)
        return BytesIO({row["download_url"]: artifact, row["scenario_catalog"]: catalog}[req.full_url])

    monkeypatch.setattr("mcd_agent.mcc_instance_operations.open_enrolled_request", download)
    assert scenario_sync.accept_registered_reply(cfg, registration, {"sequence": 6, "scenario_sync": offer}) is None
    assert calls == []
    reply = {"sequence": 7, "scenario_sync": offer}
    accepted = scenario_sync.accept_registered_reply(cfg, registration, reply)
    assert accepted["status"] == "activated"
    assert len(calls) == 2  # The identical standalone executable reuses the already pinned package.
    assert scenario_sync.read_runtime(cfg)["publication_manifest_sha256"] == offer["manifest_sha256"]
    assert existing.read_bytes() == b"unrelated installed runtime"
    assert scenario_sync.local_scenario(cfg, scenario_name)["version"] == "1.0.12"
    assert scenario_sync.accept_registered_reply(cfg, registration, reply)["status"] == "already_current"
    assert len(calls) == 2
