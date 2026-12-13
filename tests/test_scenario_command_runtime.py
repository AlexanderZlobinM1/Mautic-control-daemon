from __future__ import annotations

from pathlib import Path

from mcd_agent import scenario_command_runtime as runtime


def _candidate(target: str, source: str = "7.2.2") -> dict[str, object]:
    evidence = {
        "source_version": source,
        "target_version": target,
    }
    return {
        "target_version": target,
        "status": "eligible",
        "scenario": {"status": "published", **evidence},
        "matrix": {"status": "compatible", **evidence},
        "asset": {"status": "published", **evidence},
        "preflight": {"status": "ready", **evidence},
    }


def test_target_selection_is_data_driven_and_forward_only() -> None:
    transition = {"eligible_targets": [_candidate("7.2.3"), _candidate("7.3.0")]}
    assert runtime._resolve_target({}, transition, "7.2.2", "composer", "") == "7.3.0"
    assert runtime._resolve_target({}, transition, "7.2.2", "composer", "7.3.0") == "7.3.0"
    assert runtime._resolve_target({}, transition, "7.2.2", "composer", "7.2.2") is None


def test_missing_eligibility_is_checked_before_materialization(monkeypatch) -> None:
    called = False

    def fail(_record):
        nonlocal called
        called = True
        raise AssertionError("materialize must not run")

    monkeypatch.setattr(runtime, "_materialize", fail)
    assert runtime._resolve_target({}, {}, "7.2.2", "composer", "") is None
    assert called is False


def test_runner_failure_keeps_bounded_terminal_receipt(monkeypatch) -> None:
    class FakeRunner:
        def run_typed_cli(self, **_kwargs):
            from mcd_agent.commercial_self_hosted import RunnerExecutionError

            raise RunnerExecutionError(
                "scenario_failed",
                result={"schema": "mcd-self-hosted-terminal-receipt-v2", "status": "failed", "error_code": "cache_clear_failed"},
                evidence={"admission_stage": "typed_receipt_result"},
            )

    class Rules:
        pass

    monkeypatch.setattr(runtime, "bind_context", lambda *_args, **_kwargs: {
        "application_root": "/tmp",
        "source_version": "7.2.2",
        "target_version": "7.2.3",
        "patch_catalog": "/tmp/patch.json",
        "run_as_user": "www-data",
        "php_bin": "/usr/bin/php",
        "health_url": "https://example.test",
    })
    monkeypatch.setattr(runtime, "translate_argv", lambda *_args, **_kwargs: ["/tmp/scenario.sh"])
    try:
        runtime.launch(rules={"receipt": {"schema": "mcd-self-hosted-terminal-receipt-v2"}}, entrypoint=Path("/tmp/scenario.sh"), command_inputs={}, providers={}, runner=FakeRunner(), cwd="/tmp")
    except Exception as exc:
        from mcd_agent.commercial_self_hosted import RunnerExecutionError

        assert isinstance(exc, RunnerExecutionError)
        assert exc.result["error_code"] == "cache_clear_failed"
    else:
        raise AssertionError("runner failure was swallowed before execute() could preserve it")


def test_oversized_success_receipt_is_rejected_with_its_actual_runner_evidence(monkeypatch, tmp_path):
    import sys
    from mcd_agent.commercial_self_hosted import ExternalProcessPolicy
    argv = [str(Path(sys.executable).resolve()), "-c",
            'import json; print(json.dumps({"schema":"mcd-self-hosted-terminal-receipt-v2",'
            '"status":"succeeded","records":[{"id":str(i),"notes":"x"*1024} for i in range(40)]}))']
    monkeypatch.setattr(runtime, "bind_context", lambda *_args, **kwargs: {})
    monkeypatch.setattr(runtime, "translate_argv", lambda *_args, **kwargs: argv)
    result = runtime.launch(rules={"receipt": {"schema": "mcd-self-hosted-terminal-receipt-v2"}},
        entrypoint=Path(argv[0]), command_inputs={}, providers={},
        runner=ExternalProcessPolicy([], timeout_sec=10), cwd=str(tmp_path))
    assert result["status"] == "failed" and result["reason"] == "scenario_terminal_receipt_bounded"
    assert result.get("terminal_receipt") is None
    evidence = result["runner_evidence"]
    assert evidence["exit_code"] == 0 and evidence["stdout_bytes"] > 16 * 1024
    assert evidence["stdout_truncated"] is False and evidence["timed_out"] is False
    assert result["runner"]["runner"] == {"status": "completed", "evidence": "bounded"}


def test_execution_preserves_a_returned_launcher_failure_reason_and_evidence(monkeypatch, tmp_path):
    import json
    import tempfile
    from types import SimpleNamespace
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({}))
    stage = tempfile.TemporaryDirectory(dir=tmp_path)
    record = {"catalog_path": str(catalog), "scenario_id": "fixture", "scenario_revision": "1.0.0",
              "rules": {"context": {"bindings": {}}, "module": {"id": "fixture"}}}
    monkeypatch.setattr(runtime, "_materialize", lambda row: (stage, {"manifest": {}}, Path(stage.name)/"fixture", None, None, None))
    failure = {"status": "failed", "reason": "scenario_terminal_receipt_bounded",
               "runner": {"status": "succeeded", "runner": {"status": "completed", "evidence": "bounded"}},
               "runner_evidence": {"exit_code": 0, "stdout_bytes": 42116, "timed_out": False}}
    monkeypatch.setattr(runtime, "launch", lambda **kwargs: failure)
    result = runtime._execute_record(record, {"instance_uid": "selected", "run_id": "original-job"}, {},
        SimpleNamespace(config_file_path=str(tmp_path / "config.toml"), command_timeout_sec=1800))
    assert result["status"] == "failed" and result["reason"] == failure["reason"]
    assert result["runner"] == failure["runner"] and result["runner_evidence"] == failure["runner_evidence"]
    assert result["terminal_receipt"] is None
