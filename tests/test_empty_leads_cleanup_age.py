from types import SimpleNamespace
from unittest.mock import patch

import pytest

from mcd_agent.daemon import (
    _empty_leads_cleanup_effective_setting,
    _migrate_empty_leads_cleanup_runtime,
)
from mcd_agent.db import MauticDB
from mcd_agent.config import load_config
from mcd_agent.models import DBConfig


class _Cursor:
    def __init__(self, rows=None, delete_result=None) -> None:
        self.calls = []
        self.rows = list(rows or [{"id": 1}])
        self.delete_result = delete_result

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, params):
        self.calls.append((str(sql), tuple(params)))
        if self.delete_result is not None and str(sql).lstrip().upper().startswith("DELETE"):
            return self.delete_result
        return len(self.rows)

    def fetchall(self):
        return list(self.rows)


class _Connection:
    def __init__(self, rows=None, delete_result=None) -> None:
        self.cursor_value = _Cursor(rows, delete_result=delete_result)
        self.commits = 0
        self.rollbacks = 0

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def cursor(self):
        return self.cursor_value

    def begin(self):
        return None

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1


def _cleanup_config(**overrides):
    values = {
        "empty_leads_cleanup_enabled": True,
        "empty_leads_cleanup_interval_sec": 900,
        "empty_leads_cleanup_batch_size": 5000,
        "empty_leads_cleanup_min_contact_age_days": 7,
        "empty_leads_cleanup_max_runs_per_window": 0,
        "empty_leads_cleanup_quiet_window_min": 660,
        "empty_leads_cleanup_instance_settings": {},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_config_default_and_runtime_override_are_seven_and_operator_selected(tmp_path):
    path = tmp_path / "mcd.toml"
    path.write_text("[runtime]\n", encoding="utf-8")
    defaults = load_config(str(path), allow_recover_from_mcc=False)
    assert defaults.empty_leads_cleanup_min_contact_age_days == 7

    path.write_text(
        "[runtime]\nempty_leads_cleanup_min_contact_age_days = 14\n",
        encoding="utf-8",
    )
    selected = load_config(str(path), allow_recover_from_mcc=False)
    assert selected.empty_leads_cleanup_min_contact_age_days == 14


def test_default_age_is_seven_days_and_instance_override_is_preserved():
    inst = SimpleNamespace(instance_uid="instance-a", root="/var/www/a", name="a")
    default = _empty_leads_cleanup_effective_setting(_cleanup_config(), inst)
    assert default[4] == 7

    configured = _cleanup_config(
        empty_leads_cleanup_instance_settings={
            "instance-a": {
                "enabled": True,
                "mode": "both_null",
                "batch_size": 123,
                "min_contact_age_days": 14,
            }
        }
    )
    effective = _empty_leads_cleanup_effective_setting(configured, inst)
    assert effective[3] == 123
    assert effective[4] == 14


def test_zero_age_is_preserved_and_disables_age_filter():
    inst = SimpleNamespace(instance_uid="instance-a", root="/var/www/a", name="a")
    configured = _cleanup_config(
        empty_leads_cleanup_instance_settings={
            "instance-a": {"enabled": True, "min_contact_age_days": 0}
        }
    )
    effective = _empty_leads_cleanup_effective_setting(configured, inst)
    assert effective[4] == 0


def test_legacy_ring_schedule_fields_are_ignored():
    inst = SimpleNamespace(instance_uid="instance-a", root="/var/www/a", name="a")
    configured = _cleanup_config(
        empty_leads_cleanup_interval_sec=1,
        empty_leads_cleanup_max_runs_per_window=1,
        empty_leads_cleanup_instance_settings={
            "instance-a": {
                "enabled": True,
                "interval_sec": 1,
                "schedule_type": "cron",
                "cron_expr": "0 2 * * *",
                "max_runs_per_window": 1,
                "batch_size": 123,
                "min_contact_age_days": 14,
            }
        },
    )
    effective = _empty_leads_cleanup_effective_setting(configured, inst)
    assert effective == (True, "continuous_ring", "both_null", 123, 14, 660, "22:00", "09:00", ())


def test_schedule_mode_is_explicit_and_legacy_planner_fields_remain_ignored():
    inst = SimpleNamespace(instance_uid="instance-a", root="/var/www/a", name="a")
    configured = _cleanup_config(
        empty_leads_cleanup_instance_settings={
            "instance-a": {
                "enabled": True,
                "schedule_mode": "nightly_window",
                "window_start": "22:00",
                "window_end": "09:00",
                "interval_sec": 1,
                "cron_expr": "* * * * *",
                "max_runs_per_window": 1,
            }
        }
    )
    effective = _empty_leads_cleanup_effective_setting(configured, inst)
    assert effective[1] == "nightly_window"


def test_legacy_instance_settings_gain_age_without_losing_other_fields():
    config = _cleanup_config(
        config_file_path="/tmp/mcd-cleanup-age-test.toml",
        empty_leads_cleanup_instance_settings={
            "instance-a": {"enabled": False, "mode": "email_null", "batch_size": 11}
        },
    )
    updates = {}
    with patch(
        "mcd_agent.daemon.local_runtime_overrides",
        return_value={"empty_leads_cleanup_instance_settings": config.empty_leads_cleanup_instance_settings},
    ), patch(
        "mcd_agent.daemon.upsert_runtime_values",
        side_effect=lambda _path, values: (updates.update(values) or ("/tmp/config", True)),
    ):
        assert _migrate_empty_leads_cleanup_runtime(config, []) is True

    migrated = updates["empty_leads_cleanup_instance_settings"]["instance-a"]
    assert migrated["enabled"] is False
    assert migrated["mode"] == "email_null"
    assert migrated["batch_size"] == 11
    assert migrated["min_contact_age_days"] == 7
    assert "empty_leads_cleanup_enabled" not in updates
    assert "empty_leads_cleanup_interval_sec" not in updates


def test_delete_sql_excludes_fresh_empty_contacts_with_strict_cutoff():
    db = MauticDB(
        DBConfig(host="localhost", port=3306, name="baza_ss", user="u", password="p", table_prefix="ss_")
    )
    connection = _Connection()
    db._connect = lambda: connection  # type: ignore[method-assign]

    result = db.delete_empty_leads(
        mode="both_null",
        batch_size=5000,
        max_batches=1,
        cutoff_utc="2026-11-20 00:00:00",
    )

    sql, params = connection.cursor_value.calls[0]
    assert "`date_added` < %s" in sql
    assert params == ("2026-11-20 00:00:00", 5000)
    assert "FOR UPDATE" in sql
    assert result["cutoff_utc"] == "2026-11-20 00:00:00"
    assert result["selected_total"] == 1
    assert result["last_selected"] == 1
    assert connection.commits == 1
    assert connection.rollbacks == 0


def test_delete_sql_omits_age_predicate_when_cutoff_is_disabled():
    db = MauticDB(
        DBConfig(host="localhost", port=3306, name="baza_ss", user="u", password="p", table_prefix="ss_")
    )
    connection = _Connection()
    db._connect = lambda: connection  # type: ignore[method-assign]

    result = db.delete_empty_leads(
        mode="both_null",
        batch_size=5000,
        max_batches=1,
        cutoff_utc=None,
    )

    sql, params = connection.cursor_value.calls[0]
    assert "`date_added`" not in sql
    assert params == (5000,)
    assert result["cutoff_utc"] is None
    assert result["age_filter_enabled"] is False


def test_delete_batch_tracks_all_selected_ids_without_self_subquery():
    db = MauticDB(
        DBConfig(host="localhost", port=3306, name="baza_ss", user="u", password="p", table_prefix="ss_")
    )
    connection = _Connection(rows=[{"id": i} for i in range(1, 5001)])
    db._connect = lambda: connection  # type: ignore[method-assign]

    result = db.delete_empty_leads(
        mode="both_null",
        batch_size=5000,
        max_batches=1,
        cutoff_utc="2026-11-20 00:00:00",
    )

    assert result["selected_total"] == 5000
    assert result["last_selected"] == 5000
    assert result["total_deleted"] == 5000
    assert result["last_deleted"] == 5000
    assert len(connection.cursor_value.calls) == 2
    assert "SELECT `id`" in connection.cursor_value.calls[0][0]
    assert "DELETE FROM `ss_leads` WHERE `id` IN (" in connection.cursor_value.calls[1][0]
    assert "SELECT doomed.id" not in connection.cursor_value.calls[1][0]


def test_delete_batch_rolls_back_on_underfill():
    db = MauticDB(
        DBConfig(host="localhost", port=3306, name="baza_ss", user="u", password="p", table_prefix="ss_")
    )
    connection = _Connection(rows=[{"id": i} for i in range(1, 5001)], delete_result=4)
    db._connect = lambda: connection  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="empty_leads_cleanup_delete_underfill:selected=5000:deleted=4"):
        db.delete_empty_leads(
            mode="both_null",
            batch_size=5000,
            max_batches=1,
            cutoff_utc="2026-11-20 00:00:00",
        )

    assert connection.commits == 0
    assert connection.rollbacks == 1
