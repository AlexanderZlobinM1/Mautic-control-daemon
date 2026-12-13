import importlib.util
import sys

import pytest
from mcd_agent import cli


@pytest.mark.parametrize("command", ["mautic-patch-plan", "mautic-patch-backup-authorize",
    "mautic-target-patch-verify", "mautic-target-patch-verification-capability"])
def test_retired_builtin_plan_transports_are_rejected_before_dispatch(monkeypatch, command):
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **k: pytest.fail("retired command must not fetch"))
    with pytest.raises(SystemExit) as error:
        cli._build_parser().parse_args([command, "--plan-file", "/not-read"])
    assert error.value.code == 2


def test_retired_online_collector_modules_are_not_runtime_dependencies():
    for module in ("mautic_target_patch_collector", "mautic_target_verification_authorization",
                   "mautic_target_verification_capability"):
        assert importlib.util.find_spec("mcd_agent." + module) is None
