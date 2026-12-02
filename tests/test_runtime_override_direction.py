from __future__ import annotations

import hashlib
import io
import json
import socket
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch
from urllib.error import HTTPError

from mcd_agent import __version__
import mcd_agent.runtime_overrides as runtime_overrides
from mcd_agent.runtime_overrides import (
    acknowledge_desired_runtime_states,
    acknowledge_runtime_state,
    apply_remote_overrides,
    canonical_profile_from_runtime_response,
    fetch_runtime_overrides,
    instance_desired_states,
    local_runtime_overrides,
    merge_instance_desired_states,
    normalize_segment_special_rings,
    overrides_fingerprint,
    push_runtime_overrides,
    runtime_key_observation,
    _runtime_evidence_value,
    _runtime_observation_chunks,
    desired_profile_from_runtime_response,
)
from mcd_agent.config import (
    load_config,
    persist_profile_authority,
    reapply_profile_authority,
    remove_runtime_values,
)
from mcd_agent import daemon


class RuntimeOverrideDirectionTests(unittest.TestCase):
    def test_local_push_does_not_submit_unregistered_instance_rows(self) -> None:
        desired = {
            "agromanija.sales-snap.com@MauticFarm-01": {"jobs_max_workers": 4},
            "maestro.sales-snap.com@MauticFarm-01": {"jobs_max_workers": 5},
        }
        registered = {
            "agromanija.sales-snap.com@MauticFarm-01": {"revision": 126},
        }
        filtered = daemon._filter_desired_instance_rows_to_registered(desired, registered)
        self.assertEqual(
            filtered,
            {"agromanija.sales-snap.com@MauticFarm-01": {"jobs_max_workers": 4}},
        )

    def test_runtime_override_timeout_is_reported_as_retryable_error(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="fixture-token")
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "host-1",
            "configured_host_name": "MauticFarm-02",
        }
        with patch.object(runtime_overrides, "resolve_agent_identity", return_value=identity), patch.object(
            runtime_overrides, "_post_json", side_effect=socket.timeout("timed out")
        ):
            result = push_runtime_overrides(
                cfg,
                {"import_stall_timeout_sec": 900},
                target="desired",
            )
        self.assertEqual(result, {"status": "error", "reason": "timed out"})

    def test_runtime_override_http_409_is_reported_as_conflict(self) -> None:
        cfg = SimpleNamespace(
            mcc_url="https://mcc.example",
            mcc_token="fixture-token",
            mcc_host_name="MauticFarm-02",
            agent_id="",
        )
        with patch.object(
            runtime_overrides,
            "_post_json",
            side_effect=HTTPError(
                "https://mcc.example/api/v1/agent/runtime-overrides",
                409,
                "conflict",
                {},
                io.BytesIO(b'{"status":"conflict","code":"desired_revision_conflict"}'),
            ),
        ):
            result = push_runtime_overrides(
                cfg,
                {"import_stall_timeout_sec": 900},
                target="desired",
            )

        self.assertEqual(result, {"status": "conflict", "reason": "http_409"})

    def test_runtime_poll_and_local_push_advertise_installed_and_running_versions(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="fixture-token")
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "host-1",
            "configured_host_name": "MauticFarm-02",
        }
        versions = {
            "agent_version": "1.6.56",
            "agent_running_version": "1.6.56",
            "agent_installed_version": "1.6.56",
        }
        with patch.object(runtime_overrides, "resolve_agent_identity", return_value=identity), patch.object(
            runtime_overrides, "agent_version_payload", return_value=versions
        ), patch.object(runtime_overrides, "_post_json", return_value={"status": "ok"}) as post:
            fetch_runtime_overrides(cfg, instance_uids=[])
            push_runtime_overrides(cfg, {"import_stall_timeout_sec": 900}, target="desired")

        fetch_payload = post.call_args_list[0].args[1]
        push_payload = post.call_args_list[1].args[1]
        for payload in (fetch_payload, push_payload):
            self.assertEqual(payload["agent_version"], "1.6.56")
            self.assertEqual(payload["agent_running_version"], "1.6.56")
            self.assertEqual(payload["agent_installed_version"], "1.6.56")

    def test_179_key_runtime_observation_is_deterministically_chunked(self) -> None:
        keys = {f"runtime_key_{index}": index for index in range(179)}
        observation = {
            "schema": "mcd-runtime-key-observation-v1",
            "profile": "custom",
            "keys": {
                key: {
                    "status": "unchanged",
                    "desired": value,
                    "effective": value,
                    "source": "mcc",
                    "revision": 94,
                    "reason": "already_effective",
                }
                for key, value in keys.items()
            },
            "effective_runtime": keys,
        }
        batch_id = "a" * 64
        chunks = _runtime_observation_chunks(observation, batch_id=batch_id)
        self.assertGreater(len(chunks), 1)
        self.assertEqual([chunk["part"] for chunk in chunks], list(range(len(chunks))))
        self.assertTrue(all(chunk["total"] == len(chunks) for chunk in chunks))
        self.assertEqual(
            set().union(*(set(chunk["runtime"]["keys"]) for chunk in chunks)),
            set(keys),
        )
        for chunk in chunks:
            encoded = json.dumps({"runtime_chunk": chunk}, separators=(",", ":")).encode()
            self.assertLessEqual(len(chunk["runtime"]["keys"]), 128)
            self.assertLessEqual(len(encoded), 240 * 1024)

    def test_chunk_ack_retries_missing_parts_and_reuses_batch_id_after_restart(self) -> None:
        keys = {f"runtime_key_{index}": index for index in range(179)}
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token", profile_name="custom")

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        with patch("mcd_agent.runtime_overrides.runtime_supported_keys", return_value=set(keys)), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys", return_value=set(keys)
        ), patch("mcd_agent.runtime_overrides.runtime_effective_map", return_value=keys), patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            side_effect=[{"status": "ok"}, {"status": "conflict", "reason": "conflicting-part-fixture"}],
        ) as acknowledge:
            first = MemoryStore()
            failed = acknowledge_desired_runtime_states(
                cfg,
                first,
                desired_state={"scope_key": "MauticFarm-02", "revision": 94},
                host_runtime=keys,
                instance_states={},
                runtime_fingerprint="stable",
            )
        self.assertEqual(len(failed), 1)
        saved = first.values["mcc_runtime_acknowledged"]["host"]
        self.assertEqual(saved["parts"], [0])
        first_call = acknowledge.call_args_list[0]
        first_batch = first_call.kwargs["observed"]["runtime_chunk"]

        resumed_store = MemoryStore(first.values)
        with patch("mcd_agent.runtime_overrides.runtime_supported_keys", return_value=set(keys)), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys", return_value=set(keys)
        ), patch("mcd_agent.runtime_overrides.runtime_effective_map", return_value=keys), patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state", return_value={"status": "ok"}
        ) as resumed_ack:
            resumed = acknowledge_desired_runtime_states(
                cfg,
                resumed_store,
                desired_state={"scope_key": "MauticFarm-02", "revision": 94},
                host_runtime=keys,
                instance_states={},
                runtime_fingerprint="stable",
            )
        self.assertEqual(resumed, [])
        self.assertTrue(resumed_ack.call_count >= 1)
        self.assertNotEqual(resumed_ack.call_args.kwargs["observed"]["runtime_chunk"]["part"], 0)
        self.assertEqual(resumed_ack.call_args.kwargs["observed"]["runtime_chunk"]["batch_id"], first_batch["batch_id"])
        self.assertTrue(all("runtime_chunk" in call.kwargs["observed"] for call in resumed_ack.call_args_list))
        self.assertTrue(all("runtime" not in call.kwargs["observed"] for call in resumed_ack.call_args_list))

        with patch("mcd_agent.runtime_overrides.runtime_supported_keys", return_value=set(keys)), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys", return_value=set(keys)
        ), patch("mcd_agent.runtime_overrides.runtime_effective_map", return_value=keys), patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state", return_value={"status": "ok"}
        ) as duplicate_ack:
            self.assertEqual(
                acknowledge_desired_runtime_states(
                    cfg,
                    resumed_store,
                    desired_state={"scope_key": "MauticFarm-02", "revision": 94},
                    host_runtime=keys,
                    instance_states={},
                    runtime_fingerprint="stable",
                ),
                [],
            )
        duplicate_ack.assert_not_called()

    def test_183_key_host_ack_never_falls_back_to_normal_runtime_envelope(self) -> None:
        keys = {f"runtime_key_{index}": index for index in range(182)}
        keys["segment_recurring_priority_v1"] = {
            "app.example": {"segments": [{"id": 7, "max_interval_sec": 60}]}
        }
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token", profile_name="custom")
        store = SimpleNamespace(values={})
        store.get_runtime_sync = lambda name: store.values.get(name)
        store.put_runtime_sync = lambda name, item: store.values.__setitem__(name, dict(item))
        with patch("mcd_agent.runtime_overrides.runtime_supported_keys", return_value=set(keys)), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys", return_value=set(keys)
        ), patch("mcd_agent.runtime_overrides.runtime_effective_map", return_value=keys), patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state", return_value={"status": "ok"}
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state={"scope_key": "MauticFarm-02", "revision": 100},
                host_runtime=keys,
                instance_states={},
                runtime_fingerprint="stable",
            )
        self.assertEqual(failures, [])
        self.assertGreater(acknowledge.call_count, 1)
        seen = set()
        for call in acknowledge.call_args_list:
            observed = call.kwargs["observed"]
            self.assertIn("runtime_chunk", observed)
            self.assertNotIn("runtime", observed)
            chunk = observed["runtime_chunk"]
            seen.update(chunk["runtime"]["keys"])
            self.assertLessEqual(len(chunk["runtime"]["keys"]), 128)
        self.assertEqual(seen, set(keys))

    def test_corrected_same_revision_reuses_pending_batch_and_preserves_recurring_priority(self) -> None:
        old_keys = {f"runtime_key_{index}": index for index in range(182)}
        keys = dict(old_keys)
        keys["segment_recurring_priority_v1"] = {
            "app.example": {"segments": [{"id": 7, "max_interval_sec": 60}]}
        }
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token", profile_name="custom")
        pending_batch_id = "b" * 64
        store = SimpleNamespace(
            values={
                "mcc_runtime_acknowledged": {
                    "host": {
                        "scope_key": "MauticFarm-02",
                        "revision": 106,
                        "content_sha256": overrides_fingerprint(old_keys),
                        "batch_id": pending_batch_id,
                        "parts": [0],
                    }
                }
            }
        )
        store.get_runtime_sync = lambda name: store.values.get(name)
        store.put_runtime_sync = lambda name, item: store.values.__setitem__(name, dict(item))

        with patch("mcd_agent.runtime_overrides.runtime_supported_keys", return_value=set(keys)), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys", return_value=set(keys)
        ), patch("mcd_agent.runtime_overrides.runtime_effective_map", return_value=keys), patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state", return_value={"status": "ok"}
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state={
                    "scope_key": "MauticFarm-02",
                    "revision": 106,
                    "apply": {"accepted_observation_revision": 91},
                },
                host_runtime=keys,
                instance_states={},
                runtime_fingerprint="stable",
            )

        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_count, 1)
        observed_chunk = acknowledge.call_args.kwargs["observed"]["runtime_chunk"]
        self.assertEqual(observed_chunk["batch_id"], pending_batch_id)
        self.assertEqual(observed_chunk["part"], 1)
        self.assertIn("segment_recurring_priority_v1", observed_chunk["runtime"]["keys"])
        saved = store.values["mcc_runtime_acknowledged"]["host"]
        self.assertEqual(saved["batch_id"], pending_batch_id)
        self.assertEqual(saved["parts"], [0, 1])
        self.assertEqual(saved["total"], 2)
        self.assertTrue(saved["complete"])
        self.assertEqual(saved["content_sha256"], overrides_fingerprint(keys))

    def test_runtime_ack_is_compact_and_contains_no_whole_runtime_dump(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "host-1",
            "configured_host_name": "MauticFarm-02",
        }
        observed = runtime_key_observation(
            SimpleNamespace(profile_name="custom", jobs_max_workers=6),
            {"jobs_max_workers": 6},
            revision=92,
            source="mcc",
        )
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value={"status": "ok"}) as post:
            result = acknowledge_runtime_state(
                cfg,
                scope="host",
                scope_key="MauticFarm-02",
                revision=92,
                status="applied",
                observed=observed,
            )

        self.assertEqual(result["status"], "ok")
        payload = post.call_args.args[1]
        encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        self.assertLess(len(encoded), 64 * 1024)
        ack_observed = payload["desired_state_ack"]["observed"]
        self.assertEqual(set(ack_observed["effective_runtime"]), {"jobs_max_workers"})
        self.assertEqual(set(ack_observed["keys"]), {"jobs_max_workers"})

    def test_host_ack_uses_canonical_scope_key_when_local_hostname_differs(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "default6c",
            "effective_mcc_host_name": "",
            "local_hostname": "default6c",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value={"status": "ok"}) as post:
            acknowledge_runtime_state(
                cfg,
                scope="host",
                scope_key="host-65-109-236-89",
                revision=16,
                status="rejected",
                observed={"runtime_fingerprint": "fp", "content_sha256": "hash"},
            )
        payload = post.call_args.args[1]
        assert payload["mcc_host_name"] == "host-65-109-236-89"
        assert payload["desired_state_ack"]["scope_key"] == "host-65-109-236-89"

    def test_large_nested_runtime_value_uses_verifiable_canonical_digest(self) -> None:
        value = {"plugin": [{"name": "x", "payload": "z" * 300_000}]}
        evidence = _runtime_evidence_value(value)
        canonical = json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
        self.assertEqual(
            evidence,
            {
                "encoding": "canonical-json-sha256",
                "sha256": hashlib.sha256(canonical).hexdigest(),
                "bytes": len(canonical),
            },
        )

    def test_runtime_key_observation_reports_profile_override_mismatch(self) -> None:
        cfg = SimpleNamespace(
            profile_name="farm-hiload",
            scheduler_host_max_parallel=12,
            jobs_max_workers=6,
            config_file_path="",
        )
        observed = runtime_key_observation(
            cfg,
            {"scheduler_host_max_parallel": 6, "jobs_max_workers": 6},
            revision=91,
            source="mcc",
        )
        self.assertEqual(observed["keys"]["scheduler_host_max_parallel"]["status"], "rejected")
        self.assertEqual(observed["keys"]["scheduler_host_max_parallel"]["source"], "mcc")
        self.assertEqual(observed["keys"]["scheduler_host_max_parallel"]["reason"], "effective_value_mismatch")
        self.assertEqual(observed["keys"]["scheduler_host_max_parallel"]["effective"], 12)
        self.assertEqual(observed["keys"]["scheduler_host_max_parallel"]["source"], "mcc")
        self.assertEqual(observed["keys"]["jobs_max_workers"]["status"], "unchanged")
        self.assertEqual(observed["keys"]["jobs_max_workers"]["effective"], 6)
        self.assertEqual(observed["keys"]["jobs_max_workers"]["revision"], 91)
        self.assertEqual(observed["effective_runtime"], {
            "scheduler_host_max_parallel": 12,
            "jobs_max_workers": 6,
        })

    def test_host_ack_projects_sparse_instance_map_without_default_rows(self) -> None:
        cfg = SimpleNamespace(
            profile_name="custom",
            segment_priority_instance_settings={
                "adonis@Farm02": {"segments": [58, 59]},
                "unrelated@Farm02": {},
            },
        )
        observed = runtime_key_observation(
            cfg,
            {"segment_priority_instance_settings": {"adonis@Farm02": {"segments": [58, 59]}}},
            revision=196,
            source="mcc",
        )
        row = observed["keys"]["segment_priority_instance_settings"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["effective"], {"adonis@Farm02": {"segments": [58, 59]}})

    def test_host_ack_matches_legacy_whitelist_by_uid_alias(self) -> None:
        cfg = SimpleNamespace(
            profile_name="custom",
            segment_priority_instance_settings={
                "electronic@MauticFarm-01": {"segments": [23, 86]},
            },
        )
        observed = runtime_overrides.runtime_key_observation(
            cfg,
            {
                "segment_whitelist_instance_settings": {
                    "electronic": {"segment_whitelist": [23, 86]},
                },
            },
            revision=138,
        )
        row = observed["keys"]["segment_whitelist_instance_settings"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["effective"], {"electronic": {"segments": [23, 86]}})

    def test_instance_ack_preserves_already_scoped_lane_records(self) -> None:
        cfg = SimpleNamespace(
            profile_name="custom",
            segment_priority_instance_settings={"adonis@Farm02": {"segments": []}},
            segment_super_priority_instance_settings={"adonis@Farm02": {"segments": [58, 59]}},
        )
        observed = runtime_key_observation(
            cfg,
            {
                "segment_priority_instance_settings": {"segments": []},
                "segment_super_priority_instance_settings": {"segments": [58, 59]},
            },
            revision=196,
            source="mcc",
            scope_key="adonis@Farm02",
        )
        self.assertEqual(
            {key: row["status"] for key, row in observed["keys"].items()},
            {
                "segment_priority_instance_settings": "unchanged",
                "segment_super_priority_instance_settings": "unchanged",
            },
        )

    def test_instance_ack_preserves_nested_plugin_operation_payload(self) -> None:
        uid = "frusketerme.sales-snap.com@MauticFarm-01"
        operation = "oraclehospitalitybundle:6-7:ohip_sync"
        value = {operation: {"enabled": True, "interval_sec": 3600}}
        cfg = SimpleNamespace(
            profile_name="farm-midi",
            plugin_operation_instance_settings={uid: value},
        )
        observed = runtime_key_observation(
            cfg,
            {"plugin_operation_instance_settings": value},
            revision=126,
            source="mcc",
            scope_key=uid,
        )
        row = observed["keys"]["plugin_operation_instance_settings"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["desired"], value)
        self.assertEqual(row["effective"], value)

    def test_instance_lazy_policy_roundtrips_through_desired_merge_and_ack(self) -> None:
        uid = "instance-c@host-a"
        merged = merge_instance_desired_states(
            {"segment_lazy_update_enabled": False},
            {
                uid: {
                    "revision": 7,
                    "runtime_overrides": {
                        "segment_lazy_update_instance_settings": {"enabled": True},
                    },
                }
            },
        )
        self.assertEqual(
            merged["segment_lazy_update_instance_settings"][uid],
            {"enabled": True},
        )
        cfg = SimpleNamespace(
            profile_name="custom",
            segment_lazy_update_enabled=False,
            segment_lazy_update_instance_settings={uid: {"enabled": True}},
        )
        observed = runtime_key_observation(
            cfg,
            {"segment_lazy_update_instance_settings": {"enabled": True}},
            revision=7,
            source="mcc",
            scope_key=uid,
        )
        row = observed["keys"]["segment_lazy_update_instance_settings"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["desired"], {"enabled": True})
        self.assertEqual(row["effective"], {"enabled": True})

    def test_instance_lazy_policy_materializes_by_root_alias_and_host_default(self) -> None:
        installs = [
            SimpleNamespace(instance_uid="uid-a", root="/srv/a", name="A", primary_domain="a.test"),
            SimpleNamespace(instance_uid="uid-b", root="/srv/b", name="B", primary_domain="b.test"),
        ]
        runtime = {
            "segment_lazy_update_enabled": True,
            "segment_lazy_update_instance_settings": {"/srv/b": {"enabled": False}},
        }
        rows = instance_desired_states(runtime, installs)
        self.assertEqual(rows["uid-b"]["segment_lazy_update_instance_settings"], {"enabled": False})
        merged = merge_instance_desired_states({}, rows)
        self.assertEqual(
            merged["segment_lazy_update_instance_settings"]["uid-b"],
            {"enabled": False},
        )
        self.assertNotIn("uid-a", merged["segment_lazy_update_instance_settings"])

    def test_lazy_scheduler_capability_false_is_observable_not_unsupported(self) -> None:
        observed = runtime_key_observation(
            SimpleNamespace(profile_name="custom"),
            {"segment_lazy_update_enabled": False},
            revision=196,
            source="mcc",
        )
        row = observed["keys"]["segment_lazy_update_enabled"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["effective"], False)
        self.assertEqual(row["reason"], "already_effective")

    def test_lazy_scheduler_capability_reports_actual_true_effective_state(self) -> None:
        observed = runtime_key_observation(
            SimpleNamespace(profile_name="custom", segment_lazy_update_enabled=True),
            {"segment_lazy_update_enabled": True},
            revision=197,
            source="mcc",
        )
        row = observed["keys"]["segment_lazy_update_enabled"]
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(row["effective"], True)
        self.assertEqual(row["reason"], "already_effective")

    def test_rejected_nonempty_ack_is_retried_after_effective_value_is_fixed(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        cfg = SimpleNamespace(
            profile_name="custom",
            jobs_max_workers=1,
            mcc_url="https://mcc.example",
            mcc_token="token",
        )
        store = MemoryStore()
        desired = {"jobs_max_workers": 4}
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            acknowledge_desired_runtime_states(
                cfg, store,
                desired_state={"scope_key": "Farm02", "revision": 196},
                host_runtime=desired,
                instance_states={},
                runtime_fingerprint="fp",
            )
            self.assertEqual(store.values["mcc_runtime_acknowledged"]["host"]["ack_status"], "rejected")
            cfg.jobs_max_workers = 4
            acknowledge_desired_runtime_states(
                cfg, store,
                desired_state={"scope_key": "Farm02", "revision": 196},
                host_runtime=desired,
                instance_states={},
                runtime_fingerprint="fp",
            )
        self.assertEqual(acknowledge.call_count, 2)

    def test_empty_instance_ack_is_unverified_and_compact(self) -> None:
        store = SimpleNamespace(values={})
        store.get_runtime_sync = lambda key: store.values.get(key)
        store.put_runtime_sync = lambda key, value: store.values.__setitem__(key, dict(value))
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        uid = "empty.example@MauticFarm-02"
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state=None,
                host_runtime={},
                instance_states={uid: {"revision": 94, "runtime_overrides": {}}},
                runtime_fingerprint="stable",
            )
        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_args.kwargs["status"], "unverified")
        self.assertNotIn("runtime", acknowledge.call_args.kwargs["observed"])

    def test_blocked_structured_key_remains_in_exact_runtime_ack(self) -> None:
        key = "segment_recurring_priority_v1"
        value = {"app.example": {"segments": [{"id": 7, "max_interval_sec": 60}]}}
        cfg = SimpleNamespace(
            profile_name="custom",
            segment_recurring_priority_v1=value,
        )
        store = SimpleNamespace(values={})
        store.get_runtime_sync = lambda name: store.values.get(name)
        store.put_runtime_sync = lambda name, item: store.values.__setitem__(name, dict(item))
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state={"scope_key": "MauticFarm-02", "revision": 113},
                host_runtime={key: value},
                instance_states={},
                runtime_fingerprint="stable",
            )
        self.assertEqual(failures, [])
        observed = acknowledge.call_args.kwargs["observed"]["runtime"]
        self.assertEqual(set(observed["keys"]), {key})
        self.assertEqual(set(observed["effective_runtime"]), {key})
        self.assertEqual(observed["keys"][key]["status"], "unchanged")
        self.assertEqual(acknowledge.call_args.kwargs["status"], "applied")

    def test_host_and_instance_ack_routes_emit_bounded_requested_key_bytes(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        cfg = SimpleNamespace(
            mcc_url="https://mcc.example",
            mcc_token="token",
            profile_name="custom",
            jobs_max_workers=6,
        )
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "host-1",
            "configured_host_name": "MauticFarm-02",
        }
        uid = "app.example@MauticFarm-02"
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value={"status": "ok"}) as post:
            failures = acknowledge_desired_runtime_states(
                cfg,
                MemoryStore(),
                desired_state={
                    "scope_key": "MauticFarm-02",
                    "revision": 94,
                },
                host_runtime={"jobs_max_workers": 6},
                instance_states={uid: {"revision": 94, "runtime_overrides": {"jobs_max_workers": 6}}},
                runtime_fingerprint="stable",
            )
        self.assertEqual(failures, [])
        self.assertEqual(post.call_count, 2)
        for call in post.call_args_list:
            payload = call.args[1]
            encoded = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
            self.assertLess(len(encoded), 256 * 1024)
            runtime = payload["desired_state_ack"]["observed"]["runtime"]
            self.assertEqual(set(runtime["keys"]), {"jobs_max_workers"})
            self.assertEqual(set(runtime["effective_runtime"]), {"jobs_max_workers"})

    def test_profile_recovery_updates_local_baseline_without_pushing(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def put_runtime_sync(self, key, value):
                self.values[key] = value

        cfg = SimpleNamespace()
        store = MemoryStore()
        with patch(
            "mcd_agent.daemon.local_runtime_overrides",
            return_value={"segment_recurring_priority_v1": {}},
        ), patch("mcd_agent.daemon.push_runtime_overrides") as push:
            fingerprint = daemon._sync_local_runtime_baseline_after_config_recovery(cfg, store)

        self.assertEqual(
            fingerprint,
            overrides_fingerprint({"segment_recurring_priority_v1": {}}),
        )
        self.assertEqual(store.values["local_runtime"], {"segment_recurring_priority_v1": {}})
        push.assert_not_called()

    def test_restart_without_local_provenance_rebases_runtime_baseline(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {"local_runtime": {"scheduler_host_max_parallel": 4}}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = value

        cfg = SimpleNamespace(config_file_path="/tmp/mcd-test.toml")
        store = MemoryStore()
        with patch(
            "mcd_agent.daemon.local_runtime_overrides",
            return_value={"scheduler_host_max_parallel": 6},
        ):
            baseline, fingerprint = daemon._initialize_local_runtime_baseline(cfg, store)

        self.assertEqual(baseline, {"scheduler_host_max_parallel": 6})
        self.assertEqual(fingerprint, overrides_fingerprint(baseline))
        self.assertEqual(store.values["local_runtime"], {"scheduler_host_max_parallel": 6})

    def test_mcd_update_recovery_restores_complete_runtime_snapshot(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        desired = {
            "plugin_operation_instance_settings": {
                "/var/www/neodent/public_html": {
                    "salessnapviberbundle:5-6-7:stats_update": {
                        "enabled": True,
                        "interval_sec": 600,
                    }
                }
            },
            "scheduler_host_max_parallel": 8,
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg = SimpleNamespace(config_file_path=str(path))
            store = MemoryStore({
                "local_runtime": desired,
                "mcc_runtime": desired,
                "mcc_runtime_metadata": daemon._runtime_metadata_for_snapshot(
                    {}, desired, source="mcc", updated_at=200.0, revision=4
                ),
            })

            baseline, _ = daemon._initialize_local_runtime_baseline(
                cfg,
                store,
                recover_after_update=True,
            )

            self.assertEqual(baseline, desired)
            self.assertEqual(
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False)),
                desired,
            )

    def test_mcd_update_recovery_respects_explicit_mcc_tombstone(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        desired = {"scheduler_host_max_parallel": 8}
        metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcc",
                updated_at=300.0,
                revision=5,
                event_id="mcc:delete",
                tombstone=True,
            ),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            baseline, _ = daemon._initialize_local_runtime_baseline(
                SimpleNamespace(config_file_path=str(path)),
                MemoryStore({
                    "local_runtime": desired,
                    "mcc_runtime": {},
                    "mcc_runtime_metadata": metadata,
                }),
                recover_after_update=True,
            )
        self.assertNotIn("scheduler_host_max_parallel", baseline)

    def test_mcd_update_recovery_applies_empty_values_from_complete_mcc_snapshot(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg = SimpleNamespace(config_file_path=str(path))
            store = MemoryStore(
                {
                    # The local durable copy is stale and non-empty.
                    "local_runtime": {"db_watchdog": {"enabled": True, "max_connections": 120}},
                    # MCC explicitly stores an empty value in the complete snapshot.
                    "mcc_runtime": {"db_watchdog": {}},
                }
            )

            baseline, _ = daemon._initialize_local_runtime_baseline(
                cfg,
                store,
                recover_after_update=True,
            )

            self.assertEqual(baseline, {"db_watchdog": {}})
            self.assertEqual(
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False)),
                {"db_watchdog": {}},
            )

    def test_runtime_reset_restores_all_durable_settings_not_only_instance_rows(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        desired = {
            "plugin_operations": {
                "/var/www/neodent/public_html": [{"operation_key": "stats", "interval_sec": 600}]
            },
            "scheduler_host_max_parallel": 8,
            "segment_full_scan_interval_sec": 47,
            "scheduler_elastic_slots_enabled": True,
            "db_watchdog": {"enabled": True, "max_connections": 120},
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            # The update/reset left a valid but empty runtime projection.
            path.write_text(
                '[profile]\nname = "farm-hiload"\n\n[runtime]\n'
                'plugin_operations = {}\n'
                'scheduler_host_max_parallel = 1\n',
                encoding="utf-8",
            )
            cfg = SimpleNamespace(config_file_path=str(path))
            store = MemoryStore({"local_runtime": desired, "mcc_runtime": desired})

            # The reset can leave a valid-looking default for one key while
            # dropping the rest. Recovery must replace that stale value too,
            # not only append the missing fields.
            store.values["local_runtime"] = {
                "plugin_operations": {},
                "scheduler_host_max_parallel": 1,
            }

            baseline, _ = daemon._initialize_local_runtime_baseline(cfg, store)

            self.assertEqual(baseline, desired)
            restored = local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))
            self.assertEqual(restored, desired)

    def test_runtime_loss_forces_full_snapshot_materialization_for_stable_only_response(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        desired = {
            "plugin_operations": {
                "/var/www/neodent/public_html": [{"operation_key": "stats", "interval_sec": 600}]
            }
        }
        response = {
            "status": "ok",
            "runtime_overrides": desired,
            "desired_state": {"revision": 203, "runtime_overrides": desired},
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "custom"\n', encoding="utf-8")
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            store = MemoryStore()
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response), patch(
                "mcd_agent.daemon._persist_resolved_runtime_to_config"
            ) as persist:
                status = daemon._bootstrap_remote_runtime_before_local_baseline(cfg, store, [])

        self.assertEqual(status, "applied")
        self.assertTrue(persist.call_args.kwargs["full_snapshot"])

    def test_named_profile_drops_resolved_absent_stale_capacity_snapshot(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-hiload"\n\n[runtime]\n'
                'campaign_total_parallel = 1\n'
                'campaign_rebuild_priority_parallel = 1\n'
                'scheduler_host_max_parallel = 2\n',
                encoding="utf-8",
            )
            cfg = SimpleNamespace(config_file_path=str(path), profile_name="farm-hiload")
            stale = {
                "campaign_total_parallel": 1,
                "campaign_rebuild_priority_parallel": 1,
                "scheduler_host_max_parallel": 2,
            }

            daemon._persist_resolved_runtime_to_config(
                cfg,
                stale,
                {},
                {},
            )

            reloaded = load_config(str(path), allow_recover_from_mcc=False)
            self.assertEqual(reloaded.profile_name, "farm-hiload")
            self.assertEqual(reloaded.campaign_total_parallel, 0)
            self.assertEqual(reloaded.campaign_rebuild_priority_parallel, 3)
            self.assertEqual(reloaded.scheduler_host_max_parallel, 12)

    def test_named_profile_applies_explicit_capacity_after_baseline_load(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-hiload"\n\n[runtime]\n'
                'campaign_total_parallel = 1\n',
                encoding="utf-8",
            )
            cfg = SimpleNamespace(config_file_path=str(path), profile_name="farm-hiload")
            explicit = {"campaign_total_parallel": 1}

            daemon._persist_resolved_runtime_to_config(cfg, explicit, explicit, {})

            reloaded = load_config(str(path), allow_recover_from_mcc=False)
            self.assertEqual(reloaded.campaign_total_parallel, 0)
            applied = apply_remote_overrides(reloaded, explicit)["config"]
            self.assertEqual(applied.campaign_total_parallel, 1)

    def test_restart_profile_snapshot_without_local_provenance_does_not_push(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {
                    "local_runtime": {"jobs_max_workers": 2},
                    "local_runtime_metadata": {
                        "schema": "mcd-runtime-sync-metadata-v1",
                        "clock": 0,
                        "host": {
                            "jobs_max_workers": {
                                "source": "mcc",
                                "event_id": "remote:host:jobs_max_workers",
                                "updated_at": 10,
                                "revision": 91,
                                "tombstone": False,
                            }
                        },
                        "instances": {},
                    },
                }

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = value

        cfg = SimpleNamespace(config_file_path="/tmp/mcd-profile-rebase.toml")
        store = MemoryStore()
        with patch(
            "mcd_agent.daemon.local_runtime_overrides",
            return_value={"jobs_max_workers": 6},
        ):
            baseline, _ = daemon._initialize_local_runtime_baseline(cfg, store)
        self.assertEqual(baseline, {"jobs_max_workers": 6})
        self.assertIsNone(daemon._read_local_runtime_push_pending(store))
        self.assertEqual(store.values["local_runtime"], {"jobs_max_workers": 6})

    def test_poll_rebase_without_provenance_does_not_queue_local_delta(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {"local_runtime": {"jobs_max_workers": 2}}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = value

        store = MemoryStore()
        pending = daemon._queue_local_runtime_delta(
            store,
            {"jobs_max_workers": 6},
            allow_unproven=False,
        )
        self.assertIsNone(pending)
        self.assertIsNone(daemon._read_local_runtime_push_pending(store))

    def test_local_delta_survives_same_loop_remote_refresh_and_pushes_once(self) -> None:
        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        cfg = SimpleNamespace(config_file_path="/tmp/mcd-race.toml")
        local_edit = {
            "segment_super_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [201, 202], "slots_override": 1},
            },
        }
        store = MemoryStore({"local_runtime": {}})

        # The edit is durably captured before the simulated remote poll is
        # allowed to refresh any runtime baseline.
        pending = daemon._queue_local_runtime_delta(store, local_edit)
        self.assertEqual(pending, {"previous": {}, "current": local_edit})

        # Model the race: remote apply attempts to replace the local baseline.
        store.put_runtime_sync("local_runtime", {"scheduler_host_max_parallel": 9})
        with patch("mcd_agent.daemon.local_runtime_overrides", return_value=local_edit):
            restarted_baseline, _fingerprint = daemon._initialize_local_runtime_baseline(cfg, store)
        self.assertEqual(restarted_baseline, {})
        self.assertEqual(store.values["local_runtime"], {})
        self.assertEqual(
            store.values[daemon._LOCAL_RUNTIME_PUSH_PENDING_KEY],
            {"previous": {}, "current": local_edit},
        )

        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        fresh = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 6,
                    "runtime_overrides": {
                        "segment_whitelist_instance_settings": {"segments": [909]},
                    },
                },
            },
            "desired_state": {"revision": 10},
        }
        accepted = {
            "status": "ok",
            "desired_state": {"revision": 11},
            "instance_desired_states": {qualified_uid: {"revision": 7}},
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh), patch(
            "mcd_agent.daemon.push_runtime_overrides", return_value=accepted
        ) as push:
            result = daemon._push_local_runtime_change(
                SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token"),
                pending["previous"],
                pending["current"],
                [install],
                desired_revision=9,
                instance_revisions={qualified_uid: 5},
            )

        self.assertEqual(result, accepted)
        self.assertEqual(push.call_count, 1)
        row = push.call_args.kwargs["instance_desired_states"][qualified_uid]
        self.assertNotIn("segment_whitelist_instance_settings", row)
        self.assertEqual(
            row["segment_super_priority_instance_settings"],
            {"segments": [201, 202], "slots_override": 1},
        )

        self.assertTrue(daemon._store_desired_runtime_push_result(store, result))
        store.put_runtime_sync("local_runtime", local_edit)
        daemon._clear_local_runtime_push_pending(store)
        self.assertIsNone(daemon._read_local_runtime_push_pending(store))
        # The accepted revision is the only state transition that clears the
        # durable delta; a second pass has nothing left to push.
        self.assertIsNone(daemon._queue_local_runtime_delta(store, local_edit))
        self.assertEqual(store.values["mcc_runtime_desired_state"]["revision"], 11)

    def test_pending_local_delta_is_not_cleared_by_incomplete_push_ack(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {
                    "local_runtime": {},
                    daemon._LOCAL_RUNTIME_PUSH_PENDING_KEY: {
                        "previous": {},
                        "current": {"scheduler_host_max_parallel": 6},
                    },
                }

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        store = MemoryStore()
        self.assertFalse(daemon._store_desired_runtime_push_result(store, {"status": "ok"}))
        self.assertIsNotNone(daemon._read_local_runtime_push_pending(store))
        self.assertFalse(
            daemon._store_desired_runtime_push_result(
                store,
                {"status": "ok", "desired_state": {"revision": "11"}},
            )
        )
        self.assertIsNotNone(daemon._read_local_runtime_push_pending(store))

    def test_poll_requests_stable_instance_uid_only(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch("mcd_agent.runtime_overrides.resolve_agent_identity", return_value=identity), patch(
            "mcd_agent.runtime_overrides._post_json", return_value={"status": "ok"}
        ) as post:
            fetch_runtime_overrides(cfg, instance_uids=["electronic.sales-snap.com"])

        payload = post.call_args.args[1]
        self.assertEqual(
            payload["instance_uids"],
            ["electronic.sales-snap.com"],
        )

    def test_local_runtime_push_targets_canonical_desired_state_when_requested(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "host-1",
            "local_hostname": "host-1",
            "configured_host_name": "",
        }
        with patch("mcd_agent.runtime_overrides.resolve_agent_identity", return_value=identity), patch(
            "mcd_agent.runtime_overrides._post_json", return_value={"status": "ok"}
        ) as post:
            result = push_runtime_overrides(
                cfg,
                {
                    "scheduler_host_max_parallel": 6,
                    "segment_retry_count": 3,
                },
                target="desired",
                desired_state_revision=11,
                instance_desired_states={
                    "generic.sales-snap.com@MauticFarm-02": {
                        "segment_super_priority_instance_settings": {
                            "segments": [101, 102],
                            "slots_override": 1,
                        }
                    }
                },
                instance_desired_state_revisions={
                    "generic.sales-snap.com@MauticFarm-02": 5,
                },
            )

        self.assertEqual(result["status"], "ok")
        payload = post.call_args.args[1]
        self.assertEqual(payload["target"], "desired")
        self.assertEqual(payload["push_mode"], "replace")
        self.assertEqual(payload["desired_state_protocol"], 1)
        self.assertEqual(payload["desired_state_revision"], 11)
        self.assertEqual(payload["runtime_overrides"]["segment_retry_count"], 3)
        self.assertEqual(
            payload["instance_desired_state_revisions"]["generic.sales-snap.com@MauticFarm-02"],
            5,
        )

    def test_local_runtime_snapshot_excludes_daemon_bootstrap_keys(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "custom"\n\n'
                '[runtime]\n'
                'dispatch_interval_sec = 0.2\n'
                'poll_interval_sec = 1\n'
                'php_bin = "/usr/bin/php"\n'
                'import_stall_timeout_sec = 900\n'
                'segment_retry_count = 2\n',
                encoding="utf-8",
            )

            cfg = load_config(str(path), allow_recover_from_mcc=False)
            runtime = local_runtime_overrides(cfg)

        self.assertEqual(runtime["import_stall_timeout_sec"], 900)
        self.assertEqual(runtime["segment_retry_count"], 2)
        self.assertNotIn("dispatch_interval_sec", runtime)
        self.assertNotIn("poll_interval_sec", runtime)
        self.assertNotIn("php_bin", runtime)

    def test_desired_push_projects_host_and_instance_payloads_through_contract(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "host-1",
            "effective_mcc_host_name": "host-1",
            "local_hostname": "host-1",
            "configured_host_name": "",
        }
        response = {
            "status": "ok",
            "desired_state": {"revision": 4, "runtime_overrides": {"import_stall_timeout_sec": 900}},
            "instance_desired_states": {"example@host-1": {"revision": 2, "runtime_overrides": {}}},
        }
        with patch("mcd_agent.runtime_overrides.resolve_agent_identity", return_value=identity), patch(
            "mcd_agent.runtime_overrides._post_json", return_value=response
        ) as post:
            result = push_runtime_overrides(
                cfg,
                {
                    "import_stall_timeout_sec": 900,
                    "dispatch_interval_sec": 0.2,
                    "poll_interval_sec": 1,
                    "future_local_only_key": "keep-local",
                },
                target="desired",
                desired_state_revision=3,
                instance_desired_states={
                    "example@host-1": {
                        "import_stall_timeout_sec": 900,
                        "dispatch_interval_sec": 0.2,
                        "future_local_only_key": "keep-local",
                    },
                },
            )

        self.assertEqual(result["status"], "ok")
        payload = post.call_args.args[1]
        self.assertEqual(payload["runtime_overrides"], {"import_stall_timeout_sec": 900})
        self.assertEqual(
            payload["instance_desired_states"],
            {"example@host-1": {"import_stall_timeout_sec": 900}},
        )

    def test_conflicting_local_change_rebases_latest_mcc_state_before_retry(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        previous = {
            "scheduler_host_max_parallel": 4,
            "segment_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [101]},
            },
        }
        current = {
            "scheduler_host_max_parallel": 6,
            "segment_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [102]},
            },
        }
        fresh = {
            "status": "ok",
            "runtime_overrides": {
                "scheduler_host_max_parallel": 5,
                "scheduler_instance_max_parallel": 7,
                "segment_priority_instance_settings": {
                    "generic.sales-snap.com@MauticFarm-02": {"segments": [999]},
                    "other.sales-snap.com@MauticFarm-02": {"segments": [303]},
                },
            },
            "instance_desired_states": {
                "generic.sales-snap.com@MauticFarm-02": {
                    "runtime_overrides": {
                        "segment_priority_instance_settings": {"segments": [999]},
                    },
                    "revision": 8,
                },
                "other.sales-snap.com@MauticFarm-02": {
                    "runtime_overrides": {
                        "segment_priority_instance_settings": {"segments": [303]},
                    },
                    "revision": 4,
                },
            },
            "desired_state": {"revision": 12},
        }
        pushed_ok = {
            "status": "ok",
            "desired_state": {"revision": 13},
            "instance_desired_states": {
                "generic.sales-snap.com@MauticFarm-02": {"revision": 9},
            },
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh) as fetch, patch(
            "mcd_agent.daemon.push_runtime_overrides",
            side_effect=[{"status": "conflict"}, pushed_ok],
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=11,
                instance_revisions={"generic.sales-snap.com@MauticFarm-02": 7},
            )

        self.assertEqual(result["status"], "ok")
        self.assertTrue(result["_local_rebase_attempted"])
        self.assertEqual(fetch.call_count, 2)
        fetch.assert_any_call(cfg, instance_uids=["generic.sales-snap.com"])
        self.assertEqual(push.call_count, 2)
        self.assertEqual(
            push.call_args_list[0].kwargs["instance_desired_states"],
            {
                "generic.sales-snap.com@MauticFarm-02": {
                    "segment_priority_instance_settings": {"segments": [102]},
                },
            },
        )
        self.assertEqual(
            push.call_args_list[0].kwargs["instance_desired_state_revisions"],
            {
                "generic.sales-snap.com@MauticFarm-02": 8,
            },
        )
        payload = push.call_args.args[1]
        self.assertEqual(payload["scheduler_host_max_parallel"], 6)
        self.assertNotIn("scheduler_instance_max_parallel", payload)
        self.assertNotIn("segment_priority_instance_settings", payload)
        self.assertTrue(push.call_args_list[0].kwargs["merge"])
        self.assertEqual(push.call_args.kwargs["desired_state_revision"], 12)
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def put_runtime_sync(self, key, value):
                self.values[key] = value

        store = MemoryStore()
        self.assertTrue(daemon._store_desired_runtime_push_result(store, result))
        self.assertEqual(
            store.values["mcc_runtime_desired_state"],
            {
                "revision": 13,
                "instance_revisions": {"generic.sales-snap.com@MauticFarm-02": 9},
                "instance_desired_states": {
                    "generic.sales-snap.com@MauticFarm-02": {"revision": 9},
                },
            },
        )

    def test_http_409_stops_local_retry_and_leaves_remote_lww_poll_path(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="electronic.sales-snap.com",
            root="/var/www/electronic/public_html",
            name="electronic",
            primary_domain="electronic.sales-snap.com",
            domains=["electronic.sales-snap.com"],
        )
        fresh = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {},
            "desired_state": {"revision": 210},
        }
        previous = {}
        current = {
            "campaign_super_priority_instance_settings": {
                "electronic.sales-snap.com": {"campaigns": [78]},
            },
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh) as fetch, patch(
            "mcd_agent.daemon.push_runtime_overrides",
            return_value={"status": "conflict", "reason": "http_409"},
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=209,
                instance_revisions={},
            )

        self.assertEqual(result["status"], "conflict")
        self.assertEqual(result["reason"], "http_409")
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(push.call_count, 1)

    def test_local_restart_preserves_remote_special_ring_when_baseline_has_no_instance_key(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        previous = {"scheduler_host_max_parallel": 4}
        current = {"scheduler_host_max_parallel": 6}
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        fresh = {
            "status": "ok",
            "runtime_overrides": {"scheduler_host_max_parallel": 5},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 5,
                    "runtime_overrides": {
                        "segment_special_rings_v1": {
                            "priority": [],
                            "super_priority": {"segments": [101, 102], "slots_override": 1},
                        },
                    },
                },
            },
            "desired_state": {"revision": 7},
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh), patch(
            "mcd_agent.daemon.push_runtime_overrides",
            return_value={"status": "ok", "desired_state": {"revision": 8}},
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=6,
                instance_revisions={qualified_uid: 4},
            )

        self.assertEqual(result["status"], "ok")
        payload = push.call_args.args[1]
        self.assertNotIn("segment_super_priority_instance_settings", payload)
        self.assertEqual(
            push.call_args.kwargs["instance_desired_states"],
            {},
        )
        self.assertEqual(
            push.call_args.kwargs["instance_desired_state_revisions"],
            {},
        )
        self.assertEqual(push.call_args.kwargs["desired_state_revision"], 7)

    def test_explicit_local_instance_removal_clears_only_removed_field(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        previous = {
            "segment_super_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [101, 102], "slots_override": 1},
            },
        }
        current = {
            "segment_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [303]},
            },
        }
        fresh = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 5,
                    "runtime_overrides": {
                        "segment_priority_instance_settings": {"segments": [404]},
                        "segment_super_priority_instance_settings": {
                            "segments": [101, 102],
                            "slots_override": 1,
                        },
                        "segment_whitelist_instance_settings": {"segments": [909]},
                    },
                },
            },
            "desired_state": {"revision": 9},
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh), patch(
            "mcd_agent.daemon.push_runtime_overrides",
            return_value={"status": "ok"},
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=8,
                instance_revisions={qualified_uid: 4},
            )

        self.assertEqual(result["status"], "ok")
        row = push.call_args.kwargs["instance_desired_states"][qualified_uid]
        self.assertEqual(row["segment_priority_instance_settings"], {"segments": [303]})
        self.assertNotIn("segment_super_priority_instance_settings", row)
        payload = push.call_args.args[1]
        self.assertEqual(payload, {})
        tombstones = push.call_args.kwargs["runtime_change_metadata"]["tombstones"]
        self.assertEqual(
            {(item["scope"], item["key"], item["uid"]) for item in tombstones},
            {("instance", "segment_super_priority_instance_settings", qualified_uid)},
        )

    def test_last_local_instance_removal_skips_unregistered_uid_row(self) -> None:
        """A local clear must not create an MCC row that does not exist."""
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        previous = {
            "segment_lazy_update_instance_settings": {
                "generic.sales-snap.com": {"enabled": False},
            },
        }
        current = {}
        fresh = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {},
            "desired_state": {"revision": 12},
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh), patch(
            "mcd_agent.daemon.push_runtime_overrides",
            return_value={"status": "ok"},
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=11,
                instance_revisions={qualified_uid: 7},
            )

        self.assertEqual(result["status"], "ok")
        self.assertEqual(push.call_args.kwargs["instance_desired_states"], {})
        self.assertEqual(push.call_args.kwargs["instance_desired_state_revisions"], {})
        self.assertEqual(push.call_args.args[1], {})

    def test_direct_local_instance_add_is_sent_without_dropping_remote_fields(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        previous = {"scheduler_host_max_parallel": 4}
        current = {
            "scheduler_host_max_parallel": 4,
            "segment_super_priority_instance_settings": {
                "generic.sales-snap.com": {"segments": [201, 202], "slots_override": 1},
            },
        }
        fresh = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 5,
                    "runtime_overrides": {
                        "segment_whitelist_instance_settings": {"segments": [909]},
                    },
                },
            },
            "desired_state": {"revision": 10},
        }
        with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=fresh), patch(
            "mcd_agent.daemon.push_runtime_overrides",
            return_value={"status": "ok"},
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                previous,
                current,
                [install],
                desired_revision=9,
                instance_revisions={qualified_uid: 4},
            )

        self.assertEqual(result["status"], "ok")
        row = push.call_args.kwargs["instance_desired_states"][qualified_uid]
        self.assertEqual(
            row["segment_super_priority_instance_settings"],
            {"segments": [201, 202], "slots_override": 1},
        )
        self.assertEqual(
            push.call_args.args[1],
            {},
        )

    def test_runtime_delta_is_sparse_and_keeps_two_instance_cells_addressable(self) -> None:
        installs = [
            SimpleNamespace(
                instance_uid="a.sales-snap.com", root="/var/www/a", name="a",
                primary_domain="a.sales-snap.com", domains=["a.sales-snap.com"],
            ),
            SimpleNamespace(
                instance_uid="b.sales-snap.com", root="/var/www/b", name="b",
                primary_domain="b.sales-snap.com", domains=["b.sales-snap.com"],
            ),
        ]
        previous = {
            "scheduler_host_max_parallel": 4,
            "segment_priority_instance_settings": {
                "a.sales-snap.com": {"segments": [1]},
                "b.sales-snap.com": {"segments": [2]},
            },
        }
        current = {
            "scheduler_host_max_parallel": 6,
            "segment_priority_instance_settings": {
                "a.sales-snap.com": {"segments": [11]},
                "b.sales-snap.com": {"segments": [22]},
            },
        }
        host_delta, instance_delta, metadata = daemon._runtime_delta_payload(
            previous, current, installs, None,
        )
        self.assertEqual(host_delta, {"scheduler_host_max_parallel": 6})
        self.assertEqual(
            instance_delta,
            {
                "a.sales-snap.com": {"segment_priority_instance_settings": {"segments": [11]}},
                "b.sales-snap.com": {"segment_priority_instance_settings": {"segments": [22]}},
            },
        )
        self.assertEqual(metadata.get("tombstones", []), [])

    def test_zero_runtime_delta_is_a_noop_without_remote_read(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        with patch("mcd_agent.daemon.fetch_runtime_overrides") as fetch, patch(
            "mcd_agent.daemon.push_runtime_overrides"
        ) as push:
            result = daemon._push_local_runtime_change(
                cfg,
                {"scheduler_host_max_parallel": 6},
                {"scheduler_host_max_parallel": 6},
                [],
                desired_revision=10,
                instance_revisions={},
            )
        self.assertEqual(result, {"status": "noop", "reason": "runtime_delta_empty"})
        fetch.assert_not_called()
        push.assert_not_called()

    def test_remote_instance_state_persists_through_restart_without_clearing_push(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        install = SimpleNamespace(
            instance_uid="generic.sales-snap.com",
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain="generic.sales-snap.com",
            domains=["generic.sales-snap.com"],
        )
        qualified_uid = "generic.sales-snap.com@MauticFarm-02"
        remote_states = {
            qualified_uid: {
                "revision": 5,
                "runtime_overrides": {
                    "segment_special_rings_v1": {
                        "priority": [],
                        "super_priority": {"segments": [101, 102], "slots_override": 1},
                    },
                },
            },
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg_loaded = load_config(str(path), allow_recover_from_mcc=False)

            # The persistence call intentionally has no applied host keys. It
            # must still materialize the canonical instance row from MCC.
            daemon._persist_stable_backup_runtime_to_config(
                cfg_loaded,
                [],
                [install],
                instance_states=remote_states,
            )
            restarted = load_config(str(path), allow_recover_from_mcc=False)
            persisted = local_runtime_overrides(restarted)
            self.assertEqual(
                persisted["segment_super_priority_instance_settings"][qualified_uid],
                {"segments": [101, 102], "slots_override": 1},
            )
            self.assertEqual(
                persisted["segment_priority_instance_settings"][qualified_uid],
                {"segments": []},
            )

            merged = merge_instance_desired_states({}, remote_states)
            applied = apply_remote_overrides(restarted, merged)
            self.assertEqual(
                daemon._segment_super_priority_effective_setting(applied["config"], install),
                {101, 102},
            )
            self.assertEqual(
                daemon._segment_static_lane_parallel_limit(applied["config"], install, super_priority=True),
                1,
            )

            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value={
                "status": "ok",
                "runtime_overrides": {},
                "instance_desired_states": remote_states,
                "desired_state": {"revision": 7},
            }), patch(
                "mcd_agent.daemon.push_runtime_overrides",
                return_value={"status": "ok"},
            ) as push:
                result = daemon._push_local_runtime_change(
                    cfg,
                    persisted,
                    persisted,
                    [install],
                    desired_revision=6,
                    instance_revisions={qualified_uid: 5},
                )

            self.assertEqual(result["status"], "noop")
            self.assertFalse(push.called)

    def test_legacy_suffixed_mcc_response_maps_rings_and_acks_stable_uid(self) -> None:
        base_uid = "generic.sales-snap.com"
        qualified_uid = f"{base_uid}@MauticFarm-02"
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 5,
                    "runtime_overrides": {
                        "segment_special_rings_v1": {
                            "priority": [],
                            "super_priority": {"segments": [101, 102], "slots_override": 1},
                        }
                    },
                }
            },
        }
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response) as post:
            fetched = fetch_runtime_overrides(cfg, instance_uids=[base_uid])

        self.assertEqual(
            post.call_args.args[1]["instance_uids"],
            [base_uid],
        )
        states = fetched["instance_desired_states"]
        self.assertEqual(list(states), [base_uid])
        self.assertEqual(states[base_uid]["revision"], 5)
        merged = merge_instance_desired_states(fetched["runtime_overrides"], states)
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg_loaded = load_config(str(path), allow_recover_from_mcc=False)
            applied = apply_remote_overrides(cfg_loaded, merged)

        install = SimpleNamespace(
            instance_uid=base_uid,
            root="/var/www/generic/public_html",
            name="generic",
            primary_domain=base_uid,
            domains=[base_uid],
        )
        effective = applied["config"]
        self.assertEqual(daemon._segment_priority_effective_setting(effective, install), set())
        self.assertEqual(
            daemon._segment_super_priority_effective_setting(effective, install),
            {101, 102},
        )
        self.assertEqual(daemon._segment_static_lane_parallel_limit(effective, install, super_priority=True), 1)

        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        store = MemoryStore()
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state=None,
                host_runtime={},
                instance_states=states,
                runtime_fingerprint="aggregate",
            )

        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_args.kwargs["scope_key"], base_uid)
        self.assertEqual(acknowledge.call_args.kwargs["revision"], 5)
        self.assertEqual(
            store.values["mcc_runtime_acknowledged"]["instances"][base_uid]["revision"],
            5,
        )

    def test_qualified_inventory_migrates_to_stable_uid_on_wire_and_ack(self) -> None:
        base_uid = "electronic.sales-snap.com"
        qualified_uid = f"{base_uid}@MauticFarm-02"
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {},
            # Older MCC desired rows can still be keyed by the stable/base UID.
            "instance_desired_states": {
                base_uid: {
                    "revision": 17,
                    "runtime_overrides": {
                        "segment_super_priority_instance_settings": {
                            "segments": [93, 94],
                            "slots_override": 1,
                        },
                    },
                },
            },
            "desired_state": {"revision": 22},
        }
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response) as post:
            fetched = fetch_runtime_overrides(cfg, instance_uids=[qualified_uid])

        self.assertEqual(
            post.call_args.args[1]["instance_uids"],
            [base_uid],
        )
        self.assertEqual(list(fetched["instance_desired_states"]), [base_uid])
        self.assertEqual(fetched["instance_desired_states"][base_uid]["revision"], 17)
        merged = merge_instance_desired_states(
            fetched["runtime_overrides"],
            fetched["instance_desired_states"],
        )
        self.assertEqual(
            merged["segment_super_priority_instance_settings"][base_uid],
            {"segments": [93, 94], "slots_override": 1},
        )

        class MemoryStore:
            def __init__(self) -> None:
                self.values: dict[str, object] = {}

            def get_runtime_sync(self, key: str) -> object:
                return self.values.get(key)

            def put_runtime_sync(self, key: str, value: object) -> None:
                self.values[key] = value

        store = MemoryStore()
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state=None,
                host_runtime={},
                instance_states=fetched["instance_desired_states"],
                runtime_fingerprint="electronic-super-priority",
            )

        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_args.kwargs["scope_key"], base_uid)
        self.assertEqual(acknowledge.call_args.kwargs["revision"], 17)

    def test_stable_desired_row_wins_over_same_host_legacy_alias(self) -> None:
        base_uid = "electronic.sales-snap.com"
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                base_uid: {"revision": 6, "runtime_overrides": {}},
                f"{base_uid}@MauticFarm-02": {
                    "revision": 99,
                    "runtime_overrides": {
                        "segment_super_priority_instance_settings": {
                            "segments": [999],
                            "slots_override": 1,
                        },
                    },
                },
            },
        }
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[base_uid])

        self.assertEqual(list(fetched["instance_desired_states"]), [base_uid])
        self.assertEqual(fetched["instance_desired_states"][base_uid]["revision"], 6)

    def test_foreign_host_qualified_desired_state_is_not_adopted(self) -> None:
        base_uid = "electronic.sales-snap.com"
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                f"{base_uid}@MauticFarm-01": {
                    "revision": 19,
                    "runtime_overrides": {
                        "segment_super_priority_instance_settings": {
                            "segments": [93],
                            "slots_override": 1,
                        },
                    },
                },
            },
        }
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[base_uid])

        self.assertEqual(fetched["instance_desired_states"], {})

    def test_nested_desired_state_replaces_stale_materialized_runtime_map(self) -> None:
        base_uid = "electronic.sales-snap.com"
        qualified_uid = f"{base_uid}@MauticFarm-02"
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            # This is the host's older materialized/effective projection.
            "runtime_overrides": {
                "segment_priority_instance_settings": {
                    qualified_uid: {"segments": [23, 86]},
                },
            },
            "instance_desired_states": {},
            # MCC's canonical desired envelope contains the newer operator
            # change that must be adopted by MCD.
            "desired_state": {
                "revision": 204,
                "runtime_overrides": {
                    "segment_priority_instance_settings": {
                        qualified_uid: {"segments": [23, 86]},
                    },
                    "segment_super_priority_instance_settings": {
                        qualified_uid: {"segments": [93, 94]},
                    },
                    "segment_recurring_priority_v1": {
                        qualified_uid: {
                            "segments": [{"id": 86, "max_interval_sec": 60}],
                        },
                    },
                },
            },
        }
        identity = {
            "effective_hostname": "MauticFarm-02",
            "effective_mcc_host_name": "MauticFarm-02",
            "local_hostname": "MauticFarm-02",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[base_uid])

        self.assertEqual(
            fetched["runtime_overrides"]["segment_super_priority_instance_settings"][qualified_uid],
            {"segments": [93, 94]},
        )
        self.assertEqual(
            fetched["runtime_overrides"]["segment_priority_instance_settings"][qualified_uid],
            {"segments": [23, 86]},
        )

    def test_nested_desired_state_preserves_materialized_plugin_catalog(self) -> None:
        uid = "alex-personal.sales-snap.ru"
        materialized_catalog = {
            uid: [
                {
                    "operation_key": "mauticwarmupmailbundle:7:warmupmail:update",
                    "plugin_uid": "mauticwarmupmailbundle:7",
                    "operation": "warmupmail:update",
                    "command": "mautic:warmupmail:update",
                    "interval_sec": 60,
                }
            ]
        }
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {
                "plugin_operations": materialized_catalog,
                "scheduler_host_max_parallel": 2,
            },
            "desired_state": {
                "revision": 205,
                "runtime_overrides": {
                    "plugin_operations": {},
                    "scheduler_host_max_parallel": 8,
                },
            },
        }
        identity = {
            "effective_hostname": "alex-personal",
            "effective_mcc_host_name": "alex-personal",
            "local_hostname": "alex-personal",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[uid])

        self.assertEqual(fetched["runtime_overrides"]["plugin_operations"], materialized_catalog)
        self.assertEqual(fetched["runtime_overrides"]["scheduler_host_max_parallel"], 8)

    def test_nested_desired_state_preserves_derived_patch_inventory_catalog(self) -> None:
        uid = "testdrive7.sales-snap.com"
        patch_catalog = {
            "schema": "mcd-patch-inventory-catalog-v1",
            "revision": 876895199932553508,
            "sha256": "5d3a9137" + "0" * 56,
            "packages": [
                {
                    "id": "M7-IMPORT-TAG-DETACH",
                    "package_fingerprint": "a" * 64,
                    "applicability": {"mautic_versions": ["7.2.3"], "install_types": ["composer"]},
                    "signatures": {"vulnerable": [], "fixed": []},
                }
            ],
        }
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {
                "patch_inventory_catalog": patch_catalog,
                "scheduler_host_max_parallel": 2,
            },
            "desired_state": {
                "revision": 206,
                "runtime_overrides": {"scheduler_host_max_parallel": 8},
            },
        }
        identity = {
            "effective_hostname": "host-46-224-209-196",
            "effective_mcc_host_name": "host-46-224-209-196",
            "local_hostname": "host-46-224-209-196",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[uid])

        self.assertEqual(fetched["runtime_overrides"]["patch_inventory_catalog"], patch_catalog)
        self.assertEqual(fetched["runtime_overrides"]["scheduler_host_max_parallel"], 8)

    def test_nested_desired_state_preserves_explicit_empty_patch_inventory_catalog(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        response = {
            "status": "ok",
            "runtime_overrides": {"patch_inventory_catalog": {}},
            "desired_state": {
                "revision": 207,
                "runtime_overrides": {
                    "patch_inventory_catalog": {"revision": 1, "packages": [{"id": "stale"}]},
                },
            },
        }
        identity = {
            "effective_hostname": "host-46-224-209-196",
            "effective_mcc_host_name": "host-46-224-209-196",
            "local_hostname": "host-46-224-209-196",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=[])

        self.assertEqual(fetched["runtime_overrides"]["patch_inventory_catalog"], {})

    def test_instance_state_uses_uid_and_reapplies_after_root_move(self) -> None:
        inst = SimpleNamespace(
            instance_uid="app.sales-snap.com",
            root="/var/www/old/public_html",
            name="app",
            primary_domain="app.sales-snap.com",
            domains=["app.sales-snap.com"],
        )
        states = instance_desired_states(
            {
                "segment_whitelist_instance_settings": {
                    "/var/www/old/public_html": {"segment_whitelist": [86]},
                },
                "segment_recurring_priority_v1": {
                    "/var/www/old/public_html": {"segments": [{"id": 86, "max_interval_sec": 60}]},
                },
            },
            [inst],
        )
        self.assertEqual(states["app.sales-snap.com"]["segment_whitelist_instance_settings"]["segment_whitelist"], [86])
        self.assertEqual(states["app.sales-snap.com"]["segment_recurring_priority_v1"]["segments"][0]["id"], 86)
        merged = merge_instance_desired_states(
            {},
            {
                "app.sales-snap.com": {
                    "runtime_overrides": states["app.sales-snap.com"],
                    "revision": 1,
                }
            },
        )
        self.assertEqual(
            merged["segment_whitelist_instance_settings"]["app.sales-snap.com"]["segment_whitelist"],
            [86],
        )
        self.assertEqual(
            merged["segment_recurring_priority_v1"]["app.sales-snap.com"]["segments"][0]["max_interval_sec"],
            60,
        )

    def test_canonical_desired_state_matches_legacy_local_inventory_uid_and_acks_canonical_uid(self) -> None:
        inst = SimpleNamespace(
            instance_uid="electronic.sales-snap.com",
            root="/var/www/electronic/public_html",
            name="electronic.sales-snap.com",
            primary_domain="electronic.sales-snap.com",
            domains=["electronic.sales-snap.com"],
        )
        canonical_uid = "electronic.sales-snap.com@MauticFarm-02"
        states = instance_desired_states(
            {
                "segment_recurring_priority_v1": {
                    canonical_uid: {"segments": [{"id": 86, "max_interval_sec": 60}]},
                }
            },
            [inst],
        )

        self.assertEqual(list(states), [canonical_uid])
        self.assertEqual(states[canonical_uid]["segment_recurring_priority_v1"]["segments"][0]["id"], 86)

    def test_empty_authoritative_instance_state_removes_unset_override_only_for_that_uid(self) -> None:
        merged = merge_instance_desired_states(
            {
                "segment_recurring_priority_v1": {
                    "medtradcom.sales-snap.ru": {"segments": [{"id": 5, "max_interval_sec": 60}]},
                    "other.sales-snap.ru": {"segments": [{"id": 7, "max_interval_sec": 60}]},
                }
            },
            {"medtradcom.sales-snap.ru": {"runtime_overrides": {}, "revision": 2}},
        )

        self.assertEqual(
            merged["segment_recurring_priority_v1"],
            {"other.sales-snap.ru": {"segments": [{"id": 7, "max_interval_sec": 60}]}},
        )

    def test_empty_qualified_instance_state_removes_stale_bare_uid_override(self) -> None:
        merged = merge_instance_desired_states(
            {
                "segment_recurring_priority_v1": {
                    "medtradcom.sales-snap.ru": {"segments": [{"id": 5, "max_interval_sec": 60}]},
                }
            },
            {"medtradcom.sales-snap.ru@alex-personal": {"runtime_overrides": {}, "revision": 2}},
        )

        self.assertNotIn("segment_recurring_priority_v1", merged)

    def test_removed_stable_runtime_key_is_deleted_from_local_config(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-maxi"\n\n[runtime]\n'
                'segment_recurring_priority_v1 = { "medtradcom.sales-snap.ru" = { segments = [{ id = 5, max_interval_sec = 60 }] } }\n',
                encoding="utf-8",
            )

            changed_path, changed = remove_runtime_values(
                str(path),
                {"segment_recurring_priority_v1"},
            )

            self.assertTrue(changed)
            self.assertEqual(changed_path, str(path))
            self.assertNotIn("segment_recurring_priority_v1", path.read_text(encoding="utf-8"))

            rebased = load_config(str(path), allow_recover_from_mcc=False)
            applied = apply_remote_overrides(rebased, {})
            self.assertEqual(applied["config"].segment_recurring_priority_v1, {})

    def test_authoritative_instance_clear_survives_legacy_file_and_restart(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-maxi"\n\n[runtime]\n'
                'segment_recurring_priority_v1 = { "medtradcom.sales-snap.ru" = { segments = [{ id = 5, max_interval_sec = 60 }] } }\n',
                encoding="utf-8",
            )
            legacy = load_config(str(path), allow_recover_from_mcc=False)
            self.assertIn("segment_recurring_priority_v1", local_runtime_overrides(legacy))

            desired = merge_instance_desired_states(
                {},
                {"medtradcom.sales-snap.ru@alex-personal": {"runtime_overrides": {}, "revision": 2}},
            )
            self.assertEqual(desired, {})
            daemon._remove_absent_stable_runtime_from_config(legacy, desired)
            reloaded = load_config(str(path), allow_recover_from_mcc=False)
            effective = apply_remote_overrides(reloaded, desired)["config"]

            self.assertNotIn("segment_recurring_priority_v1", local_runtime_overrides(reloaded))
            self.assertEqual(effective.segment_recurring_priority_v1, {})
            self.assertEqual(
                load_config(str(path), allow_recover_from_mcc=False).segment_recurring_priority_v1,
                {},
            )

    def test_failed_empty_instance_ack_retries_after_restart(self) -> None:
        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        cfg = SimpleNamespace()
        uid = "medtradcom.sales-snap.ru@alex-personal"
        rows = {uid: {"revision": 2, "runtime_overrides": {}}}
        store = MemoryStore()
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            side_effect=[{"status": "error", "reason": "temporary_network_error"}, {"status": "ok"}],
        ) as acknowledge:
            failed = acknowledge_desired_runtime_states(
                cfg, store, desired_state=None, host_runtime={},
                instance_states=rows, runtime_fingerprint="aggregate",
            )
            self.assertEqual(len(failed), 1)
            self.assertNotIn("mcc_runtime_acknowledged", store.values)

            restarted = MemoryStore(store.values)
            self.assertEqual(
                acknowledge_desired_runtime_states(
                    cfg, restarted, desired_state=None, host_runtime={},
                    instance_states=rows, runtime_fingerprint="aggregate",
                ),
                [],
            )
            self.assertEqual(
                restarted.values["mcc_runtime_acknowledged"]["instances"][uid],
                {
                    "scope_key": uid,
                    "revision": 2,
                    "content_sha256": overrides_fingerprint({}),
                    "agent_version": __version__,
                    "ack_schema": "mcd-runtime-key-observation-v1",
                },
            )
            acknowledge_desired_runtime_states(
                cfg, restarted, desired_state=None, host_runtime={},
                instance_states=rows, runtime_fingerprint="aggregate",
            )
            self.assertEqual(acknowledge.call_count, 2)
            self.assertEqual(acknowledge.call_args.kwargs["revision"], 2)
            self.assertEqual(
                acknowledge.call_args.kwargs["observed"]["content_sha256"],
                overrides_fingerprint({}),
            )

    def test_new_host_revision_is_acked_even_when_value_is_unchanged(self) -> None:
        store = SimpleNamespace(values={})
        store.get_runtime_sync = lambda key: store.values.get(key)
        store.put_runtime_sync = lambda key, value: store.values.__setitem__(key, dict(value))
        cfg = SimpleNamespace()
        with patch("mcd_agent.runtime_overrides.acknowledge_runtime_state", return_value={"status": "ok"}) as acknowledge:
            for revision in (3, 4, 4):
                acknowledge_desired_runtime_states(
                    cfg, store,
                    desired_state={"scope_key": "test-host", "revision": revision},
                    host_runtime={}, instance_states={}, runtime_fingerprint="aggregate",
                )
        self.assertEqual(acknowledge.call_count, 2)
        self.assertEqual(store.values["mcc_runtime_acknowledged"]["host"]["revision"], 4)

    def test_special_rings_map_to_generic_instance_lanes_and_ack_exact_revision(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        uid = "generic.sales-snap.com@MauticFarm-02"
        special = {
            "priority": [],
            "super_priority": {"segments": [101, 102], "slots_override": 1},
        }
        states = {uid: {"revision": 5, "runtime_overrides": {"segment_special_rings_v1": special}}}
        merged = merge_instance_desired_states({}, states)

        self.assertNotIn("segment_special_rings_v1", merged)
        self.assertEqual(
            merged["segment_priority_instance_settings"][uid],
            {"segments": []},
        )
        self.assertEqual(
            merged["segment_super_priority_instance_settings"][uid],
            {"segments": [101, 102], "slots_override": 1},
        )

        from tempfile import TemporaryDirectory
        from pathlib import Path

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg = load_config(str(path), allow_recover_from_mcc=False)
            applied = apply_remote_overrides(cfg, merged)

        effective = applied["config"]
        inst = SimpleNamespace(instance_uid=uid, root="/var/www/generic/public_html")
        self.assertEqual(
            daemon._segment_priority_effective_setting(effective, inst),
            set(),
        )
        self.assertEqual(
            daemon._segment_super_priority_effective_setting(effective, inst),
            {101, 102},
        )
        self.assertEqual(
            daemon._segment_static_lane_parallel_limit(effective, inst, super_priority=True),
            1,
        )
        self.assertNotIn("segment_special_rings_v1", applied["unsupported_keys"])

        store = MemoryStore()
        cfg_for_ack = SimpleNamespace(
            mcc_url="https://mcc.example",
            mcc_token="token",
            profile_name="farm-hiload",
            segment_priority_instance_settings={uid: {"segments": []}},
            segment_super_priority_instance_settings={
                uid: {"segments": [101, 102], "slots_override": 1}
            },
        )
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg_for_ack,
                store,
                desired_state=None,
                host_runtime={},
                instance_states=states,
                runtime_fingerprint="aggregate",
            )

        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_args.kwargs["revision"], 5)
        self.assertEqual(acknowledge.call_args.kwargs["status"], "applied")
        self.assertEqual(
            store.values["mcc_runtime_acknowledged"]["instances"][uid]["revision"],
            5,
        )

    def test_unknown_special_ring_shape_is_rejected_without_applied_revision(self) -> None:
        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        uid = "generic.sales-snap.com@MauticFarm-02"
        states = {
            uid: {
                "revision": 6,
                "runtime_overrides": {"segment_special_rings_v1": {"super_priority": {"bad": "shape"}}},
            }
        }
        store = MemoryStore()
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge:
            failures = acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state=None,
                host_runtime={},
                instance_states=states,
                runtime_fingerprint="aggregate",
            )

        self.assertEqual(failures, [])
        self.assertEqual(acknowledge.call_args.kwargs["status"], "rejected")
        observed = acknowledge.call_args.kwargs["observed"]["runtime"]
        self.assertEqual(set(observed["keys"]), {"segment_special_rings_v1"})
        self.assertEqual(set(observed["effective_runtime"]), set(observed["keys"]))

    def test_special_ring_validation_does_not_drop_bad_ids_or_unknown_fields(self) -> None:
        self.assertIsNone(
            normalize_segment_special_rings(
                {"priority": [101, "not-an-id"], "super_priority": []}
            )
        )
        self.assertIsNone(
            normalize_segment_special_rings(
                {"priority": {"segments": [101], "future_key": True}, "super_priority": []}
            )
        )

    def test_runtime_lww_mcd_newer_wins_over_mcc_even_when_mcc_revision_is_higher(self) -> None:
        local_metadata = daemon._runtime_metadata_empty()
        remote_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=200.0, revision=3, event_id="mcd:200"
            ),
        )
        daemon._runtime_metadata_set(
            remote_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcc", updated_at=100.0, revision=99, event_id="mcc:100"
            ),
        )

        resolved = daemon._resolve_runtime_snapshots(
            {"scheduler_host_max_parallel": 12},
            {"scheduler_host_max_parallel": 4},
            local_metadata,
            remote_metadata,
        )
        self.assertEqual(resolved["runtime"]["scheduler_host_max_parallel"], 12)
        self.assertIn(("host", "scheduler_host_max_parallel", ""), resolved["local_wins"])

    def test_explicit_plugin_catalog_replaces_stale_local_catalog_during_lww(self) -> None:
        stale_catalog = {
            "alex-personal.sales-snap.ru": [
                {
                    "operation_key": "mauticmailrupostmasterbundle:7:postmaster_sync",
                    "bundle": "MauticMailRuPostmasterBundle",
                }
            ]
        }
        current_catalog = {
            "alex-personal.sales-snap.ru": [
                *stale_catalog["alex-personal.sales-snap.ru"],
                {
                    "operation_key": "warmupmail:update",
                    "bundle": "MauticWarmupMailBundle",
                    "operation": {
                        "id": "update",
                        "mode": "scheduled",
                        "command": {
                            "runner": "mautic_console",
                            "name": "mautic:warmupmail:update",
                        },
                    },
                },
            ]
        }
        response = {
            "desired_state": {
                "revision": 5,
                "updated_at": 100.0,
                "runtime_overrides": {"plugin_operations": current_catalog},
            }
        }
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            "plugin_operations",
            daemon._runtime_metadata_stamp(
                source="mcd",
                updated_at=500.0,
                revision=99,
                event_id="mcd:stale-catalog",
            ),
        )
        remote_metadata = daemon._runtime_metadata_from_response(
            response,
            {"plugin_operations": current_catalog},
            {"plugin_operations": stale_catalog},
        )

        resolved = daemon._resolve_runtime_snapshots(
            {"plugin_operations": stale_catalog},
            {"plugin_operations": current_catalog},
            local_metadata,
            remote_metadata,
            remote_authoritative_keys=daemon._runtime_response_authoritative_declaration_keys(
                response
            ),
        )

        self.assertEqual(resolved["runtime"]["plugin_operations"], current_catalog)
        self.assertIn(("host", "plugin_operations", ""), resolved["remote_wins"])
        self.assertNotIn(("host", "plugin_operations", ""), resolved["local_push"])

    def test_patch_catalog_bypasses_unrelated_v3_conflict_in_legacy_snapshot(self) -> None:
        stale_catalog = {
            "schema": "mcd-patch-inventory-catalog-v1",
            "revision": 876895199932553508,
            "sha256": "sha256:" + "2c6bfb" + "0" * 58,
            "patches": [{"id": "M7-OLD", "package_fingerprint": "a" * 64}],
        }
        current_catalog = {
            "schema": "mcd-patch-inventory-catalog-v1",
            "revision": 421831210438474020,
            "sha256": "sha256:" + "74830c" + "0" * 58,
            "patches": [
                {
                    "id": "M7-USER-PREFERENCES-NULL-NORMALIZATION",
                    "package_fingerprint": "5f54958ee0f380799a0ecddea1323ddf55c4f53ed8365db31b9eb7730c4efe5c",
                }
            ],
        }
        response = {
            "status": "ok",
            "delivery_mode": "legacy_snapshot",
            "runtime_overrides": {
                "patch_inventory_catalog": current_catalog,
                "jobs_max_workers": 8,
            },
            "desired_state": {
                "revision": 44,
                "updated_at": 100.0,
                "runtime_overrides": {"jobs_max_workers": 8},
            },
        }
        cfg = SimpleNamespace(mcc_url="https://mcc.example", mcc_token="token")
        identity = {
            "effective_hostname": "host-46-224-209-196",
            "effective_mcc_host_name": "host-46-224-209-196",
            "local_hostname": "host-46-224-209-196",
            "configured_host_name": "",
        }
        with patch(
            "mcd_agent.runtime_overrides.resolve_agent_identity",
            return_value=identity,
        ), patch("mcd_agent.runtime_overrides._post_json", return_value=response):
            fetched = fetch_runtime_overrides(cfg, instance_uids=["default7c"])

        self.assertEqual(
            fetched["runtime_overrides"]["patch_inventory_catalog"],
            current_catalog,
        )
        conflict = {
            "base": {"jobs_max_workers": 4},
            "central": {"jobs_max_workers": 8},
            "host": {"jobs_max_workers": 6},
            "conflicts": [
                {
                    "scope": "host",
                    "keys": ["jobs_max_workers"],
                    "base": {"jobs_max_workers": 4},
                    "central": {"jobs_max_workers": 8},
                    "host": {"jobs_max_workers": 6},
                }
            ],
        }
        local_runtime = {
            "patch_inventory_catalog": stale_catalog,
            "jobs_max_workers": 6,
        }
        conflict_safe = daemon._runtime_sync_v3_conflict_safe_runtime_from_central(
            conflict,
            fetched["runtime_overrides"],
            local_runtime,
        )
        self.assertEqual(conflict_safe["jobs_max_workers"], 6)
        self.assertEqual(conflict_safe["patch_inventory_catalog"], current_catalog)

        local_metadata = daemon._runtime_metadata_empty()
        for key in local_runtime:
            daemon._runtime_metadata_set(
                local_metadata,
                "host",
                key,
                daemon._runtime_metadata_stamp(
                    source="mcd",
                    revision=99,
                    updated_at=500.0,
                    event_id=f"mcd:pending:{key}",
                ),
            )
        remote_metadata = daemon._runtime_metadata_from_response(
            fetched,
            conflict_safe,
            local_runtime,
        )
        remote_metadata = daemon._runtime_sync_v3_conflict_safe_metadata(
            conflict,
            remote_metadata,
        )
        resolved = daemon._resolve_runtime_snapshots(
            local_runtime,
            conflict_safe,
            local_metadata,
            remote_metadata,
            remote_authoritative_keys=daemon._runtime_response_authoritative_declaration_keys(
                fetched
            ),
        )

        self.assertEqual(resolved["runtime"]["jobs_max_workers"], 6)
        self.assertEqual(
            resolved["runtime"]["patch_inventory_catalog"],
            current_catalog,
        )
        self.assertIn(("host", "patch_inventory_catalog", ""), resolved["remote_wins"])
        self.assertNotIn(("host", "patch_inventory_catalog", ""), resolved["local_push"])

    def test_explicit_empty_patch_catalog_is_authoritative_declaration(self) -> None:
        response = {
            "runtime_overrides": {"patch_inventory_catalog": {}},
            "desired_state": {"revision": 45, "runtime_overrides": {}},
        }
        self.assertEqual(
            daemon._runtime_response_authoritative_declaration_keys(response),
            {"patch_inventory_catalog"},
        )

    def test_runtime_lww_mcc_newer_wins_and_offline_updated_at_is_primary(self) -> None:
        local_metadata = daemon._runtime_metadata_empty()
        remote_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "instance",
            "segment_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=300.0, revision=1, event_id="mcd:offline"
            ),
            "app.example.test",
        )
        daemon._runtime_metadata_set(
            remote_metadata,
            "instance",
            "segment_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcc", updated_at=200.0, revision=50, event_id="mcc:offline"
            ),
            "app.example.test@farm-a",
        )
        resolved = daemon._resolve_runtime_snapshots(
            {
                "segment_priority_instance_settings": {
                    "app.example.test": {"segments": [101]}
                }
            },
            {
                "segment_priority_instance_settings": {
                    "app.example.test@farm-a": {"segments": [202]}
                }
            },
            local_metadata,
            remote_metadata,
        )
        self.assertEqual(
            resolved["runtime"]["segment_priority_instance_settings"]["app.example.test"],
            {"segments": [101]},
        )

        daemon._runtime_metadata_set(
            remote_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcc", updated_at=20.0, revision=8, event_id="mcc:newer"
            ),
        )
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=10.0, revision=100, event_id="mcd:older"
            ),
        )
        newer_remote = daemon._resolve_runtime_snapshots(
            {"scheduler_host_max_parallel": 12},
            {"scheduler_host_max_parallel": 4},
            local_metadata,
            remote_metadata,
        )
        self.assertEqual(newer_remote["runtime"]["scheduler_host_max_parallel"], 4)

    def test_explicit_newer_remote_tombstone_wins_but_stale_absence_does_not_delete(self) -> None:
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=10.0, revision=1, event_id="mcd:old"
            ),
        )
        stale = daemon._resolve_runtime_snapshots(
            {"scheduler_host_max_parallel": 12},
            {},
            local_metadata,
            daemon._runtime_metadata_empty(),
        )
        self.assertEqual(stale["runtime"]["scheduler_host_max_parallel"], 12)
        self.assertFalse(stale["remote_tombstones"])

        remote_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            remote_metadata,
            "host",
            "scheduler_host_max_parallel",
            daemon._runtime_metadata_stamp(
                source="mcc",
                updated_at=20.0,
                revision=2,
                event_id="mcc:delete",
                tombstone=True,
            ),
        )
        deleted = daemon._resolve_runtime_snapshots(
            {"scheduler_host_max_parallel": 12},
            {},
            local_metadata,
            remote_metadata,
        )
        self.assertNotIn("scheduler_host_max_parallel", deleted["runtime"])
        self.assertIn(("host", "scheduler_host_max_parallel", ""), deleted["remote_tombstones"])

    def test_desired_state_metadata_falls_back_to_response_timestamp(self) -> None:
        uid = "electronic.sales-snap.com@MauticFarm-02"
        runtime = {
            "segment_super_priority_instance_settings": {
                uid: {"segments": [93, 94]},
            },
        }
        response = {
            "updated_at": "2026-11-05 10:28:44",
            "desired_state": {
                "revision": 204,
                "updated_at": None,
                "runtime_overrides": runtime,
            },
        }
        remote_metadata = daemon._runtime_metadata_from_response(response, runtime, {})
        stamp = daemon._runtime_metadata_get(
            remote_metadata,
            "instance",
            "segment_super_priority_instance_settings",
            uid,
        )
        self.assertIsNotNone(stamp)
        self.assertGreater(stamp["updated_at"], 0)
        self.assertEqual(stamp["revision"], 204)

        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "instance",
            "segment_super_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcd",
                updated_at=1793090529.0,
                revision=7134,
                event_id="mcd:7134",
                tombstone=True,
            ),
            uid,
        )
        resolved = daemon._resolve_runtime_snapshots(
            {},
            runtime,
            local_metadata,
            remote_metadata,
        )
        self.assertEqual(
            resolved["runtime"]["segment_super_priority_instance_settings"][uid],
            {"segments": [93, 94]},
        )
        self.assertFalse(resolved["local_push"])

    def test_pending_local_delta_baseline_advances_independent_remote_winner(self) -> None:
        uid = "electronic.sales-snap.com@MauticFarm-02"
        local_uid = "message.sales-snap.com@MauticFarm-02"
        baseline = {
            "segment_super_priority_instance_settings": {uid: {"segments": []}},
            "plugin_operation_instance_settings": {local_uid: {"enabled": False}},
        }
        current = {
            **baseline,
            "plugin_operation_instance_settings": {local_uid: {"enabled": True}},
        }
        remote = {
            "segment_super_priority_instance_settings": {uid: {"segments": [93, 94]}},
            "plugin_operation_instance_settings": {local_uid: {"enabled": False}},
        }
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "instance",
            "plugin_operation_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=100.0, revision=1, event_id="mcd:local"
            ),
            local_uid,
        )
        remote_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            remote_metadata,
            "instance",
            "segment_super_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcc", updated_at=200.0, revision=204, event_id="mcc:electronic"
            ),
            uid,
        )
        resolution = daemon._resolve_runtime_snapshots(
            current,
            remote,
            local_metadata,
            remote_metadata,
        )
        self.assertIn(
            ("instance", "plugin_operation_instance_settings", local_uid),
            resolution["local_push"],
        )
        self.assertIn(
            ("instance", "segment_super_priority_instance_settings", uid),
            resolution["remote_wins"],
        )

        previous = daemon._runtime_reconciliation_previous(
            baseline,
            current,
            remote,
            resolution,
        )
        self.assertEqual(
            previous["segment_super_priority_instance_settings"][uid],
            {"segments": [93, 94]},
        )
        self.assertNotIn("plugin_operation_instance_settings", previous)

    def test_newer_remote_winner_removes_stale_pending_local_delta(self) -> None:
        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        uid = "electronic.sales-snap.com@MauticFarm-02"
        current = {
            "campaign_super_priority_instance_settings": {
                uid: {"campaigns": [78]},
            },
        }
        remote = {
            "campaign_super_priority_instance_settings": {
                uid: {"campaigns": [78, 60]},
            },
        }
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "instance",
            "campaign_super_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=100.0, revision=1, event_id="mcd:old"
            ),
            uid,
        )
        remote_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            remote_metadata,
            "instance",
            "campaign_super_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcc", updated_at=200.0, revision=210, event_id="mcc:new"
            ),
            uid,
        )
        resolution = daemon._resolve_runtime_snapshots(
            current,
            remote,
            local_metadata,
            remote_metadata,
        )
        store = MemoryStore(
            {
                "local_runtime": {},
                daemon._LOCAL_RUNTIME_PUSH_PENDING_KEY: {"previous": {}, "current": current},
            }
        )

        remains_pending = daemon._reconcile_pending_local_runtime_after_remote(
            store,
            current_local_runtime=current,
            remote_runtime=remote,
            resolution=resolution,
            local_metadata=local_metadata,
        )

        self.assertFalse(remains_pending)
        self.assertIsNone(daemon._read_local_runtime_push_pending(store))
        self.assertEqual(store.values["local_runtime"], resolution["runtime"])
        self.assertEqual(
            store.values["local_runtime"]["campaign_super_priority_instance_settings"][uid]["campaigns"],
            [78, 60],
        )

    def test_runtime_metadata_and_recovered_instance_row_survive_restart_and_push_once(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        row = {"segments": [101], "slots_override": 1}
        local_before_update = {
            "segment_priority_instance_settings": {
                "app.example.test@farm-a": row,
            }
        }
        install = SimpleNamespace(
            instance_uid="app.example.test",
            root="/var/www/app/public",
            name="app",
            primary_domain="app.example.test",
            domains=["app.example.test"],
        )

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg = load_config(str(path), allow_recover_from_mcc=False)
            store = MemoryStore({"local_runtime": local_before_update, "mcc_runtime": {}})

            baseline, _ = daemon._initialize_local_runtime_baseline(cfg, store)
            self.assertEqual(baseline, {})
            self.assertIsNotNone(daemon._read_local_runtime_push_pending(store))
            recovered_cfg = load_config(str(path), allow_recover_from_mcc=False)
            recovered = local_runtime_overrides(recovered_cfg)
            self.assertEqual(
                recovered["segment_priority_instance_settings"]["app.example.test@farm-a"],
                row,
            )

            accepted = {
                "status": "ok",
                "desired_state": {"revision": 4},
                "runtime_overrides": {},
                "instance_desired_states": {
                    "app.example.test@farm-a": {"revision": 2, "runtime_overrides": {}}
                },
            }
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value={
                "status": "ok",
                "runtime_overrides": {},
                "instance_desired_states": {},
                "desired_state": {"revision": 3},
            }), patch("mcd_agent.daemon.push_runtime_overrides", return_value=accepted) as push:
                result = daemon._push_local_runtime_change(
                    cfg,
                    {},
                    recovered,
                    [install],
                    desired_revision=3,
                    instance_revisions={},
                    runtime_metadata=store.get_runtime_sync(daemon._LOCAL_RUNTIME_METADATA_KEY),
                )
            self.assertEqual(result["status"], "ok")
            self.assertEqual(push.call_count, 1)
            self.assertIn(
                "runtime_change_metadata",
                push.call_args.kwargs,
            )
            self.assertTrue(
                daemon._store_desired_runtime_push_result(
                    store,
                    accepted,
                    accepted_runtime=recovered,
                    runtime_metadata=store.get_runtime_sync(daemon._LOCAL_RUNTIME_METADATA_KEY),
                )
            )
            store.put_runtime_sync("local_runtime", recovered)
            daemon._clear_local_runtime_push_pending(store)
            restarted = load_config(str(path), allow_recover_from_mcc=False)
            restarted_baseline, _ = daemon._initialize_local_runtime_baseline(restarted, store)
            self.assertEqual(restarted_baseline, recovered)
            self.assertIsNone(daemon._read_local_runtime_push_pending(store))
            self.assertEqual(
                store.get_runtime_sync(daemon._LOCAL_RUNTIME_METADATA_KEY)["schema"],
                daemon._RUNTIME_METADATA_SCHEMA,
            )
            self.assertEqual(push.call_count, 1)

    def test_restart_bootstrap_reads_fresh_mcc_row_before_classifying_local_absence(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        qualified_uid = "app.example.test@farm-a"
        desired_runtime = {
            "segment_priority_instance_settings": {
                qualified_uid: {"segments": [7], "slots_override": 1}
            },
            "segment_super_priority_instance_settings": {
                qualified_uid: {"segments": [8, 9], "slots_override": 1}
            },
        }
        response = {
            "status": "ok",
            "runtime_overrides": {},
            "instance_desired_states": {
                qualified_uid: {
                    "revision": 4,
                    "updated_at": 200.0,
                    "runtime_overrides": {
                        "segment_priority_instance_settings": {"segments": [7], "slots_override": 1},
                        "segment_super_priority_instance_settings": {
                            "segments": [8, 9],
                            "slots_override": 1,
                        },
                    },
                }
            },
            "desired_state": {"revision": 12, "updated_at": 200.0},
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            cfg = SimpleNamespace(
                config_file_path=str(path),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            store = MemoryStore(
                {
                    # This is the accepted local state before the simulated
                    # restart; the mutable file itself is intentionally empty.
                    "local_runtime": desired_runtime,
                    "mcc_runtime": {},
                }
            )
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response) as fetch:
                status = daemon._bootstrap_remote_runtime_before_local_baseline(
                    cfg,
                    store,
                    ["app.example.test"],
                )
            self.assertEqual(status, "applied")
            self.assertEqual(fetch.call_count, 1)

            restarted = load_config(str(path), allow_recover_from_mcc=False)
            persisted = local_runtime_overrides(restarted)
            self.assertEqual(persisted, desired_runtime)
            baseline, _ = daemon._initialize_local_runtime_baseline(restarted, store)
            self.assertEqual(baseline, desired_runtime)
            self.assertIsNone(daemon._read_local_runtime_push_pending(store))
            self.assertEqual(store.get_runtime_sync("mcc_runtime"), desired_runtime)

    def test_runtime_loss_restores_complete_mcc_snapshot_not_only_stable_keys(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        desired_runtime = {
            "segment_full_scan_interval_sec": 47,
            "segment_priority_parallel_idle": 0,
            "scheduler_elastic_slots_enabled": False,
            "db_watchdog": {},
        }
        response = {
            "status": "ok",
            "runtime_overrides": desired_runtime,
            "desired_state": {
                "revision": 202,
                "updated_at": 600.0,
                "runtime_overrides": desired_runtime,
            },
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            # Simulate an arbitrary local runtime loss, not an operator edit:
            # MCC remains the complete source of settings.
            path.write_text('[profile]\nname = "custom"\n', encoding="utf-8")
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            store = MemoryStore()
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response):
                status = daemon._bootstrap_remote_runtime_before_local_baseline(cfg, store, [])

            self.assertEqual(status, "applied")
            restored = local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))
            self.assertEqual(restored, desired_runtime)
            self.assertEqual(store.get_runtime_sync("local_runtime"), desired_runtime)

    def test_explicit_poll_control_applies_instance_map_and_acks_without_scheduler_pass(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        desired = {
            "campaign_super_priority_instance_settings": {
                "electronic": {"campaigns": [82, 83]},
            },
        }
        instance_runtime = {
            "campaign_super_priority_instance_settings": {"campaigns": [82, 83]},
        }
        response = {
            "status": "ok",
            "runtime_overrides": {},
            "desired_state": {
                "scope_key": "Farm-02",
                "revision": 222,
                "updated_at": 700.0,
                "runtime_overrides": {},
            },
            "instance_desired_states": {
                "electronic": {
                    "revision": 12,
                    "updated_at": 700.0,
                    "runtime_overrides": instance_runtime,
                },
            },
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "custom"\n[runtime]\n'
                'campaign_super_priority_instance_settings = { electronic = { campaigns = [82] } }\n',
                encoding="utf-8",
            )
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
                state_db_path=str(Path(directory) / "state.db"),
            )
            store = MemoryStore()
            install = SimpleNamespace(instance_uid="electronic")
            trigger = Path(runtime_overrides.touch_poll_trigger(cfg))
            self.assertTrue(trigger.is_file())
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response), patch(
                "mcd_agent.daemon.acknowledge_desired_runtime_states",
                return_value=[],
            ) as acknowledge:
                result = daemon._consume_explicit_runtime_poll(cfg, store, [install])

            self.assertEqual(result["status"], "applied")
            self.assertFalse(trigger.exists())
            effective = local_runtime_overrides(result["config"])
            self.assertEqual(effective, desired)
            acknowledge.assert_called_once()
            self.assertEqual(acknowledge.call_args.kwargs["desired_state"]["revision"], 222)
            self.assertEqual(
                acknowledge.call_args.kwargs["instance_states"]["electronic"]["revision"],
                12,
            )

    def test_explicit_poll_applies_newer_instance_lane_with_unrelated_local_pending(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values):
                self.values = dict(values)

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        instance_uid = "electronic.sales-snap.com@MauticFarm-02"
        local_runtime = {
            "backup_enabled": True,
            "campaign_super_priority_instance_settings": {
                instance_uid: {"campaign_super_priority": [82]},
            },
        }
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            "backup_enabled",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=800.0, revision=8, event_id="mcd:backup"
            ),
        )
        daemon._runtime_metadata_set(
            local_metadata,
            "instance",
            "campaign_super_priority_instance_settings",
            daemon._runtime_metadata_stamp(
                source="mcd", updated_at=600.0, revision=6, event_id="mcd:campaign"
            ),
            instance_uid,
        )
        response = {
            "status": "ok",
            "runtime_overrides": {
                # Required nulls are clear/inherit sentinels and must not
                # block the independent instance lane.
                "import_stall_timeout_sec": None,
                "segment_lazy_update_enabled": None,
            },
            "desired_state": {
                "scope_key": "Farm-02",
                "revision": 222,
                "updated_at": 700.0,
                "runtime_overrides": {
                    "import_stall_timeout_sec": None,
                    "segment_lazy_update_enabled": None,
                },
            },
            "instance_desired_states": {
                instance_uid: {
                    "revision": 12,
                    "updated_at": 700.0,
                    "runtime_overrides": {
                        "campaign_super_priority_instance_settings": {
                            "campaign_super_priority": [82, 83]
                        },
                    },
                },
            },
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "custom"\n[runtime]\nbackup_enabled = true\n'
                'campaign_super_priority_instance_settings = '
                '{ "electronic.sales-snap.com@MauticFarm-02" = '
                '{ campaign_super_priority = [82] } }\n',
                encoding="utf-8",
            )
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
                state_db_path=str(Path(directory) / "state.db"),
            )
            store = MemoryStore(
                {
                    "local_runtime": {
                        "campaign_super_priority_instance_settings": {
                            instance_uid: {"campaign_super_priority": [82]},
                        },
                    },
                    "local_runtime_push_pending": {
                        "previous": {
                            "campaign_super_priority_instance_settings": {
                                instance_uid: {"campaign_super_priority": [82]},
                            },
                        },
                        "current": local_runtime,
                    },
                    "local_runtime_metadata": local_metadata,
                }
            )
            install = SimpleNamespace(instance_uid=instance_uid)
            trigger = Path(runtime_overrides.touch_poll_trigger(cfg))
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response), patch(
                "mcd_agent.daemon.acknowledge_desired_runtime_states",
                return_value=[],
            ) as acknowledge:
                result = daemon._consume_explicit_runtime_poll(cfg, store, [install])

            self.assertEqual(result["status"], "applied")
            self.assertFalse(trigger.exists())
            effective = local_runtime_overrides(result["config"])
            self.assertEqual(
                effective["campaign_super_priority_instance_settings"],
                {instance_uid: {"campaign_super_priority": [82, 83]}},
            )
            self.assertTrue(effective["backup_enabled"])
            self.assertNotIn("import_stall_timeout_sec", effective)
            pending = daemon._read_local_runtime_push_pending(store)
            self.assertIsNotNone(pending)
            self.assertEqual(
                pending["current"]["campaign_super_priority_instance_settings"],
                {instance_uid: {"campaign_super_priority": [82, 83]}},
            )
            self.assertTrue(pending["current"]["backup_enabled"])
            acknowledge.assert_called_once()
            self.assertEqual(acknowledge.call_args.kwargs["desired_state"]["revision"], 222)

    def test_runtime_poll_full_snapshot_is_required_for_nonstable_mcc_winner(self) -> None:
        self.assertTrue(
            daemon._runtime_resolution_needs_full_snapshot(
                {"remote_wins": [("host", "db_watchdog", "")]},
                recover_after_update=False,
            )
        )
        self.assertFalse(
            daemon._runtime_resolution_needs_full_snapshot(
                {"remote_wins": [("host", "backup_enabled", "")]},
                recover_after_update=False,
            )
        )

    def test_required_null_runtime_clear_removes_legacy_empty_toml_value(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self):
                self.values = {}

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        response = {
            "status": "ok",
            "runtime_overrides": {"segment_lazy_update_enabled": None},
            "desired_state": {
                "revision": 202,
                "updated_at": 700.0,
                "runtime_overrides": {"segment_lazy_update_enabled": None},
            },
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "custom"\n\n[runtime]\n'
                'segment_lazy_update_enabled = ""\n',
                encoding="utf-8",
            )
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response):
                status = daemon._bootstrap_remote_runtime_before_local_baseline(
                    cfg,
                    MemoryStore(),
                    [],
                )

            self.assertEqual(status, "applied")
            self.assertNotIn("segment_lazy_update_enabled", path.read_text(encoding="utf-8"))
            reloaded = load_config(str(path), allow_recover_from_mcc=False)
            self.assertFalse(reloaded.segment_lazy_update_enabled)
            self.assertNotIn("segment_lazy_update_enabled", local_runtime_overrides(reloaded))

    def test_newer_valid_local_runtime_value_wins_over_older_remote_clear(self) -> None:
        key = "segment_lazy_update_enabled"
        local_runtime = {key: True}
        local_metadata = daemon._runtime_metadata_empty()
        daemon._runtime_metadata_set(
            local_metadata,
            "host",
            key,
            daemon._runtime_metadata_stamp(
                source="mcd",
                updated_at=900.0,
                revision=203,
                event_id="mcd:203",
            ),
        )
        response = {
            "runtime_overrides": {key: None},
            "desired_state": {
                "revision": 202,
                "updated_at": 700.0,
                "runtime_overrides": {key: None},
            },
        }
        remote_metadata = daemon._runtime_metadata_from_response(response, {}, local_runtime)
        resolved = daemon._resolve_runtime_snapshots(
            local_runtime,
            {},
            local_metadata,
            remote_metadata,
        )

        self.assertEqual(resolved["runtime"], local_runtime)
        self.assertIn(("host", key, ""), resolved["local_wins"])

    def test_post_update_bootstrap_prefers_canonical_catalog_over_reset_local_projection(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

        catalog = {
            "/var/www/neodent/public_html": [
                {
                    "operation_key": "salessnapviberbundle:5-6-7:stats_update",
                    "bundle": "SalesSnapViberBundle",
                    "operation": {
                        "id": "stats_update",
                        "mode": "scheduled",
                        "command": {"runner": "mautic_console", "name": "viber:stats:update"},
                    },
                }
            ]
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-hiload"\n\n[runtime]\nplugin_operations = {}\n',
                encoding="utf-8",
            )
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            local_metadata = daemon._runtime_metadata_empty()
            daemon._runtime_metadata_set(
                local_metadata,
                "host",
                "plugin_operations",
                daemon._runtime_metadata_stamp(
                    source="mcd",
                    updated_at=400.0,
                    revision=6984,
                    event_id="mcd:6984",
                ),
            )
            store = MemoryStore({
                "local_runtime": {"plugin_operations": {}},
                "mcc_runtime": {"plugin_operations": {}},
                "local_runtime_metadata": local_metadata,
                "mcc_runtime_metadata": local_metadata,
            })
            response = {
                "status": "ok",
                "runtime_overrides": {
                    "plugin_operations": catalog,
                    # These are valid MCC runtime settings but intentionally
                    # are not in daemon.py's ordinary stable-key projection.
                    # Post-update recovery must still materialize them.
                    "segment_full_scan_interval_sec": 47,
                    "scheduler_elastic_slots_enabled": True,
                    "db_watchdog": {"enabled": True, "max_connections": 120},
                },
                "desired_state": {
                    "revision": 201,
                    "updated_at": 500.0,
                    "runtime_overrides": {
                        "plugin_operations": catalog,
                        "segment_full_scan_interval_sec": 47,
                        "scheduler_elastic_slots_enabled": True,
                        "db_watchdog": {"enabled": True, "max_connections": 120},
                    },
                },
            }
            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response):
                status = daemon._bootstrap_remote_runtime_before_local_baseline(
                    cfg,
                    store,
                    ["neodent.sales-snap.com"],
                    recover_after_update=True,
                )
            self.assertEqual(status, "applied")
            self.assertEqual(
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))["plugin_operations"],
                catalog,
            )
            restored = local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))
            self.assertEqual(restored["segment_full_scan_interval_sec"], 47)
            self.assertTrue(restored["scheduler_elastic_slots_enabled"])
            self.assertEqual(restored["db_watchdog"], {"enabled": True, "max_connections": 120})
            self.assertEqual(store.get_runtime_sync("mcc_runtime")["plugin_operations"], catalog)

    def test_scoped_desired_state_catalog_is_materialized_when_host_envelope_omits_it(self) -> None:
        catalog = {
            "alex-personal.sales-snap.ru": [
                {
                    "operation_key": "warmupmail:update",
                    "bundle": "MauticWarmupMailBundle",
                    "operation": {
                        "id": "update",
                        "mode": "scheduled",
                        "command": {"runner": "mautic_console", "name": "mautic:warmupmail:update"},
                    },
                }
            ]
        }

        merged = daemon._merge_missing_plugin_operation_catalog(
            {},
            {"desired_state": {"runtime_overrides": {"plugin_operations": catalog}}},
            (),
        )

        self.assertEqual(merged["plugin_operations"], catalog)

    def test_bootstrap_replaces_stale_cached_plugin_catalog_with_explicit_mcc_catalog(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        stale_catalog = {
            "alex-personal.sales-snap.ru": [
                {
                    "operation_key": "mauticmailrupostmasterbundle:7:postmaster_sync",
                    "bundle": "MauticMailRuPostmasterBundle",
                }
            ]
        }
        current_catalog = {
            "alex-personal.sales-snap.ru": [
                *stale_catalog["alex-personal.sales-snap.ru"],
                {
                    "operation_key": "warmupmail:update",
                    "bundle": "MauticWarmupMailBundle",
                    "operation": {
                        "id": "update",
                        "mode": "scheduled",
                        "command": {
                            "runner": "mautic_console",
                            "name": "mautic:warmupmail:update",
                        },
                    },
                },
            ]
        }

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(
                '[profile]\nname = "farm-hiload"\n\n[runtime]\n'
                'plugin_operations = { "alex-personal.sales-snap.ru" = '
                '[{ operation_key = "mauticmailrupostmasterbundle:7:postmaster_sync", '
                'bundle = "MauticMailRuPostmasterBundle" }] }\n',
                encoding="utf-8",
            )
            cfg = replace(
                load_config(str(path), allow_recover_from_mcc=False),
                mcc_url="https://mcc.example",
                mcc_token="token",
            )
            local_metadata = daemon._runtime_metadata_empty()
            daemon._runtime_metadata_set(
                local_metadata,
                "host",
                "plugin_operations",
                daemon._runtime_metadata_stamp(
                    source="mcd",
                    updated_at=500.0,
                    revision=99,
                    event_id="mcd:stale-catalog",
                ),
            )
            store = MemoryStore(
                {
                    "local_runtime": {"plugin_operations": stale_catalog},
                    "mcc_runtime": {"plugin_operations": stale_catalog},
                    "local_runtime_metadata": local_metadata,
                }
            )
            response = {
                "status": "ok",
                "desired_state": {
                    "revision": 5,
                    "updated_at": 100.0,
                    "runtime_overrides": {"plugin_operations": current_catalog},
                },
            }

            with patch("mcd_agent.daemon.fetch_runtime_overrides", return_value=response):
                status = daemon._bootstrap_remote_runtime_before_local_baseline(
                    cfg,
                    store,
                    ["alex-personal.sales-snap.ru"],
                )

            self.assertEqual(status, "applied")
            restored = local_runtime_overrides(
                load_config(str(path), allow_recover_from_mcc=False)
            )
            self.assertEqual(restored["plugin_operations"], current_catalog)
            self.assertEqual(
                store.get_runtime_sync("mcc_runtime")["plugin_operations"],
                current_catalog,
            )

    def test_plugin_catalog_survives_partial_restart_and_authoritative_empty_clears(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        class MemoryStore:
            def __init__(self, values=None):
                self.values = dict(values or {})

            def get_runtime_sync(self, key):
                return self.values.get(key)

            def put_runtime_sync(self, key, value):
                self.values[key] = dict(value)

            def delete_runtime_sync(self, keys):
                for key in keys:
                    self.values.pop(key, None)
                return 1

        catalog = {
            "calac.sales-snap.com": [
                {
                    "operation_key": "woocommercebundle:5-6-7:integrations_sync",
                    "bundle": "WooCommerceBundle",
                }
            ]
        }
        base_toml = '[profile]\nname = "farm-hiload"\n\n[runtime]\nplugin_operations = { "calac.sales-snap.com" = [{ operation_key = "woocommercebundle:5-6-7:integrations_sync", bundle = "WooCommerceBundle" }] }\n'

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text(base_toml, encoding="utf-8")
            cfg = replace(load_config(str(path), allow_recover_from_mcc=False), mcc_url="https://mcc.example", mcc_token="token")
            previous = {"plugin_operations": catalog}

            # An empty host envelope is a valid partial/scoped poll. The
            # accepted catalog must remain effective and be re-persisted.
            partial_store = MemoryStore({"mcc_runtime": previous})
            with patch(
                "mcd_agent.daemon.fetch_runtime_overrides",
                return_value={"status": "ok", "runtime_overrides": {}, "desired_state": {"revision": 4}},
            ):
                self.assertEqual(
                    daemon._bootstrap_remote_runtime_before_local_baseline(cfg, partial_store, []),
                    "applied",
                )
            self.assertEqual(local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))["plugin_operations"], catalog)

            # MCC may include the host field as an empty value in a scoped
            # response. This is still partial unless it carries the explicit
            # authoritative marker; never turn that response into a global
            # scheduler stop.
            explicit_empty_store = MemoryStore({"mcc_runtime": previous})
            with patch(
                "mcd_agent.daemon.fetch_runtime_overrides",
                return_value={
                    "status": "ok",
                    "runtime_overrides": {"plugin_operations": {}},
                    "desired_state": {"revision": 4},
                },
            ):
                self.assertEqual(
                    daemon._bootstrap_remote_runtime_before_local_baseline(cfg, explicit_empty_store, []),
                    "applied",
                )
            self.assertEqual(
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))["plugin_operations"],
                catalog,
            )

            self.assertNotIn(
                "plugin_operations",
                daemon._merge_missing_plugin_operation_catalog(
                    {"plugin_operations": catalog},
                    {
                        "runtime_metadata": {
                            "host": {"plugin_operations": {"tombstone": True}}
                        }
                    },
                    (previous,),
                ),
            )

            # Simulate the mutable file being replaced by an update. A scoped
            # response omitting the host catalog must recover it from the last
            # accepted persisted MCC snapshot before the daemon classifies it.
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            restarted = replace(load_config(str(path), allow_recover_from_mcc=False), mcc_url="https://mcc.example", mcc_token="token")
            restart_store = MemoryStore({"mcc_runtime": previous})
            with patch(
                "mcd_agent.daemon.fetch_runtime_overrides",
                return_value={
                    "status": "ok",
                    "instance_desired_states": {"calac.sales-snap.com": {"revision": 6, "runtime_overrides": {}}},
                    "desired_state": {"revision": 5},
                },
            ):
                self.assertEqual(
                    daemon._bootstrap_remote_runtime_before_local_baseline(restarted, restart_store, ["calac.sales-snap.com"]),
                    "applied",
                )
            self.assertEqual(
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False))["plugin_operations"],
                catalog,
            )

            # Only an explicit full-snapshot declaration may clear an omitted
            # catalog; this is the destructive case by contract.
            full_store = MemoryStore({"mcc_runtime": previous})
            full_cfg = replace(load_config(str(path), allow_recover_from_mcc=False), mcc_url="https://mcc.example", mcc_token="token")
            with patch(
                "mcd_agent.daemon.fetch_runtime_overrides",
                return_value={
                    "status": "ok",
                    "runtime_overrides": {},
                    "runtime_overrides_authoritative": True,
                    "desired_state": {"revision": 7},
                },
            ):
                self.assertEqual(
                    daemon._bootstrap_remote_runtime_before_local_baseline(full_cfg, full_store, []),
                    "applied",
                )
            self.assertNotIn(
                "plugin_operations",
                local_runtime_overrides(load_config(str(path), allow_recover_from_mcc=False)),
            )

    def test_selected_profile_provenance_survives_runtime_sync_rebase(self) -> None:
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as directory:
            path = Path(directory) / "mcd.toml"
            path.write_text('[profile]\nname = "farm-hiload"\n', encoding="utf-8")
            selected = load_config(str(path), allow_recover_from_mcc=False)
            path.write_text('[profile]\nname = "passive"\n', encoding="utf-8")
            stale = load_config(str(path), allow_recover_from_mcc=False)

            rebased = reapply_profile_authority(stale, selected.profile_name)
            self.assertEqual(rebased.profile_name, "farm-hiload")
            self.assertEqual(rebased.scheduler_host_max_parallel, 12)
            self.assertEqual(rebased.scheduler_instance_max_parallel, 6)

            persist_profile_authority(str(path), selected.profile_name)
            reloaded = load_config(str(path), allow_recover_from_mcc=False)
            self.assertEqual(reloaded.profile_name, "farm-hiload")
            self.assertEqual(reloaded.scheduler_host_max_parallel, 12)

    def test_desired_profile_wins_over_stale_observed_profile(self) -> None:
        self.assertEqual(
            canonical_profile_from_runtime_response(
                {
                    "profile_name": "passive",
                    "desired_state": {"profile": "farm-hiload"},
                    "observed_profile": "passive",
                }
            ),
            "farm-hiload",
        )

    def test_host_ack_uses_canonical_desired_keys_not_expanded_runtime(self) -> None:
        cfg = SimpleNamespace(
            mcc_url="https://mcc.example",
            mcc_token="token",
            profile_name="custom",
        )
        store = SimpleNamespace(values={})
        store.get_runtime_sync = lambda key: store.values.get(key)
        store.put_runtime_sync = lambda key, value: store.values.__setitem__(key, dict(value))
        desired = {"jobs_max_workers": 6}
        with patch(
            "mcd_agent.runtime_overrides.acknowledge_runtime_state",
            return_value={"status": "ok"},
        ) as acknowledge, patch(
            "mcd_agent.runtime_overrides.runtime_supported_keys",
            return_value=set(desired),
        ), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys",
            return_value=set(desired),
        ), patch(
            "mcd_agent.runtime_overrides.runtime_effective_map",
            return_value={
                "jobs_max_workers": 6,
                "import_stall_timeout_sec": 900,
                "monitored_email_parser_instance_settings": {},
            },
        ):
            failures = runtime_overrides.acknowledge_desired_runtime_states(
                cfg,
                store,
                desired_state={"scope_key": "Farm-02", "revision": 191, "runtime_overrides": desired},
                host_runtime={
                    **desired,
                    "import_stall_timeout_sec": 900,
                    "monitored_email_parser_instance_settings": {},
                },
                instance_states={},
                runtime_fingerprint="stable",
            )
        self.assertEqual(failures, [])
        observed = acknowledge.call_args.kwargs["observed"]["runtime"]
        self.assertEqual(set(observed["keys"]), set(desired))
        self.assertEqual(set(observed["effective_runtime"]), set(desired))

    def test_instance_materialization_preserves_legacy_for_bare_modern_empty(self) -> None:
        runtime = {
            "segment_whitelist_instance_settings": {
                "electronic@Farm02": {"segment_whitelist": [23, 86]},
            },
        }
        merged = runtime_overrides.merge_instance_desired_states(
            runtime,
            {"electronic@Farm02": {"runtime_overrides": {
                "segment_priority_instance_settings": {"segments": []},
            }}},
        )
        self.assertEqual(
            merged["segment_priority_instance_settings"]["electronic@Farm02"],
            {"segment_whitelist": [23, 86]},
        )
        cleared = runtime_overrides.merge_instance_desired_states(
            runtime,
            {"electronic@Farm02": {"runtime_overrides": {
                "segment_priority_instance_settings": {"segments": [], "tombstone": True},
            }}},
        )
        self.assertEqual(
            cleared["segment_priority_instance_settings"]["electronic@Farm02"],
            {"segments": [], "tombstone": True},
        )

    def test_modern_priority_ack_uses_segments_codec_for_legacy_effective_value(self) -> None:
        cfg = SimpleNamespace(profile_name="custom")
        with patch(
            "mcd_agent.runtime_overrides.runtime_effective_map",
            return_value={"segment_priority_instance_settings": {
                "electronic@Farm02": {"segment_whitelist": [23, 86]},
            }},
        ), patch(
            "mcd_agent.runtime_overrides.runtime_supported_keys",
            return_value={"segment_priority_instance_settings"},
        ), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys",
            return_value={"segment_priority_instance_settings"},
        ):
            observed = runtime_overrides.runtime_key_observation(
                cfg,
                {"segment_priority_instance_settings": {
                    "electronic@Farm02": {"segments": []},
                }},
                revision=191,
                scope_key="electronic@Farm02",
            )
        row = observed["keys"]["segment_priority_instance_settings"]
        self.assertEqual(row["desired"], {"segments": []})
        self.assertEqual(row["effective"], {"segments": [23, 86]})
        self.assertEqual(row["status"], "rejected")

    def test_instance_ack_reads_base_uid_projection_for_qualified_scope(self) -> None:
        cfg = SimpleNamespace(profile_name="custom")
        with patch(
            "mcd_agent.runtime_overrides.runtime_effective_map",
            return_value={"segment_priority_instance_settings": {
                "electronic": {"segments": [23, 86]},
            }},
        ), patch(
            "mcd_agent.runtime_overrides.runtime_supported_keys",
            return_value={"segment_priority_instance_settings"},
        ), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys",
            return_value={"segment_priority_instance_settings"},
        ):
            observed = runtime_overrides.runtime_key_observation(
                cfg,
                {"segment_priority_instance_settings": {
                    "electronic@Farm02": {"segments": [23, 86]},
                }},
                revision=187,
                scope_key="electronic@Farm02",
            )
        row = observed["keys"]["segment_priority_instance_settings"]
        self.assertEqual(row["effective"], {"segments": [23, 86]})
        self.assertEqual(row["status"], "unchanged")

    def test_legacy_alias_ack_preserves_legacy_projection_order(self) -> None:
        cfg = SimpleNamespace(profile_name="custom")
        with patch(
            "mcd_agent.runtime_overrides.runtime_effective_map",
            return_value={
                "segment_priority_instance_settings": {"proda": {"segments": [23, 44, 55, 61]}},
                "segment_whitelist_instance_settings": {"proda": {"segments": [23, 44, 61, 55]}},
            },
        ), patch(
            "mcd_agent.runtime_overrides.runtime_supported_keys",
            return_value={"segment_whitelist_instance_settings"},
        ), patch(
            "mcd_agent.runtime_overrides.runtime_remote_allowed_keys",
            return_value={"segment_whitelist_instance_settings"},
        ):
            observed = runtime_overrides.runtime_key_observation(
                cfg,
                {"segment_whitelist_instance_settings": {
                    "proda@Farm02": {"segment_whitelist": [23, 44, 61, 55]},
                }},
                revision=185,
                scope_key="proda@Farm02",
            )
        row = observed["keys"]["segment_whitelist_instance_settings"]
        self.assertEqual(row["effective"], {"segments": [23, 44, 61, 55]})
        self.assertEqual(row["status"], "unchanged")
        self.assertEqual(
            desired_profile_from_runtime_response(
                {
                    "desired_state": {"profile": "passive"},
                    "observed_profile": "farm-hiload",
                }
            ),
            "passive",
        )


if __name__ == "__main__":
    unittest.main()
