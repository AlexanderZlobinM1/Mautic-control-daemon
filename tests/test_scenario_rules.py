from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mcd_agent.scenario_rules import (
    ScenarioRulesError,
    command_identity,
    load_rules_file,
    translate_argv,
    validate_rules,
)


def _rules() -> dict[str, object]:
    return {
        "schema": "mcd-command-rules-v1",
        "contract_version": "1.0",
        "module": {"id": "sample-scenario", "capability": "apply", "identity_source": "rules"},
        "command": {
            "tokens": ["sample", "apply"],
            "argument_policy": "reject_unknown",
            "inputs": {
                "required": [{"name": "instance_uid", "flag": "--instance-uid", "type": "string"}],
                "optional": [{"name": "target", "flag": "--target", "type": "semver"}],
                "forbidden_caller_arguments": ["--root"],
            },
        },
        "context": {
            "schema": "mcd-scenario-executable-context-v1",
            "contract_version": "1.0",
            "providers": [{"id": "selected_instance", "fields": ["instance_uid", "application_root", "source_version", "run_as_user", "php_bin", "health_url"]}],
            "bindings": {
                "instance_uid": "command.inputs.instance_uid",
                "target_version": "command.inputs.target|target_resolver.latest_compatible_target",
                "application_root": "selected_instance.application_root",
                "source_version": "selected_instance.source_version",
                "run_as_user": "selected_instance.run_as_user",
                "php_bin": "selected_instance.php_bin",
                "health_url": "selected_instance.health_url",
            },
        },
        "argv_translation": {
            "executable": {"path": "scenario.sh", "sha256": "a" * 64, "size": 1, "executable": True},
            "required": [
                {"flag": "--root", "type": "path", "from": "context.application_root", "authority": "mcd_context"},
                {"flag": "--source-version", "type": "semver", "from": "context.source_version", "authority": "mcd_context"},
                {"flag": "--target-version", "type": "semver", "from": "context.target_version", "authority": "mcd_context"},
            ],
            "optional": [],
        },
        "receipt": {"schema": "mcd-self-hosted-terminal-receipt-v2", "source": "stdout", "framing": "single-json-line"},
    }


def _context() -> dict[str, str]:
    return {
        "instance_uid": "instance-1",
        "application_root": "/srv/instance",
        "source_version": "7.2.2",
        "target_version": "7.2.3",
        "run_as_user": "www-data",
        "php_bin": "/usr/bin/php",
        "health_url": "https://example.test/s/login",
        "scenario_catalog": "/tmp/scenario.json",
        "patch_catalog": "/tmp/patch.json",
        "zip_artifact_catalog": "/tmp/zip.json",
        "composer_bin": "/usr/bin/composer",
        "run_id": "run-1",
    }


def test_rules_are_verified_and_dynamic_identity_is_catalog_driven():
    rules = validate_rules(_rules())
    assert command_identity(rules) == ("sample", "apply")


def test_rules_translate_typed_context_to_scenario_argv(tmp_path):
    rules = validate_rules(_rules())
    entrypoint = tmp_path / "scenario.sh"
    entrypoint.write_text("#!/bin/sh\n", encoding="utf-8")
    argv = translate_argv(rules, entrypoint=entrypoint, context=_context())
    assert argv[0] == str(entrypoint)
    assert argv[argv.index("--root") + 1] == "/srv/instance"
    assert argv[argv.index("--target-version") + 1] == "7.2.3"
    assert "--instance-uid" not in argv


def test_rules_reject_tampered_or_malformed_sidecar(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(_rules()), encoding="utf-8")
    raw = path.read_bytes()
    with pytest.raises(ScenarioRulesError, match="integrity"):
        load_rules_file(path, expected_sha256=hashlib.sha256(b"tampered").hexdigest(), expected_size=len(raw))
    invalid = _rules()
    invalid["argv_translation"]["required"][0]["authority"] = "caller"
    with pytest.raises(ScenarioRulesError, match="argv_binding"):
        validate_rules(invalid)


def test_missing_required_context_fails_before_launch(tmp_path):
    rules = validate_rules(_rules())
    with pytest.raises(ScenarioRulesError, match="required_context"):
        translate_argv(rules, entrypoint=tmp_path / "scenario.sh", context={})
