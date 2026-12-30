import hashlib

import pytest

from cycle import LOCAL_SCHEMA, MCC_SCHEMA, SyncError, publish_bootstrap, reconcile_receiver, synchronize

TEMPLATE = "082ef25d-c777-4140-a9b5-d989765b48bb"
SNAPSHOT = '{"role":"Отчёты"}'
TARGET = hashlib.sha256(SNAPSHOT.encode()).hexdigest()
CURRENT = "1" * 64
BINDING = "2" * 64
BOOTSTRAP = '{"roles":[]}'
ATTACHMENT = hashlib.sha256(BOOTSTRAP.encode()).hexdigest()


def _mcc(status, **extra):
    return {"schema": MCC_SCHEMA, "status": status, "template_id": TEMPLATE, "sha256": TARGET,
            "interval_seconds": 3600, **extra}


def _local(**extra):
    return {"schema": LOCAL_SCHEMA, "status": "ok", **extra}


def test_master_publishes_only_changed_exact_bytes():
    local_requests = []
    mcc_requests = []

    def local(value):
        local_requests.append(value)
        if value["action"] == "describe":
            return _local(mode="master", sha256=TARGET, binding_sha256=BINDING)
        return _local(sha256=TARGET, snapshot=SNAPSHOT)

    def mcc(value):
        mcc_requests.append(value)
        if value["action"] == "inspect":
            return {**_mcc("waiting_for_snapshot"), "sha256": None}
        return _mcc("in_sync")

    assert synchronize(local, mcc) == "in_sync"
    assert [value["action"] for value in local_requests] == ["describe", "export"]
    assert mcc_requests[1] == {"schema": MCC_SCHEMA, "type": "advanced-permissions", "action": "publish",
                               "template_id": TEMPLATE, "base_sha256": None, "snapshot": SNAPSHOT, "sha256": TARGET}
    local_requests.clear()
    assert synchronize(local, lambda value: _mcc("in_sync")) == "in_sync"
    assert [value["action"] for value in local_requests] == ["describe"]


@pytest.mark.parametrize("snapshot, success", [(SNAPSHOT, True), (SNAPSHOT + " ", False)])
def test_receiver_checks_digest_and_applies_using_latest_local_compare_and_swap(snapshot, success):
    local_requests = []
    mcc_requests = []

    def local(value):
        local_requests.append(value)
        if value["action"] == "describe":
            return _local(mode="receiver", sha256=CURRENT, binding_sha256=BINDING)
        assert value == {"schema": LOCAL_SCHEMA, "action": "apply", "snapshot": SNAPSHOT,
                         "sha256": TARGET, "local_sha256": CURRENT, "binding_sha256": BINDING}
        return _local(applied_sha256=TARGET)

    def mcc(value):
        mcc_requests.append(value)
        if value["action"] == "fetch":
            return _mcc("changed", snapshot=snapshot)
        return _mcc("changed")

    if success:
        assert synchronize(local, mcc) == "in_sync"
        assert mcc_requests[-1]["applied_sha256"] == TARGET
        assert [value["action"] for value in local_requests] == ["describe", "apply"]
    else:
        with pytest.raises(SyncError, match="synchronization_snapshot_invalid"):
            synchronize(local, mcc)
        assert mcc_requests[-1]["error_code"] == "synchronization_snapshot_invalid"
        assert [value["action"] for value in local_requests] == ["describe"]
    assert [value["action"] for value in mcc_requests] == ["inspect", "fetch", "result"]


def test_registered_assignment_preserves_existing_receiver_apply():
    local_requests = []
    mcc_requests = []

    def local(value):
        local_requests.append(value)
        return (_local(mode="receiver", sha256=CURRENT, binding_sha256=BINDING)
                if value["action"] == "describe" else _local(applied_sha256=TARGET))

    def mcc(value):
        mcc_requests.append(value)
        return _mcc("changed", snapshot=SNAPSHOT)

    assert reconcile_receiver(local, mcc, {"template_id": TEMPLATE, "sha256": TARGET},
                              bootstrap_enabled=False) == "in_sync"
    assert [item["action"] for item in local_requests] == ["describe", "apply"]
    assert [item["action"] for item in mcc_requests] == ["inspect", "fetch", "result"]


