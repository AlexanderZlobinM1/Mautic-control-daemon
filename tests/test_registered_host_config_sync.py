import hashlib
from pathlib import Path
from unittest.mock import patch

from mcd_agent import registered_host_config_sync as sync
from mcd_agent.config import _load_config_inner


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def fixture(tmp_path):
    path = tmp_path / "mcd.toml"
    initial = f'[mcc]\nagent_id="agent"\nurl="https://old.example"\n[runtime]\nstate_db_path="{tmp_path}/state.db"\n'
    path.write_text(initial)
    cfg = _load_config_inner(str(path))
    registration = {"sequence": 4, "generation": 2, "registration_id": "test-reg",
                    "agent_id": "agent", "host_uid": "host", "mcc_origin": "https://controller.example"}
    return path, initial, cfg, registration


def response(sent, registration, status, *, candidate=None):
    seen = sent["observed_sha256"]
    return {"sequence": registration["sequence"], "host_config_sync": {
        "schema": sync.SCHEMA, "kind": sent["kind"], "status": status, "observed_sha256": seen,
        "desired_sha256": digest(candidate) if candidate is not None else seen,
        **({"toml": candidate} if candidate is not None else {}),
    }}


def test_local_upload_is_requested_and_generation_bound(tmp_path):
    path, initial, cfg, registration = fixture(tmp_path)
    sent = sync.prepare(cfg, registration)
    assert sent["observed_sha256"] == digest(initial) and "toml" not in sent
    with patch("mcd_agent.api.registration_for_state", return_value=registration):
        sync.accept(cfg, registration, sent, response(sent, registration, "request_upload"))
        sent = sync.prepare(cfg, registration)
        assert sent["toml"] == initial
        sync.accept(cfg, registration, sent, response(sent, registration, "accept_local"))
    assert sync.prepare(cfg, registration)["base_sha256"] == digest(initial)
    assert "toml" not in sync.prepare(cfg, registration)
    assert sync.prepare(cfg, {**registration, "generation": 3})["base_sha256"] is None
    assert path.read_text() == initial


def test_remote_change_reloads_toml_and_stale_reply_preserves_local_edit(tmp_path):
    path, initial, cfg, registration = fixture(tmp_path)
    sent = sync.prepare(cfg, registration)
    candidate = initial.replace("https://old.example", "https://new.example") + "# preserved\n"
    reply = response(sent, registration, "apply", candidate=candidate)
    path.chmod(0o640)
    with patch("mcd_agent.api.registration_for_state", return_value=registration):
        sync.accept(cfg, registration, sent, reply)
        assert path.read_text() == candidate
        assert path.stat().st_mode & 0o777 == 0o640
        assert _load_config_inner(str(path)).mcc_url == "https://new.example"
        path.write_text(candidate + "# local edit\n")
        sync.accept(cfg, registration, sent, reply)
    assert path.read_text() == candidate + "# local edit\n"


def test_invalid_or_secret_redirect_cannot_replace_document(tmp_path):
    path, initial, cfg, registration = fixture(tmp_path)
    sent = sync.prepare(cfg, registration)
    candidates = ("invalid TOML", initial.replace("[runtime]", 'token="secret"\n[runtime]'),
                  initial + '\n[include]\nfiles=["foreign.toml"]\n')
    with patch("mcd_agent.api.registration_for_state", return_value=registration):
        for candidate in candidates:
            sync.accept(cfg, registration, sent, response(sent, registration, "apply", candidate=candidate))
            assert path.read_text() == initial


def test_split_config_keeps_entrypoint_and_other_includes(tmp_path):
    root, initial, _, registration = fixture(tmp_path)
    generated = tmp_path / "mcd.generated.toml"
    local = tmp_path / "mcd.local.toml"
    generated.write_text(initial)
    root.write_text('# MCD_CONFIG_ENTRYPOINT v1\n[include]\nfiles=["mcd.generated.toml","mcd.local.toml"]\n')
    entrypoint = root.read_bytes()
    local.write_text('# operator\n[mcc]\nurl = "https://local.example"\n')
    cfg = _load_config_inner(str(root))
    sent = sync.prepare(cfg, registration)
    assert sent["kind"] == "local_override"
    candidate = '# operator\n[mcc]\nurl = "https://new.example"\n'
    with patch("mcd_agent.api.registration_for_state", return_value=registration):
        sync.accept(cfg, registration, sent, response(sent, registration, "apply", candidate=candidate))
    assert local.read_text() == candidate
    assert root.read_bytes() == entrypoint and generated.read_text() == initial


def test_local_legacy_url_edit_cannot_redirect_token_after_opt_in(tmp_path):
    path, initial, cfg, registration = fixture(tmp_path)
    initial = initial.replace("https://old.example", registration["mcc_origin"]).replace(
        "[runtime]", 'token="fixture-token"\n[runtime]')
    path.write_text(initial)
    sent = sync.prepare(cfg, registration)
    with patch("mcd_agent.api.registration_for_state", return_value=registration):
        sync.accept(cfg, registration, sent, response(sent, registration, "in_sync"))
        assert _load_config_inner(str(path)).mcc_token == "fixture-token"
        path.write_text(initial.replace(registration["mcc_origin"], "https://other.example"))
        loaded = _load_config_inner(str(path))
        assert loaded.mcc_url == "https://other.example"
        assert loaded.mcc_token is None
