from collections import deque
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mcd_agent import daemon
from mcd_agent.db import MauticDB
from mcd_agent.models import DBConfig


class Connection:
    def __init__(self, columns=("id", "email", "mobile", "company", "job_title"), deleted=None):
        self.columns = columns
        self.deleted = deleted
        self.calls = []
        self.rows = []
        self.commits = self.rollbacks = self.begins = 0

    def __enter__(self): return self
    def __exit__(self, *args): return False
    def cursor(self): return self
    def begin(self): self.begins += 1
    def commit(self): self.commits += 1
    def rollback(self): self.rollbacks += 1

    def execute(self, query, params=()):
        self.calls.append((query, params))
        if query.startswith("SHOW COLUMNS"):
            self.rows = [{"Field": name} for name in self.columns]
        elif query.startswith("SELECT `id`"):
            self.rows = [{"id": 10}, {"id": 20}]
        elif query.startswith("DELETE"):
            return len(params) if self.deleted is None else self.deleted
        return len(self.rows)

    def fetchall(self): return self.rows


def database():
    return MauticDB(DBConfig("localhost", 3306, "fixture", "fixture", "", "ss_"))


@pytest.mark.parametrize("mode,builtin", [("both_null", ("email", "mobile")), ("email_null", ("email",)), ("mobile_null", ("mobile",)), ("", ()), ("none", ())])
def test_selected_fields_are_anded_with_only_the_selected_builtin_mode(mode, builtin):
    db, conn = database(), Connection()
    with patch.object(db, "_connect", return_value=conn):
        result = db.delete_empty_leads(mode=mode, required_empty_fields=["company", "job_title"], batch_size=2, max_batches=1, cutoff_utc="2026-12-01 00:00:00")
    query, params = next(item for item in conn.calls if item[0].startswith("SELECT `id`"))
    for field in ("email", "mobile"):
        assert (f"`{field}` IS NULL" in query) == (field in builtin)
    for field in ("company", "job_title"):
        assert f"`{field}` IS NULL" in query
        assert f"OCTET_LENGTH(`{field}`) = 0" in query
    assert query.count(" AND ") == len(builtin) + 2
    assert "`date_added` < %s" in query and query.endswith("LIMIT %s FOR UPDATE")
    assert params == ("2026-12-01 00:00:00", 2)
    assert result["required_empty_fields"] == ["company", "job_title"]
    assert result["selected_total"] == result["total_deleted"] == 2
    assert next(params for sql, params in conn.calls if sql.startswith("DELETE")) == (10, 20)
    assert conn.commits == 1 and conn.rollbacks == 0


def test_field_names_are_deduplicated_and_bound_to_observed_columns():
    db, conn = database(), Connection(columns=("id", "Company", "job_title"))
    with patch.object(db, "_connect", return_value=conn):
        result = db.delete_empty_leads(mode="", required_empty_fields=[" company ", "COMPANY", "job_title"], batch_size=2, max_batches=1, cutoff_utc=None)
    query = next(sql for sql, _ in conn.calls if sql.startswith("SELECT `id`"))
    assert result["required_empty_fields"] == ["Company", "job_title"]
    assert query.count("OCTET_LENGTH(`Company`)") == 1
    assert "date_added" not in query


@pytest.mark.parametrize("fields", [None, "company", {"company": True}, [True], [""], ["company` OR 1=1 --"], ["leads.company"], ["a" * 65], ["company"] * 33])
def test_malformed_or_unsafe_fields_fail_before_database_access(fields):
    db = database()
    with patch.object(db, "_connect") as connect:
        with pytest.raises(ValueError):
            db.delete_empty_leads(mode="both_null", required_empty_fields=fields, batch_size=2, max_batches=1, cutoff_utc=None)
    connect.assert_not_called()


def test_missing_column_and_empty_selection_never_select_or_delete_contacts():
    db, conn = database(), Connection(columns=("id", "email", "mobile"))
    with patch.object(db, "_connect", return_value=conn):
        with pytest.raises(ValueError, match="unsupported_empty_leads_cleanup_field"):
            db.delete_empty_leads(mode="", required_empty_fields=["company"], batch_size=2, max_batches=1, cutoff_utc=None)
    assert all(sql.startswith("SHOW COLUMNS") for sql, _ in conn.calls)
    with patch.object(db, "_connect") as connect:
        with pytest.raises(ValueError, match="empty_leads_cleanup_conditions_required"):
            db.delete_empty_leads(mode="", required_empty_fields=[], batch_size=2, max_batches=1, cutoff_utc=None)
    connect.assert_not_called()


def test_selected_fields_preserve_underfill_rollback():
    db, conn = database(), Connection(deleted=1)
    with patch.object(db, "_connect", return_value=conn):
        with pytest.raises(RuntimeError, match="empty_leads_cleanup_delete_underfill"):
            db.delete_empty_leads(mode="", required_empty_fields=["company"], batch_size=2, max_batches=1, cutoff_utc=None)
    assert conn.rollbacks == 1 and conn.commits == 0


class Store:
    def __init__(self): self.values = {}
    def get_runtime_sync(self, key): return self.values.get(key)
    def put_runtime_sync(self, key, value): self.values[key] = value