@pytest.mark.parametrize("confirmed, stale", [(False, False), (True, False), (True, True)])
def test_bootstrap_requires_confirmation_and_fetches_again_before_apply(confirmed, stale):
    request_id = "c" * 32
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}
    events = []
    fetches = []
    created = False

    def local(value):
        nonlocal created
        action = value["action"]
        events.append(action)
        if action == "describe":
            return _local(mode="receiver", sha256=TARGET if created or not confirmed else CURRENT, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending={"request_id": request_id, **ref} if confirmed else None)
        if action == "bootstrap_apply":
            assert value == {"schema": LOCAL_SCHEMA, "action": action, "request_id": request_id, **ref}
            created = True
            return _local(created=2)
        if value == {"schema": LOCAL_SCHEMA, "action": "bootstrap_offer", **ref}:
            return _local(accepted=False, missing=["snapshot", "bootstrap"])
        assert value == {"schema": LOCAL_SCHEMA, "action": "bootstrap_offer",
                         "snapshot": SNAPSHOT, "bootstrap": BOOTSTRAP, **ref}
        return _local(accepted=True)

    def mcc(value):
        action = value["action"]
        events.append(action)
        if action == "bootstrap_fetch":
            assert value == {"schema": MCC_SCHEMA, "type": "advanced-permissions", "action": action, **ref,
                             "include_snapshot": not fetches, "include_bootstrap": not fetches}
            fetches.append(value)
            if stale and len(fetches) == 2:
                return _mcc("changed", bootstrap_sha256="0" * 64)
            content = {"snapshot": SNAPSHOT, "bootstrap": BOOTSTRAP} if len(fetches) == 1 else {}
            return _mcc("changed", bootstrap_sha256=ATTACHMENT, **content)
        return _mcc("in_sync")

    if stale:
        with pytest.raises(SyncError, match="synchronization_assignment_changed"):
            reconcile_receiver(local, mcc, ref, bootstrap_enabled=True)
    else:
        assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "in_sync"
    assert events.count("bootstrap_fetch") == (2 if confirmed else 1)
    assert events.count("bootstrap_apply") == int(confirmed and not stale)
    if confirmed and not stale:
        assert events[-4:] == ["bootstrap_fetch", "bootstrap_apply", "describe", "result"]


@pytest.mark.parametrize("bootstrap_enabled", [False, True])
def test_matching_snapshot_and_offer_skip_the_network(bootstrap_enabled):
    ref = {"template_id": TEMPLATE, "sha256": TARGET}
    actions = []

    def local(value):
        action = value["action"]
        actions.append(action)
        if action == "describe":
            return _local(mode="receiver", sha256=TARGET, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending=None)
        assert value == {"schema": LOCAL_SCHEMA, "action": "bootstrap_offer", **ref,
                         "bootstrap_sha256": ATTACHMENT}
        return _local(accepted=True)

    def mcc(value):
        pytest.fail(f"Unexpected MCC request: {value['action']}")

    assert reconcile_receiver(local, mcc, {**ref, "bootstrap_sha256": ATTACHMENT},
                              bootstrap_enabled=bootstrap_enabled) == "in_sync"
    assert actions == (["describe", "bootstrap_offer", "bootstrap_pending"] if bootstrap_enabled else ["describe"])


def test_changed_attachment_requests_only_attachment_when_local_snapshot_matches():
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}
    calls = []

    def local(value):
        action = value["action"]
        if action == "describe":
            return _local(mode="receiver", sha256=TARGET, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending=None)
        assert action == "bootstrap_offer" and "snapshot" not in value
        return _local(accepted=True) if "bootstrap" in value else _local(accepted=False, missing=["bootstrap"])

    def mcc(value):
        calls.append(value)
        assert value["action"] == "bootstrap_fetch"
        assert (value["include_snapshot"], value["include_bootstrap"]) == (False, True)
        return _mcc("changed", bootstrap_sha256=ATTACHMENT, bootstrap=BOOTSTRAP)

    assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "in_sync"
    assert len(calls) == 1


