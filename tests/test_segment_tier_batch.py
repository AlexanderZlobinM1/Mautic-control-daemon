from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from mcd_agent import daemon
from mcd_agent import segment_admission as admission


def large_cycle():
    ids = list(range(1, 2875))
    baseline = {str(sid): {"modified_ts": 100, "built_ts": 90} for sid in ids}
    return dict(items=ids, important_items=ids[:1593], remaining_items=ids[1593:],
                baseline=baseline, applied_state=baseline, cycle_baseline=baseline,
                observed_snapshot=baseline, cycle_id="large", status="active")


def test_large_m6_chain_normalizes_cycle_once_and_keeps_required_ancestor():
    cycle = large_cycle()
    before = deepcopy(cycle)
    context = {"mautic_major": 6, "parents_by_child": {"1594": [1]},
               "children_by_parent": {"1": [1594]}}
    store = SimpleNamespace(get_runtime_sync=lambda key: context if key.startswith("segment_dispatch_context:") else cycle)
    with patch.object(admission, "normalize_state", wraps=admission.normalize_state) as normalize:
        chain = daemon._segment_chain_from_dispatch_context(store, "/sandbox/large", cycle["items"], 1594)
    assert normalize.call_count == 1
    assert chain == [1, 1594]
    assert cycle == before
    with patch.object(admission, "normalize_state", wraps=admission.normalize_state) as normalize:
        assert daemon._segment_chain_from_dispatch_context(store, "/sandbox/large", cycle["items"], 1) == [1]
    assert normalize.call_count == 1


@pytest.mark.parametrize("cycle", [
    None, {"items": [1, 2], "follow_up": [3]},
    {"items": [1, 2, 2, -1, "bad"], "follow_up": [2, 3],
     "important_items": [2, 99], "remaining_items": [1, 2, 3]},
    {"items": [1, 2], "important_items": [], "remaining_items": []},
    {"items": [1, 2], "important_items": [1], "remaining_items": [2],
     "claimed": [1], "running": [1], "done": [2], "status": "terminal"},
])
def test_batch_tiers_preserve_scalar_semantics_and_do_not_mutate(cycle):
    before = deepcopy(cycle)
    state = admission.normalize_state(cycle)
    def original(sid):
        try: sid = int(sid)
        except (TypeError, ValueError): return None
        if sid in set(admission.normalize_ids(state["important_items"])): return "important"
        if sid in set(admission.normalize_ids(state["remaining_items"])): return "remaining"
        if sid in set(admission.normalize_ids(state["items"])) | set(admission.normalize_ids(state["follow_up"])): return "important"
    result = admission.cycle_item_tiers(cycle)
    for sid in [0, 1, 2, 3, 99, "2", "bad", None]:
        assert admission.cycle_item_tier(cycle, sid) == original(sid)
        if isinstance(sid, int): assert result.get(sid) == original(sid)
    assert cycle == before


def test_tier_projection_is_fresh_after_cycle_change_and_restart():
    cycle = {"items": [1, 2], "important_items": [1], "remaining_items": [2]}
    assert admission.cycle_item_tiers(cycle) == {1: "important", 2: "remaining"}
    cycle.update(important_items=[2], remaining_items=[1])
    assert admission.cycle_item_tiers(deepcopy(cycle)) == {1: "remaining", 2: "important"}
