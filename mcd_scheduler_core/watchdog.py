"""Progress leases and confirmation windows for supervised work."""

from collections.abc import Mapping, MutableMapping
from typing import Literal


def observe_progress(
    state: MutableMapping[str, object], measurements: Mapping[str, object], *,
    now: float, started_at: float, active: bool = False, first_sample_renews: bool = True,
    fingerprint_key: str = "progress_fingerprint", recheck_key: str = "stall_observed_at",
) -> float:
    """Refresh a lease using measured motion or independent active work."""
    if measurements:
        previous = state.get(fingerprint_key)
        fingerprint = repr(sorted(measurements.items()))
        state[fingerprint_key] = fingerprint
        active = active or (fingerprint != previous and (previous is not None or first_sample_renews))
    if active:
        state["last_progress_at"] = float(now)
        state.pop(recheck_key, None)
    else:
        state.setdefault("last_progress_at", float(started_at or now))
    return float(state.get("last_progress_at") or started_at or now)


def confirm_stall(
    state: MutableMapping[str, object], *, now: float, grace: float, key: str = "stall_observed_at",
) -> Literal["observed", "waiting", "confirmed"]:
    """Require a subsequent observation after the configured grace window."""
    observed_at = state.get(key)
    if observed_at is None:
        state[key] = float(now)
        return "observed"
    return "waiting" if now - float(observed_at) <= grace else "confirmed"
