"""Internal executor regression, shared by pytest and the release unittest gate."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from mcd_agent import mautic_patch_resolution as contract
from mcd_agent.mautic_patch_plan_v3 import PatchPlanV3Error, _validate_plan


def _plan():
    fixture = Path(__file__).parents[1] / "mcd_agent/contracts/fixtures/mautic-patch-resolution-v1.json"
    return json.loads(fixture.read_text())["resolve_response"]["plan"]


class InternalResolutionContractTests(unittest.TestCase):
    def test_packaged_contract_minimum_is_not_an_exact_agent_version(self):
        minimum = contract._contract()["minimum_agent_version"]
        major, minor, version = (int(value) for value in minimum.split("."))
        with patch.object(contract, "__version__", f"{major}.{minor}.{version + 1}"):
            self.assertEqual(contract._contract()["minimum_agent_version"], minimum)
        with patch.object(contract, "__version__", "0.0.0"):
            with self.assertRaisesRegex(contract.MauticPatchResolutionError, "version_mismatch"):
                contract._contract()

    def test_unknown_record_fields_and_corrupt_payload_still_fail_closed(self):
        plan = _plan()
        plan["patches"][0]["unknown_recipe"] = "forbidden"
        with self.assertRaisesRegex(PatchPlanV3Error, "patch_record_fields_invalid"):
            _validate_plan(plan)
        plan = _plan()
        plan["payloads"][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(PatchPlanV3Error, "patch_payload_sha256_mismatch"):
            _validate_plan(plan)

    def test_internal_upgrade_executor_admits_actual_declared_lifecycle_phase(self):
        for phase in ("post_source_install", "before_background_imports", "before_campaign_trigger",
                      "before_campaign_execution", "before_asset_generation", "preflight_frontend_assets",
                      "before_doctrine_migrations", "before_cache_warmup"):
            with self.subTest(phase=phase):
                plan = _plan()
                plan.update(source_version="7.2.3", target_version="7.2.4", trigger="upgrade_lifecycle", phase=phase)
                plan["patches"][0].update(triggers=["upgrade_lifecycle"], phases=[phase])
                self.assertEqual(len(_validate_plan(plan)), 64)

    def test_remote_plan_and_evidence_transport_is_not_an_alternate_executor(self):
        for name in ("resolve_plan", "report_evidence", "read_plan_file"):
            self.assertFalse(hasattr(contract, name))
        from mcd_agent.cli import _build_parser
        with self.assertRaises(SystemExit):
            _build_parser().parse_args(["mautic-patch-plan", "apply", "--plan-json", "{}"])
