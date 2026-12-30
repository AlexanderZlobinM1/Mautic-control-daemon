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

    def local(value):
        action = value["action"]
        events.append(action)
        if action == "describe":
            return _local(mode="receiver", sha256=TARGET, binding_sha256=BINDING)
        if action == "bootstrap_pending":
            return _local(pending={"request_id": request_id, **ref} if confirmed else None)
        if action == "bootstrap_apply":
            assert value == {"schema": LOCAL_SCHEMA, "action": action, "request_id": request_id, **ref}
            return _local(created=2)
        assert value == {"schema": LOCAL_SCHEMA, "action": "bootstrap_offer",
                         "snapshot": SNAPSHOT, "bootstrap": BOOTSTRAP, **ref}
        return _local(accepted=True)

    def mcc(value):
        action = value["action"]
        events.append(action)
        if action == "bootstrap_fetch":
            assert value == {"schema": MCC_SCHEMA, "type": "advanced-permissions", "action": action, **ref}
            fetches.append(value)
            if stale and len(fetches) == 2:
                return _mcc("changed", bootstrap_sha256="0" * 64, snapshot=SNAPSHOT, bootstrap=BOOTSTRAP)
            return _mcc("changed", bootstrap_sha256=ATTACHMENT, snapshot=SNAPSHOT, bootstrap=BOOTSTRAP)
        return _mcc("in_sync")

    if stale:
        with pytest.raises(SyncError, match="synchronization_assignment_changed"):
            reconcile_receiver(local, mcc, ref, bootstrap_enabled=True)
    else:
        assert reconcile_receiver(local, mcc, ref, bootstrap_enabled=True) == "in_sync"
    assert events.count("bootstrap_fetch") == (2 if confirmed else 1)
    assert events.count("bootstrap_apply") == int(confirmed and not stale)
    if confirmed and not stale:
        assert events[-5:] == ["bootstrap_fetch", "bootstrap_offer", "bootstrap_apply", "describe", "result"]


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
