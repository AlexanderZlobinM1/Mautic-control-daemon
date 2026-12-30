import hashlib

import pytest

from cycle import LOCAL_SCHEMA, MCC_SCHEMA, SyncError, synchronize

TEMPLATE = "082ef25d-c777-4140-a9b5-d989765b48bb"
SNAPSHOT = '{"role":"Отчёты"}'
TARGET = hashlib.sha256(SNAPSHOT.encode()).hexdigest()
CURRENT = "1" * 64
BINDING = "2" * 64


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
