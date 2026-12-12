from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mcd_agent import cli
import mcd_agent.instance_delete as instance_delete
from mcd_agent.instance_identity import write_instance_identity, write_instance_state
from mcd_agent.inventory import InstanceInventory


class _Inventory:
    def __init__(self, rows: list[object]) -> None:
        self._rows = rows

    def list_instances(self) -> list[object]:
        return list(self._rows)


class InstanceDeleteCliTests(unittest.TestCase):
    def test_managed_db_user_accepts_mcc_instance_code_pair(self) -> None:
        self.assertEqual(
            instance_delete._managed_image_db_user("db_00006", "usr_00006"),
            "usr_00006",
        )
        self.assertEqual(
            instance_delete._managed_image_db_user("db_7k4m2", "usr_7k4m2"),
            "usr_7k4m2",
        )

    def test_managed_db_user_rejects_mismatch_and_unrelated_names(self) -> None:
        for db_name, db_user in (
            ("db_00006", "usr_00007"),
            ("db_00006", "shared_user"),
            ("db_00006", ""),
            ("shared_db", "shared_user"),
            ("db_not-a-code", "usr_not-a-code"),
        ):
            self.assertEqual(
                instance_delete._managed_image_db_user(db_name, db_user),
                "",
                (db_name, db_user),
            )

    def test_delete_drops_exact_managed_image_database_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="baza_shop",
                db_host="localhost",
                db_port="3306",
                db_user="korisnik_shop",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            sql: list[str] = []
            remaining_hosts = {"localhost"}

            def mysql_exec(statement: str, **_kwargs: object) -> str:
                sql.append(statement)
                if statement.startswith("SELECT User, Host"):
                    return "korisnik_shop\tlocalhost\n" if remaining_hosts else ""
                if statement == 'SHOW GRANTS':
                    return 'GRANT ALL PRIVILEGES ON *.* TO admin'
                if statement.startswith('SHOW GRANTS FOR'):
                    return f'GRANT ALL PRIVILEGES ON `{plan.db_name}`.* TO account'
                if statement == 'SELECT @@version':
                    return '8.4.13'
                if statement == 'SELECT @@GLOBAL.partial_revokes':
                    return '1'
                if statement.startswith('SELECT SCHEMA_NAME'):
                    return plan.db_name if not any(value.startswith('DROP DATABASE') for value in sql) else ''
                if statement.startswith("DROP USER"):
                    remaining_hosts.clear()
                return ""

            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_mysql_exec", side_effect=mysql_exec),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_db=True,
                    yes=True,
                )

        self.assertTrue(result["deleted"]["db_user"])
        self.assertIn("DROP DATABASE IF EXISTS `baza_shop`", sql)
        self.assertIn("DROP USER IF EXISTS 'korisnik_shop'@'localhost'", sql)
        self.assertLess(next(i for i,v in enumerate(sql) if v.startswith('SHOW GRANTS FOR')),
                        next(i for i,v in enumerate(sql) if v.startswith('DROP DATABASE')))

    def test_delete_drops_exact_mcc_identity_database_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00006",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            sql: list[str] = []
            remaining_hosts = {"localhost"}

            def mysql_exec(statement: str, **_kwargs: object) -> str:
                sql.append(statement)
                if statement.startswith("SELECT User, Host"):
                    return "usr_00006\tlocalhost\n" if remaining_hosts else ""
                if statement == 'SHOW GRANTS':
                    return 'GRANT ALL PRIVILEGES ON *.* TO admin'
                if statement.startswith('SHOW GRANTS FOR'):
                    return f'GRANT ALL PRIVILEGES ON `{plan.db_name}`.* TO account'
                if statement == 'SELECT @@version':
                    return '8.4.13'
                if statement == 'SELECT @@GLOBAL.partial_revokes':
                    return '1'
                if statement.startswith('SELECT SCHEMA_NAME'):
                    return plan.db_name if not any(value.startswith('DROP DATABASE') for value in sql) else ''
                if statement.startswith("DROP USER"):
                    remaining_hosts.clear()
                return ""

            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_mysql_exec", side_effect=mysql_exec),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_db=True,
                    yes=True,
                )

        self.assertEqual(result["plan"]["db_identity"]["status"], "matched")
        self.assertTrue(result["deleted"]["db_user"])
        self.assertIn("DROP DATABASE IF EXISTS `db_00006`", sql)
        self.assertIn("DROP USER IF EXISTS 'usr_00006'@'localhost'", sql)
        self.assertTrue(sql[-1].startswith('SELECT User, Host'))

    def test_delete_drops_every_host_entry_and_verifies_empty_account(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00006",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            remaining_hosts = {"localhost", "127.0.0.1"}
            sql: list[str] = []

            def mysql_exec(statement: str, **_kwargs: object) -> str:
                sql.append(statement)
                if statement.startswith("SELECT User, Host"):
                    return "".join(f"usr_00006\t{host}\n" for host in sorted(remaining_hosts))
                if statement == 'SHOW GRANTS':
                    return 'GRANT ALL PRIVILEGES ON *.* TO admin'
                if statement.startswith('SHOW GRANTS FOR'):
                    return f'GRANT ALL PRIVILEGES ON `{plan.db_name}`.* TO account'
                if statement == 'SELECT @@version':
                    return '8.4.13'
                if statement == 'SELECT @@GLOBAL.partial_revokes':
                    return '1'
                if statement.startswith('SELECT SCHEMA_NAME'):
                    return plan.db_name if not any(value.startswith('DROP DATABASE') for value in sql) else ''
                if statement.startswith("DROP USER"):
                    remaining_hosts.discard(statement.rsplit("@", 1)[1].strip("'"))
                return ""

            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_mysql_exec", side_effect=mysql_exec),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_db=True,
                    yes=True,
                )

        self.assertTrue(result["deleted"]["db_user"])
        self.assertEqual(remaining_hosts, set())
        self.assertEqual(result["deleted"]["db_user_hosts"], ["127.0.0.1", "localhost"])
        self.assertEqual(result["deleted"]["db_user_remaining_hosts"], [])
        self.assertIn("DROP USER IF EXISTS 'usr_00006'@'127.0.0.1'", sql)
        self.assertIn("DROP USER IF EXISTS 'usr_00006'@'localhost'", sql)

    def test_delete_receipt_keeps_db_user_false_when_host_entry_remains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00006",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(
                    instance_delete,
                    "_mysql_exec",
                    side_effect=lambda statement, **_: "usr_00006\t127.0.0.1\n" if statement.startswith("SELECT User, Host") else "",
                ),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_db=True,
                    yes=True,
                )

        self.assertFalse(result["deleted"]["db_user"])
        self.assertEqual(result['resources']['database_user']['decision'], 'preserved_unknown')

    def test_unrelated_account_inventory_preserves_user_without_global_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00006",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            sql: list[str] = []
            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(
                    instance_delete,
                    "_mysql_exec",
                    side_effect=lambda statement, **_: sql.append(statement)
                    or "usr_00006\tlocalhost\nshared_user\t127.0.0.1\n",
                ),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / 'state.db')),
                    root=str(root), delete_db=True, yes=True)
        self.assertEqual(result['resources']['database_user']['decision'], 'preserved_unknown')
        self.assertFalse(any(value.startswith('DROP USER') for value in sql))

    def test_noncanonical_names_do_not_authorize_drop_without_grant_proof(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00007",
                db_password="secret",
                delete_files=False,
                delete_vhost=False,
                delete_db=True,
            )
            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_mysql_exec") as mysql_exec,
            ):
                mysql_exec.side_effect = RuntimeError('inspection unavailable')
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / 'state.db')),
                    root=str(root), delete_db=True, yes=True)
        self.assertEqual(result['resources']['database_user']['decision'], 'preserved_unknown')
        self.assertFalse(result['deleted']['db_user'])

    def test_dry_run_public_plan_exposes_mcc_identity_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "instance" / "public_html"
            (root / "config").mkdir(parents=True)
            (root / "config" / "local.php").write_text(
                "<?php $parameters = ['db_host'=>'localhost', 'db_name'=>'db_00006', "
                "'db_user'=>'usr_00006', 'db_password'=>'secret', "
                "'site_url'=>'https://hobotnicapamcenje.sales-snap.com'];",
                encoding="utf-8",
            )
            write_instance_identity(
                root,
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
            )
            write_instance_state(
                root,
                profile="artifact",
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
                ownership_confirmed=True,
            )
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    domains=["hobotnicapamcenje.sales-snap.com"],
                    delete_db=True,
                    dry_run=True,
                    instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                    instance_code="00006",
                    instance_state="artifact",
                )

        self.assertEqual(result["status"], "planned")
        self.assertEqual(result["plan"]["db_identity"]["contract"], "mcd-managed-instance-db-v1")
        self.assertEqual(result["plan"]["db_identity"]["status"], "matched")
        self.assertEqual(result["plan"]["db_identity"]["managed_db_user"], "usr_00006")
        self.assertEqual(result["plan"]["instance_state"]["profile"], "artifact")
        self.assertEqual(result["plan"]["instance_state"]["source"], "mcc_registry")
        self.assertEqual(result["plan"]["instance_state"]["status"], "matched")

    def test_legacy_uid_only_artifact_state_is_deleteable_without_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "ss" / "public_html"
            (root / "config").mkdir(parents=True)
            (root / "config" / "local.php").write_text(
                "<?php $parameters = ['db_host'=>'localhost', 'db_name'=>'baza_legacy', "
                "'db_user'=>'korisnik_legacy', 'db_password'=>'secret', "
                "'site_url'=>'https://gc.sales-snap.com'];",
                encoding="utf-8",
            )
            write_instance_state(
                root,
                profile="artifact",
                instance_uid="gc.sales-snap.com",
                primary_domain="gc.sales-snap.com",
                ownership_confirmed=True,
            )
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_files=True,
                    dry_run=True,
                )

            self.assertEqual(result["status"], "planned")
            self.assertTrue(result["plan"]["artifact_scope"])
            self.assertEqual(result["plan"]["artifact_identity"]["instance_uid"], "gc.sales-snap.com")
            self.assertEqual(result["plan"]["artifact_identity"]["instance_code"], "")
            self.assertTrue(result["plan"]["artifact_identity"]["legacy_uid_only"])
            self.assertEqual(result["plan"]["instance_state"]["profile"], "artifact")

    def test_active_local_state_blocks_destructive_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "active" / "public_html"
            root.mkdir(parents=True)
            write_instance_state(
                root,
                profile="active",
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
            )
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                with self.assertRaisesRegex(RuntimeError, "requires instance state profile artifact"):
                    instance_delete.delete_instance_artifacts(
                        SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        delete_files=True,
                        yes=True,
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                    )

    def test_complete_cluster_local_state_requires_separate_route(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "cluster" / "public_html"
            root.mkdir(parents=True)
            write_instance_state(
                root,
                profile="cluster",
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
                ownership_confirmed=True,
                cluster_id="cluster-01",
            )
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                with self.assertRaisesRegex(RuntimeError, "separate routing"):
                    instance_delete.delete_instance_artifacts(
                        SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        delete_files=True,
                        yes=True,
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                    )

    def test_mcc_state_conflict_with_local_state_blocks_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "conflict" / "public_html"
            root.mkdir(parents=True)
            write_instance_state(root, profile="active", ownership_confirmed=False)
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                with self.assertRaisesRegex(RuntimeError, "state conflict"):
                    instance_delete.delete_instance_artifacts(
                        SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        delete_files=True,
                        dry_run=True,
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                        instance_state="artifact",
                    )

    def test_exact_artifact_identity_rejects_duplicate_uid_on_another_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifact" / "public_html"
            root.mkdir(parents=True)
            write_instance_identity(
                root,
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
            )
            write_instance_state(
                root,
                profile="artifact",
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="hobotnicapamcenje.sales-snap.com",
                ownership_confirmed=True,
            )
            records = [
                {
                    "source": "inventory",
                    "root": str(root.resolve()),
                    "instance_uid": "8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                    "instance_code": "00006",
                    "primary_domain": "hobotnicapamcenje.sales-snap.com",
                    "domains": ["hobotnicapamcenje.sales-snap.com"],
                },
                {
                    "source": "inventory",
                    "root": str((Path(tmp) / "active" / "public_html").resolve()),
                    "instance_uid": "8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                    "instance_code": "00006",
                    "primary_domain": "hobotnicapamcenje.sales-snap.com",
                    "domains": ["hobotnicapamcenje.sales-snap.com"],
                },
            ]
            with (
                patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)),
                patch.object(instance_delete, "_inventory_identity_records", return_value=records),
            ):
                with self.assertRaisesRegex(RuntimeError, "ambiguous"):
                    instance_delete.build_delete_plan(
                        cfg=SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                    )

    def test_exact_artifact_identity_rejects_wrong_local_domain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifact" / "public_html"
            (root / "config").mkdir(parents=True)
            (root / "config" / "local.php").write_text(
                "<?php $parameters = ['db_name'=>'db_00006', 'db_user'=>'usr_00006', "
                "'site_url'=>'https://other.example.com'];",
                encoding="utf-8",
            )
            write_instance_identity(
                root,
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="other.example.com",
            )
            write_instance_state(
                root,
                profile="artifact",
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                primary_domain="other.example.com",
                ownership_confirmed=True,
            )
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                with self.assertRaisesRegex(RuntimeError, "domain mismatch"):
                    instance_delete.build_delete_plan(
                        cfg=SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                    )

    def test_exact_artifact_delete_does_not_touch_local_mail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "artifact" / "public_html"
            root.mkdir(parents=True)
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=["hobotnicapamcenje.sales-snap.com"],
                nginx_paths=[],
                db_name="db_00006",
                db_host="localhost",
                db_port="3306",
                db_user="usr_00006",
                db_password="secret",
                delete_files=True,
                delete_vhost=True,
                delete_db=True,
                instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                instance_code="00006",
                artifact_scope=True,
                identity_evidence={"scope": "exact-artifact", "status": "matched"},
            )
            order: list[str] = []
            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_remove_nginx_configs_safely", return_value={
                    "hobotnicapamcenje.sales-snap.com"
                }),
                patch.object(instance_delete, "_mysql_exec", side_effect=lambda *_a, **_k: order.append("db")),
                patch.object(instance_delete, "_remove_instance_root", side_effect=lambda *_a, **_k: order.append("files")),
                patch.object(instance_delete, "_remove_empty_instance_parent", return_value=False),
                patch("mcd_agent.local_mail.disable_local_mail") as disable_mail,
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    delete_files=True,
                    delete_vhost=True,
                    delete_db=True,
                    yes=True,
                )

        disable_mail.assert_not_called()
        self.assertEqual(order[-1], 'files')
        self.assertEqual(result['resources']['database_user']['decision'], 'preserved_unknown')
        self.assertEqual(result["plan"]["artifact_scope"], True)

    def test_exact_artifact_identity_rejects_root_without_local_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "wrong-root" / "public_html"
            root.mkdir(parents=True)
            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                with self.assertRaisesRegex(RuntimeError, "evidence is unavailable"):
                    instance_delete.build_delete_plan(
                        cfg=SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["hobotnicapamcenje.sales-snap.com"],
                        instance_uid="8286ff8b-5fc2-47f3-8c53-917fcea22f64",
                        instance_code="00006",
                    )

    def test_delete_removes_empty_parent_when_webroot_is_already_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            var_www = Path(tmp) / "var-www"
            parent = var_www / "shop"
            parent.mkdir(parents=True)
            webroot = parent / "public_html"
            plan = instance_delete.InstanceDeletePlan(
                root=webroot,
                local_php=None,
                domains=[],
                nginx_paths=[],
                db_name="",
                db_host="",
                db_port="",
                db_user="",
                db_password="",
                delete_files=True,
                delete_vhost=False,
                delete_db=False,
            )
            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete, "_VAR_WWW", var_www),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(webroot),
                    delete_files=True,
                    yes=True,
                )

        self.assertTrue(result["deleted"]["parent"])
        self.assertFalse(parent.exists())

    def test_delete_blocks_before_mail_cleanup_when_nginx_preflight_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            nginx_path = Path(tmp) / "shop.example.com.conf"
            nginx_path.write_text("invalid", encoding="utf-8")
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=["shop.example.com"],
                nginx_paths=[nginx_path],
                db_name="",
                db_host="",
                db_port="",
                db_user="",
                db_password="",
                delete_files=True,
                delete_vhost=True,
                delete_db=False,
            )

            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch.object(instance_delete, "_run", return_value=(1, "broken config")),
                patch.object(instance_delete, "_NGINX_DIRS", (Path(tmp),)),
                patch("mcd_agent.local_mail.disable_local_mail") as disable_mail,
            ):
                with self.assertRaisesRegex(RuntimeError, "nginx -t failed after scoped"):
                    instance_delete.delete_instance_artifacts(
                        SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                        root=str(root),
                        domains=["shop.example.com"],
                        delete_files=True,
                        delete_vhost=True,
                        yes=True,
                    )

        disable_mail.assert_not_called()

    def test_delete_disables_local_mail_before_destructive_steps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()
            plan = instance_delete.InstanceDeletePlan(
                root=root,
                local_php=None,
                domains=["shop.example.com"],
                nginx_paths=[],
                db_name="baza_shop",
                db_host="localhost",
                db_port="3306",
                db_user="korisnik_shop",
                db_password="secret",
                delete_files=True,
                delete_vhost=True,
                delete_db=True,
            )
            order: list[str] = []

            def disable_mail(*_args: object, **_kwargs: object) -> dict[str, object]:
                order.append("mail")
                return {"status": "ok"}

            with (
                patch.object(instance_delete, "build_delete_plan", return_value=plan),
                patch.object(instance_delete.os, "geteuid", return_value=0),
                patch("mcd_agent.local_mail.disable_local_mail", side_effect=disable_mail),
                patch.object(instance_delete, "_mysql_exec", side_effect=lambda *_a, **_k: order.append("db")),
                patch.object(instance_delete, "_remove_instance_root", side_effect=lambda *_a, **_k: order.append("files")),
                patch("mcd_agent.inventory.InstanceInventory.rescan", return_value=0),
            ):
                result = instance_delete.delete_instance_artifacts(
                    SimpleNamespace(state_db_path=str(Path(tmp) / "state.db")),
                    root=str(root),
                    domains=["shop.example.com"],
                    delete_files=True,
                    delete_vhost=True,
                    delete_db=True,
                    yes=True,
                )

        self.assertEqual(order[0], 'mail')
        self.assertEqual(order[-1], 'files')
        self.assertEqual(result["deleted"]["local_mail"], ["shop.example.com"])

    def test_delete_can_use_absolute_root_after_inventory_row_is_gone(self) -> None:
        cfg = SimpleNamespace(state_db_path="/tmp/mcd-state.db")
        root = "/var/www/ss/public_html"
        with (
            patch.object(cli, "InstanceInventory", return_value=_Inventory([])),
            patch.object(cli, "ensure_seeded"),
        ):
            self.assertEqual(
                cli._select_root_for_ops(cfg, root, allow_missing_absolute=True),
                root,
            )

    def test_other_operations_still_require_inventory_match(self) -> None:
        cfg = SimpleNamespace(state_db_path="/tmp/mcd-state.db")
        with (
            patch.object(cli, "InstanceInventory", return_value=_Inventory([])),
            patch.object(cli, "ensure_seeded"),
        ):
            with self.assertRaisesRegex(RuntimeError, "Mautic install not found"):
                cli._select_root_for_ops(cfg, "/var/www/ss/public_html")

    def test_instance_delete_main_allows_missing_absolute_root(self) -> None:
        calls: list[dict[str, object]] = []

        def select_root(_cfg: object, root: str | None, **kwargs: object) -> str:
            calls.append({"root": root, **kwargs})
            return str(root)

        with (
            patch.object(sys, "argv", [
                "mcd-cli",
                "instance-delete",
                "--root",
                "/var/www/ss/public_html",
                "--delete-files",
                "--yes",
                "--json",
            ]),
            patch.object(cli, "load_config", return_value=SimpleNamespace(state_db_path="/tmp/mcd-state.db")),
            patch.object(cli, "maybe_notify_update", return_value=None),
            patch.object(cli, "_select_root_for_ops", side_effect=select_root),
            patch.object(cli, "delete_instance_artifacts", return_value={"status": "ok"}),
            patch.object(cli, "_push_state_after_change"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        self.assertEqual(calls, [{"root": "/var/www/ss/public_html", "allow_missing_absolute": True}])

    def test_instance_state_cli_persists_non_destructive_artifact_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "source" / "public_html"
            root.mkdir(parents=True)
            output = io.StringIO()
            with (
                patch.object(sys, "argv", [
                    "mcd-cli",
                    "instance-state",
                    "--root",
                    str(root),
                    "--profile",
                    "artifact",
                    "--instance-uid",
                    "mcc-instance-001",
                    "--instance-code",
                    "7k4m2",
                    "--domain",
                    "news.example.com",
                    "--ownership-confirmed",
                    "--json",
                ]),
                patch.object(cli, "load_config", return_value=SimpleNamespace(state_db_path=str(Path(tmp) / "state.sqlite"))),
                patch.object(cli, "_push_state_after_change"),
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(cli.main(), 0)
            payload = json.loads(output.getvalue())
            self.assertEqual(payload["state"]["profile"], "artifact")
            self.assertEqual(payload["state"]["instance_uid"], "mcc-instance-001")

    def test_delete_plan_uses_inventory_db_when_local_php_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            root = tmp_path / "public_html"
            root.mkdir()
            db_path = tmp_path / "mcd-state.db"
            inv = InstanceInventory(str(db_path))
            inv.add_or_update_manual(
                name="broken-site",
                root=str(root),
                console_path=str(root / "bin" / "console"),
                local_php_path=None,
                mautic_major=7,
                db_host="localhost",
                db_port=3306,
                db_name="baza_broken_site",
                db_user="korisnik_broken_site",
                db_password="secret",
                db_table_prefix="",
            )
            cfg = SimpleNamespace(state_db_path=str(db_path))

            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                plan = instance_delete.build_delete_plan(cfg=cfg, root=str(root), delete_db=True)

        self.assertEqual(plan.db_name, "baza_broken_site")
        self.assertEqual(plan.db_host, "localhost")
        self.assertEqual(plan.db_user, "korisnik_broken_site")
        self.assertEqual(plan.db_password, "secret")

    def test_delete_plan_allows_explicit_db_name_without_local_php_db_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "public_html"
            root.mkdir()

            with patch.object(instance_delete, "_safe_root", return_value=root.resolve(strict=False)):
                plan = instance_delete.build_delete_plan(
                    root=str(root),
                    db_name="baza_partial_delete",
                    delete_db=True,
                )

        self.assertEqual(plan.db_name, "baza_partial_delete")
        self.assertEqual(plan.db_host, "")
        self.assertEqual(plan.db_user, "")

    def test_manual_command_main_still_requires_inventory_match(self) -> None:
        calls: list[dict[str, object]] = []

        def select_root(_cfg: object, root: str | None, **kwargs: object) -> str:
            calls.append({"root": root, **kwargs})
            return str(root)

        with (
            patch.object(sys, "argv", [
                "mcd-cli",
                "cache:clear",
                "--root",
                "/var/www/ss/public_html",
            ]),
            patch.object(cli, "load_config", return_value=SimpleNamespace(state_db_path="/tmp/mcd-state.db")),
            patch.object(cli, "maybe_notify_update", return_value=None),
            patch.object(cli, "_select_root_for_ops", side_effect=select_root),
            patch.object(cli, "_run_manual_command_with_scheduler", return_value=(0, "")),
            patch.object(cli, "_push_state_after_change"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cli.main(), 0)

        self.assertEqual(calls, [{"root": "/var/www/ss/public_html"}])


if __name__ == "__main__":
    unittest.main()