def test_confirmed_warm_offer_rechecks_both_pins_without_downloading():
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}
    request_id = "c" * 32
    applied = False
    calls = []

    def local(value):
        nonlocal applied
        action = value["action"]
        if action == "describe":
            return _local(mode="receiver", sha256=TARGET if applied else CURRENT, binding_sha256=BINDING)
        if action == "bootstrap_offer":
            assert "snapshot" not in value and "bootstrap" not in value
            return _local(accepted=True)
        if action == "bootstrap_pending":
            return _local(pending={"request_id": request_id, **ref})
        assert action == "bootstrap_apply" and calls == ["bootstrap_fetch"]
        applied = True
        return _local(created=1)

    def mcc(value):
        calls.append(value["action"])
        if value["action"] == "bootstrap_fetch":
            assert value == {"schema": MCC_SCHEMA, "type": "advanced-permissions", "action": "bootstrap_fetch", **ref,
                             "include_snapshot": False, "include_bootstrap": False}
            return _mcc("changed", bootstrap_sha256=ATTACHMENT)
        assert value["action"] == "result" and value["applied_sha256"] == TARGET
        return _mcc("in_sync")

    assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "in_sync"
    assert applied and calls == ["bootstrap_fetch", "result"]


def test_bootstrap_snapshot_is_reused_for_ordinary_apply_in_the_same_exchange():
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}
    calls = []

    def local(value):
        action = value["action"]
        if action == "describe":
            return _local(mode="receiver", sha256=CURRENT, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending=None)
        if action == "apply":
            assert value["snapshot"] == SNAPSHOT and value["binding_sha256"] == BINDING
            return _local(applied_sha256=TARGET)
        assert action == "bootstrap_offer" and "bootstrap" not in value
        return _local(accepted=True) if "snapshot" in value else _local(accepted=False, missing=["snapshot"])

    def mcc(value):
        calls.append(value["action"])
        if value["action"] == "bootstrap_fetch":
            assert (value["include_snapshot"], value["include_bootstrap"]) == (True, False)
            return _mcc("changed", bootstrap_sha256=ATTACHMENT, snapshot=SNAPSHOT)
        return _mcc("changed")

    assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "in_sync"
    assert calls == ["bootstrap_fetch", "inspect", "result"]


def test_ordinary_apply_uses_the_accepted_offer_when_local_roles_still_differ():
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}
    calls = []

    def local(value):
        action = value["action"]
        if action == "describe":
            return _local(mode="receiver", sha256=CURRENT, binding_sha256=BINDING)
        if action == "bootstrap_offer":
            return _local(accepted=True)
        if action == "bootstrap_pending":
            return _local(pending=None)
        assert value == {"schema": LOCAL_SCHEMA, "action": "apply", **ref,
                         "local_sha256": CURRENT, "binding_sha256": BINDING}
        return {"schema": LOCAL_SCHEMA, "status": "error", "error_code": "binding_keys_mismatch"}

    def mcc(value):
        calls.append(value["action"])
        assert value["action"] == "inspect"
        return _mcc("changed")

    assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "awaiting_confirmation"
    assert calls == ["inspect"]


def test_master_adds_attachment_to_committed_snapshot_only():
    events = []

    def local(value):
        events.append(value["action"])
        return _local(sha256=TARGET, bootstrap_sha256=ATTACHMENT, bootstrap=BOOTSTRAP)

    def mcc(value):
        events.append(value["action"])
        if value["action"] == "bootstrap_publish":
            assert value["sha256"] == TARGET and value["bootstrap"] == BOOTSTRAP
        return _mcc("in_sync", bootstrap_sha256=ATTACHMENT)

    assert publish_bootstrap(local, mcc, TARGET) == "in_sync"
    assert events == ["bootstrap_export", "inspect", "bootstrap_publish"]


def test_bootstrap_preserves_linked_role_matrices_in_creation_cycle():
    ref = {"template_id": TEMPLATE, "sha256": TARGET, "bootstrap_sha256": ATTACHMENT}

    def local(value):
        action = value["action"]
        if action == "describe":
            return _local(mode="receiver", sha256=CURRENT, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending={"request_id": "c" * 32, **ref})
        if action == "bootstrap_apply":
            return _local(created=1)
        assert action == "bootstrap_offer"
        return _local(accepted=True)

    def mcc(value):
        assert value["action"] in {"bootstrap_fetch", "inspect"}
        return _mcc("changed", bootstrap_sha256=ATTACHMENT, snapshot=SNAPSHOT, bootstrap=BOOTSTRAP)

    assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "bootstrap_completed"