@pytest.mark.parametrize("mode", ["", "none"])
def test_daemon_ring_passes_custom_only_selection_through_database_fence(mode, monkeypatch):
    db, conn = database(), Connection()
    inst = SimpleNamespace(instance_uid="fixture", name="fixture", root="/fixture", db=object())
    cfg = SimpleNamespace(empty_leads_cleanup_instance_settings={"fixture": {"enabled": True, "mode": mode, "required_empty_fields": ["company"], "min_contact_age_days": 0}})
    monkeypatch.setattr(daemon, "MauticDB", lambda _: db)
    released = []
    monkeypatch.setattr(db, "try_acquire_empty_leads_cleanup_lock", lambda: "fixture-lock")
    monkeypatch.setattr(db, "release_empty_leads_cleanup_lock", released.append)
    store, ring = Store(), deque([("/fixture", "empty_leads_cleanup"), ("/neighbor", "empty_leads_cleanup")])
    with patch.object(db, "_connect", return_value=conn):
        assert daemon._run_empty_leads_cleanup_ring_item(cfg, store, inst, ring, now=1000, now_utc=datetime.fromtimestamp(1000, timezone.utc), ring_position=0, empty_leads_cleanup_state_cache={}) == "delete"
    query = next(sql for sql, _ in conn.calls if sql.startswith("SELECT `id`"))
    assert "`email` IS NULL" not in query and "`mobile` IS NULL" not in query
    assert "OCTET_LENGTH(`company`) = 0" in query
    receipts = [value for value in store.values.values() if isinstance(value, dict) and value.get("service") == "empty_leads_cleanup"]
    assert receipts and receipts[-1]["effective_settings"]["required_empty_fields"] == ["company"]
    assert released == ["fixture-lock"]
    assert ("/neighbor", "empty_leads_cleanup") in ring


@pytest.mark.parametrize("bad_fields", [None, "company", [False]])
def test_effective_settings_do_not_coerce_invalid_fields_into_a_valid_selector(bad_fields):
    inst = SimpleNamespace(instance_uid="fixture", name="fixture", root="/fixture")
    cfg = SimpleNamespace(empty_leads_cleanup_instance_settings={"fixture": {"mode": "", "required_empty_fields": bad_fields}})
    selected = daemon._empty_leads_cleanup_effective_setting(cfg, inst)
    assert selected[2] == ""
    assert selected[-1] == bad_fields


@pytest.mark.parametrize("mode", [None, True, [], "unknown"])
def test_invalid_mode_never_broadens_to_default_cleanup(mode):
    db = database()
    with patch.object(db, "_connect") as connect:
        with pytest.raises(ValueError):
            db.delete_empty_leads(mode=mode, required_empty_fields=["company"], batch_size=2, max_batches=1, cutoff_utc=None)
    connect.assert_not_called()


def test_persisted_config_retains_custom_only_fields_and_unrelated_settings(tmp_path):
    from mcd_agent.config import load_config
    path = tmp_path / "mcd.toml"
    path.write_text('[runtime]\nscheduler_host_max_parallel = 8\n'
                    '[runtime.empty_leads_cleanup_instance_settings.fixture]\n'
                    'enabled = true\nmode = ""\nrequired_empty_fields = ["company", "job_title"]\n'
                    'min_contact_age_days = 14\n')
    for _ in range(2):
        config = load_config(str(path), allow_recover_from_mcc=False)
        selected = daemon._empty_leads_cleanup_effective_setting(config, SimpleNamespace(instance_uid="fixture", name="fixture", root="/fixture"))
        assert selected[2] == "" and selected[4] == 14
        assert selected[-1] == ["company", "job_title"]
        assert config.scheduler_host_max_parallel == 8


@pytest.mark.parametrize("fields", [None, "company", ["missing"], ["company`"]])
def test_invalid_selector_has_durable_daily_retry_and_keeps_neighbor(fields, monkeypatch):
    db, conn = database(), Connection()
    inst = SimpleNamespace(instance_uid="fixture", name="fixture", root="/fixture", db=object())
    cfg = SimpleNamespace(empty_leads_cleanup_instance_settings={"fixture": {"enabled": True, "mode": "", "required_empty_fields": fields}})
    monkeypatch.setattr(daemon, "MauticDB", lambda _: db)
    released = []
    monkeypatch.setattr(db, "try_acquire_empty_leads_cleanup_lock", lambda: "fixture-lock")
    monkeypatch.setattr(db, "release_empty_leads_cleanup_lock", released.append)
    store, ring, cache = Store(), deque([("/neighbor", "empty_leads_cleanup")]), {}
    with patch.object(db, "_connect", return_value=conn):
        outcome = daemon._run_empty_leads_cleanup_ring_item(cfg, store, inst, ring, now=1000, now_utc=datetime.fromtimestamp(1000, timezone.utc), ring_position=0, empty_leads_cleanup_state_cache=cache)
    assert outcome == "failed"
    receipt = store.values[daemon._maintenance_cleanup_receipt_key("/fixture", "empty_leads_cleanup")]
    assert receipt['next_due'] == 1000 + 86400
    assert receipt['event'] == 'failed' and receipt['reason']
    assert cache['/fixture']['next_retry_at'] == 1000 + 86400
    assert not any(sql.startswith(('SELECT `id`', 'DELETE')) for sql, _ in conn.calls)
    assert released == ['fixture-lock']
    assert ring[0] == ('/neighbor', 'empty_leads_cleanup')
