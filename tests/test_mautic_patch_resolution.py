"""Internal executor validation after retirement of the remote plan transport."""
from copy import deepcopy

import pytest

from mcd_agent import mautic_patch_resolution as contract
from mcd_agent.mautic_patch_plan_v3 import PatchPlanV3Error, _validate_plan
from test_mautic_patch_plan_v3 import _plan


def test_packaged_contract_minimum_is_not_an_exact_agent_version(monkeypatch):
    minimum = contract._contract()["minimum_agent_version"]
    major, minor, patch = (int(value) for value in minimum.split("."))
    monkeypatch.setattr(contract, "__version__", f"{major}.{minor}.{patch + 1}")
    assert contract._contract()["minimum_agent_version"] == minimum
    monkeypatch.setattr(contract, "__version__", "0.0.0")
    with pytest.raises(contract.MauticPatchResolutionError, match="version_mismatch"):
        contract._contract()


def test_unknown_record_fields_and_corrupt_payload_still_fail_closed():
    plan = _plan()
    plan["patches"][0]["unknown_recipe"] = "forbidden"
    with pytest.raises(PatchPlanV3Error, match="patch_record_fields_invalid"):
        _validate_plan(plan)
    plan = _plan()
    plan["payloads"][0]["sha256"] = "0" * 64
    with pytest.raises(PatchPlanV3Error, match="patch_payload_sha256_mismatch"):
        _validate_plan(plan)


@pytest.mark.parametrize("phase", ["post_source_install", "before_background_imports",
    "before_campaign_trigger", "before_campaign_execution", "before_asset_generation",
    "preflight_frontend_assets", "before_doctrine_migrations", "before_cache_warmup"])
def test_internal_upgrade_executor_admits_actual_declared_lifecycle_phase(phase):
    plan = _plan()
    plan.update(source_version="7.2.3", target_version="7.2.4", trigger="upgrade_lifecycle", phase=phase)
    plan["patches"][0].update(triggers=["upgrade_lifecycle"], phases=[phase])
    assert len(_validate_plan(plan)) == 64


def test_remote_plan_and_evidence_transport_is_not_an_alternate_executor():
    assert not hasattr(contract, "resolve_plan")
    assert not hasattr(contract, "report_evidence")
    assert not hasattr(contract, "read_plan_file")
    from mcd_agent.cli import _build_parser
    with pytest.raises(SystemExit):
        _build_parser().parse_args(["mautic-patch-plan", "apply", "--plan-json", "{}"])
