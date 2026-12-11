from __future__ import annotations

import gzip
import io
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from mcd_agent.models import DBConfig, MauticInstall
import mcd_agent.instance_migrate as instance_migrate


class InstanceMigrateProbeTests(unittest.TestCase):
    def test_new_var_www_target_must_use_full_fqdn(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "www"
            target = root / "short" / "public_html"
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                payload = instance_migrate.preflight_target_relay(
                    target_root=str(target),
                    target_db_name="baza_testmove",
                    domains_json='["full.example.com"]',
                )

        self.assertFalse(payload["ok"])
        self.assertTrue(any("canonical full-FQDN path" in x for x in payload["problems"]))
        self.assertFalse(target.exists())

    def test_preflight_preserves_owned_unfinished_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            migration_root = Path(td) / "www"
            target = migration_root / "full.example.com" / "public_html"
            target.mkdir(parents=True)
            instance_migrate._write_migration_target_marker(target, domains=["full.example.com"])
            marker = instance_migrate._migration_target_marker(target)
            before = marker.read_bytes()
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", migration_root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
                patch.object(instance_migrate, "_archive_migration_target") as archive,
            ):
                payload = instance_migrate.preflight_target_relay(
                    target_root=str(target), target_db_name="db_allocated", domains_json='["full.example.com"]',
                )
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["mutation_started"])
            self.assertEqual(payload["cleanup"], [])
            self.assertEqual(marker.read_bytes(), before)
            archive.assert_not_called()

    def test_unmarked_live_target_is_not_archived_or_removed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "www"
            target = root / "full.example.com" / "public_html"
            target.mkdir(parents=True)
            sentinel = target / "index.php"
            sentinel.write_text("<?php\n", encoding="utf-8")
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                payload = instance_migrate.preflight_target_relay(
                    target_root=str(target),
                    target_db_name="baza_testmove",
                    domains_json='["full.example.com"]',
                )
            sentinel_survived = sentinel.exists()

        self.assertFalse(payload["ok"])
        self.assertTrue(sentinel_survived)
        self.assertFalse(any("target root archived" in x for x in payload["cleanup"]))

    def test_select_instance_accepts_domain_alias(self) -> None:
        inst = MauticInstall(
            instance_uid="uid-1",
            name="example.sales-snap.com",
            root="/var/www/example/public_html",
            console_path="/var/www/example/public_html/bin/console",
            primary_domain="example.sales-snap.com",
            domains=["alias.sales-snap.com"],
        )

        self.assertIs(instance_migrate._select_instance([inst], "alias.sales-snap.com"), inst)
        self.assertIs(instance_migrate._select_instance([inst], "/var/www/example/public_html"), inst)

    def test_database_probe_requires_local_binlog_for_catchup(self) -> None:
        inst = MauticInstall(
            instance_uid="uid-1",
            name="example",
            root="/var/www/example",
            console_path="/var/www/example/bin/console",
            db=DBConfig(
                host="db.example.net",
                port=3306,
                name="mautic",
                user="u",
                password="secret",
                table_prefix="",
            ),
        )

        class FakeDB:
            def __init__(self, _cfg: DBConfig) -> None:
                pass

            def fetch_rows(self, query: str, limit: int = 5000, context=None):
                if "information_schema.TABLES" in query:
                    return [{"size_bytes": 12345}]
                if "super_read_only" in query:
                    return [{"super_read_only": 0}]
                return [
                    {
                        "version": "8.0.36",
                        "version_comment": "MySQL Community Server",
                        "log_bin": 0,
                        "binlog_format": "ROW",
                        "server_id": 0,
                        "read_only": 0,
                    }
                ]

        with patch.object(instance_migrate, "MauticDB", FakeDB):
            payload = instance_migrate._database_probe(inst)

        self.assertTrue(payload["ok"])
        self.assertEqual(payload["engine"], "mysql")
        self.assertEqual(payload["size_bytes"], 12345)
        self.assertFalse(payload["catchup_supported"])
        self.assertIn("db_not_local", payload["catchup_blockers"])
        self.assertIn("source_binlog_disabled", payload["catchup_blockers"])
        self.assertIn("source_server_id_missing", payload["catchup_blockers"])

    def test_source_db_tunnel_puts_ssh_options_before_destination(self) -> None:
        class FakeProc:
            stdout = None
            stderr = None

            def poll(self):
                return None

        captured: dict[str, list[str]] = {}

        def fake_popen(argv, **_kwargs):
            captured["argv"] = list(argv)
            return FakeProc()

        with (
            patch.object(instance_migrate, "_find_free_local_port", return_value=12345),
            patch.object(instance_migrate, "_run", return_value=(0, "")),
            patch.object(instance_migrate.subprocess, "Popen", side_effect=fake_popen),
        ):
            proc, port = instance_migrate._open_source_db_tunnel(
                source_ssh_user="root",
                source_address="192.0.2.10",
                source_ssh_port=9797,
                source_ssh_key_file="/tmp/key",
                source_db_port=3306,
            )

        self.assertIsInstance(proc, FakeProc)
        self.assertEqual(port, 12345)
        argv = captured["argv"]
        self.assertEqual(argv[-1], "root@192.0.2.10")
        self.assertLess(argv.index("-N"), argv.index("root@192.0.2.10"))
        self.assertLess(argv.index("-L"), argv.index("root@192.0.2.10"))

    def test_patch_local_php_uses_target_database_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "config"
            cfg_dir.mkdir()
            (cfg_dir / "local.php").write_text(
                "<?php return array('db_host' => 'localhost', 'db_port' => '3306', "
                "'db_name' => 'baza_ss', 'db_user' => 'korisnik_ss', 'db_password' => 'old');",
                encoding="utf-8",
            )
            db = DBConfig(
                host="localhost",
                port=3306,
                name="baza_3gstore",
                user="korisnik_3gstore",
                password="newsecret",
                table_prefix="",
            )

            instance_migrate._patch_local_php_db(root, db)

            text = (cfg_dir / "local.php").read_text(encoding="utf-8")
            self.assertIn("'db_name' => 'baza_3gstore'", text)
            self.assertIn("'db_user' => 'korisnik_3gstore'", text)
            self.assertIn("'db_password' => 'newsecret'", text)

    def test_patch_local_php_instance_paths_are_target_local(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "target" / "public_html"
            cfg_dir = root / "config"
            cfg_dir.mkdir(parents=True)
            (root / "index.php").write_text("<?php\n", encoding="utf-8")
            (cfg_dir / "local.php").write_text(
                "<?php return array("
                "'cache_path' => '/var/www/mautic/var/cache', "
                "'log_path' => '/var/www/mautic/var/logs', "
                "'tmp_path' => '/var/www/mautic/var/tmp', "
                "'import_campaigns_dir' => '/var/www/mautic/var/import', "
                "'import_leads_dir' => '/var/www/mautic/var/import', "
                "'upload_dir' => '/var/www/mautic/media/files', "
                "'contact_export_dir' => '/var/www/mautic/media/files/temp', "
                "'report_temp_dir' => '/var/www/mautic/media/files/temp', "
                "'form_upload_dir' => '/var/www/mautic/media/files/form');",
                encoding="utf-8",
            )

            changed = instance_migrate._patch_local_php_instance_paths(root)

            resolved = root.resolve()
            text = (cfg_dir / "local.php").read_text(encoding="utf-8")
            self.assertIn("cache_path' => '" + str(resolved / "var" / "cache") + "'", text)
            self.assertIn("log_path' => '" + str(resolved / "var" / "logs") + "'", text)
            self.assertIn("tmp_path' => '" + str(resolved / "var" / "tmp") + "'", text)
            self.assertIn("upload_dir' => '" + str(resolved / "media" / "files") + "'", text)
            self.assertIn("form_upload_dir' => '" + str(resolved / "media" / "files" / "form") + "'", text)
            self.assertNotIn("/var/www/mautic", text)
            self.assertIn("cache_path", changed)
            self.assertTrue((resolved / "var" / "cache").is_dir())
            self.assertTrue((resolved / "media" / "files" / "temp").is_dir())

    def test_target_relay_preflight_reports_existing_target_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "public_html"
            root.mkdir()
            (root / "index.php").write_text("<?php\n", encoding="utf-8")

            with (
                patch.object(instance_migrate, "_target_db_exists", return_value=True),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                payload = instance_migrate.preflight_target_relay(
                    target_root=str(root),
                    target_db_name="baza_testmove",
                )

        self.assertFalse(payload["ok"])
        self.assertTrue(any("target root already exists" in x for x in payload["problems"]))
        self.assertTrue(any("target database already exists" in x for x in payload["problems"]))

    def test_target_direct_db_requires_password(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "target database password is required"):
            instance_migrate._target_db_from_direct_values(name="baza_test", user="korisnik_test", password="")

    def test_preflight_wipe_flags_never_mutate_root_or_database(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "target" / "public_html"
            root.mkdir(parents=True)
            sentinel = root / "index.php"
            sentinel.write_bytes(b"selected artifact")
            with (
                patch.object(instance_migrate, "_target_db_exists", return_value=True),
                patch.object(instance_migrate, "_mysql_exec") as sql,
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                payload = instance_migrate.preflight_target_relay(
                    target_root=str(root), target_db_name="db_allocated",
                    wipe_target_root=True, wipe_target_db=True,
                )
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["mutation_started"])
            self.assertEqual(payload["cleanup"], [])
            self.assertEqual(sentinel.read_bytes(), b"selected artifact")
            self.assertTrue(any("target database already exists" in p for p in payload["problems"]))
            sql.assert_not_called()

    def test_preflight_keeps_empty_target_and_does_not_create_missing_target(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            migration_root = Path(td) / "www"
            target = migration_root / "full.example.com" / "public_html"
            target.mkdir(parents=True)
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", migration_root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                for exists in (True, False):
                    if not exists:
                        target.rmdir()
                    payload = instance_migrate.preflight_target_relay(
                        target_root=str(target), target_db_name="db_allocated", domains_json='["full.example.com"]',
                        wipe_target_root=True, wipe_target_db=True,
                    )
                    self.assertTrue(payload["ok"], payload)
                    self.assertEqual(target.exists(), exists)
                    self.assertEqual(payload["cleanup"], [])
                    self.assertFalse(payload["mutation_started"])

    def test_letsencrypt_stream_has_safe_relative_members(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            live = Path(td) / "etc" / "letsencrypt" / "live" / "example.com"
            live.mkdir(parents=True)
            (live / "fullchain.pem").write_text("cert", encoding="utf-8")
            buf = io.BytesIO()

            with patch.object(instance_migrate, "_letsencrypt_paths_for_domains", return_value=[live]):
                instance_migrate.stream_source_letsencrypt(domains_json='["example.com"]', output=buf)

            buf.seek(0)
            with tarfile.open(fileobj=buf, mode="r:gz") as tf:
                names = tf.getnames()

        self.assertTrue(names)
        self.assertTrue(all(not name.startswith("/") for name in names))
        self.assertTrue(any(name.endswith("fullchain.pem") for name in names))

    def test_letsencrypt_paths_include_certificate_named_for_another_domain_when_san_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "letsencrypt"
            cert_name = "dijasporashop.sales-snap.com"
            live = root / "live" / cert_name
            archive = root / "archive" / cert_name
            renewal = root / "renewal" / f"{cert_name}.conf"
            live.mkdir(parents=True)
            archive.mkdir(parents=True)
            (live / "fullchain.pem").write_text("cert", encoding="utf-8")
            (live / "privkey.pem").write_text("key", encoding="utf-8")
            (archive / "fullchain1.pem").write_text("cert", encoding="utf-8")
            renewal.parent.mkdir(parents=True, exist_ok=True)
            renewal.write_text("renewal", encoding="utf-8")

            with (
                patch.object(instance_migrate, "LETSENCRYPT_ROOT", root),
                patch.object(instance_migrate, "_certificate_dns_names", return_value={"winwin.sales-snap.com"}),
            ):
                paths = instance_migrate._letsencrypt_paths_for_domains(["winwin.sales-snap.com"])

        self.assertEqual(paths, [live, archive, renewal])


    def test_target_finalize_defers_tls_and_registration_until_final_rescan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve() / "target"
            root.mkdir()
            instance_migrate._write_migration_target_marker(root, domains=["example.test"], instance_uid="allocated-uid", instance_code="7k4m2")
            with (
                patch.object(instance_migrate, "_patch_local_php_db"),
                patch.object(instance_migrate, "_patch_local_php_instance_paths"),
                patch.object(instance_migrate, "_external_write_nginx_vhost", return_value="external-owned-vhost"),
                patch.object(instance_migrate, "_run_checked"),
                patch.object(instance_migrate, "_target_healthcheck", return_value=["ok"]),
                patch.object(instance_migrate, "_matching_live_certificate", side_effect=AssertionError("TLS is post-DNS")),
                patch.object(instance_migrate, "InstanceInventory", side_effect=AssertionError("no early rescan")),
            ):
                result = instance_migrate.finalize_target_relay(
                    type("Cfg", (), {"state_db_path": str(root.parent / "state.db")})(),
                    target_root=str(root), target_db_name="allocated_db", target_db_user="allocated_user",
                    target_db_password="fixture", domains_json='["example.test"]', instance_uid="allocated-uid", instance_code="7k4m2",
                )
            self.assertTrue(result["ok"])
            self.assertEqual(result["phase"], "target_prepared")
            self.assertFalse(result["migration_complete"])
            self.assertTrue(result["tls_pending"])
            self.assertFalse(result["source_certificate_used"])
            self.assertEqual(result["instances"], [])
            self.assertTrue(instance_migrate._migration_target_marker(root).exists())

    def test_safe_tar_member_target_rejects_traversal(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "unsafe tar member path"):
            instance_migrate._safe_tar_member_target(Path("/"), "../etc/passwd")

    def test_nginx_web_root_prefers_mautic_docroot(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "docroot").mkdir()
            (root / "docroot" / "index.php").write_text("<?php\n", encoding="utf-8")

            self.assertEqual(instance_migrate._nginx_web_root(root), root / "docroot")

    def test_legacy_target_pull_is_rejected_before_any_action(self) -> None:
        with (
            patch.object(instance_migrate, "_prepare_migration_target") as prepare,
            patch.object(instance_migrate, "_remote_mcd") as remote,
            patch.object(instance_migrate, "_run_checked") as run,
            patch.object(instance_migrate, "InstanceInventory") as inventory,
            self.assertRaisesRegex(RuntimeError, "migration_legacy_route_disabled"),
        ):
            instance_migrate.run_target_pull_migration(
                object(), source_address="192.0.2.10", source_ssh_user="root",
                source_ssh_port=22, source_ssh_key_file="/absent/key",
                source_root="/var/www/source/public_html", target_root="/absent/target",
                domains_json='["example.com"]', target_db_name="db_allocated",
                target_db_user="usr_allocated", target_db_password="secret",
            )
        prepare.assert_not_called()
        remote.assert_not_called()
        run.assert_not_called()
        inventory.assert_not_called()

    def test_source_fallback_is_explicit_and_uses_only_migration_bindings(self) -> None:
        instance = MauticInstall(
            instance_uid="source-uid",
            name="source-code",
            root="/var/www/source/public_html",
            console_path="/var/www/source/public_html/bin/console",
            primary_domain="source.example.com",
            install_type="composer",
            runtime_user="source-runtime",
        )

        class FakeInventory:
            def __init__(self, _path: str) -> None:
                self.closed = False

            def list_instances(self):
                return [instance]

            def close(self):
                self.closed = True

        captured: dict[str, object] = {}
        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_fallback_application_root", return_value=Path(instance.root)),
            patch.object(instance_migrate, "_local_migration_host", return_value="source-host"),
            patch.object(instance_migrate, "write_fallback", side_effect=lambda **kwargs: captured.update(kwargs) or {"status": "succeeded"}),
        ):
            receipt = instance_migrate.write_source_migration_fallback(
                type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite", "mcc_host_name": "source-host"})(),
                source_root=instance.root,
                canonical_domain="example.com",
                active_host="target-host",
                active_root="/var/www/example/public_html",
                install_type=None,
                migration_receipt_revision="mcd-instance-migration-result-v1",
                migration_receipt_digest="sha256:" + "a" * 64,
            )

        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(captured["role"], "migration_artifact")
        self.assertEqual(captured["instance_uid"], "source-uid")
        self.assertEqual(captured["local_host"], "source-host")
        self.assertEqual(captured["active_host"], "target-host")
        self.assertEqual(captured["runtime_user"], "source-runtime")

    def test_target_fallback_is_a_separate_post_success_operation(self) -> None:
        target = Path("/var/www/target/public_html")
        instance = MauticInstall(
            instance_uid="target-uid",
            name="target-code",
            root=str(target),
            console_path=str(target / "bin/console"),
            primary_domain="target.example.com",
            install_type="composer",
            runtime_user="target-runtime",
        )

        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [instance]

            def close(self):
                pass

        captured: dict[str, object] = {}
        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "_fallback_application_root", return_value=target),
            patch.object(instance_migrate, "_local_migration_host", return_value="target-host"),
            patch.object(instance_migrate, "write_fallback", side_effect=lambda **kwargs: captured.update(kwargs) or {"status": "succeeded"}),
        ):
            receipt = instance_migrate.write_target_migration_fallback(
                type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})(),
                target_root=str(target),
                canonical_domain="canonical.example.com",
                install_type=None,
                migration_receipt_revision="mcd-instance-migration-result-v1",
                migration_receipt_digest="sha256:" + "b" * 64,
            )

        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(captured["role"], "active")
        self.assertEqual(captured["canonical_domain"], "canonical.example.com")
        self.assertEqual(captured["instance_uid"], "target-uid")
        self.assertEqual(captured["local_host"], "target-host")
        self.assertEqual(captured["active_host"], "target-host")
        self.assertEqual(captured["runtime_user"], "target-runtime")



    def test_source_db_stream_prefers_mariadb_dump_without_events(self) -> None:
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [
                    MauticInstall(
                        instance_uid="uid-1",
                        name="example",
                        root="/var/www/example",
                        console_path="/var/www/example/bin/console",
                    )
                ]

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"-- sql\n")
                self.stderr = io.BytesIO(b"")

            def wait(self):
                return 0

        captured: dict[str, list[str]] = {}

        def fake_popen(argv, **_kwargs):
            captured["argv"] = list(argv)
            return FakeProc()

        cfg = type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})()
        db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_source",
            user="source_user",
            password="source_password",
            table_prefix="ss_",
        )

        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_db_from_local_php", return_value=db),
            patch.object(
                instance_migrate.shutil,
                "which",
                side_effect=lambda name: "/usr/bin/mariadb-dump" if name == "mariadb-dump" else "/usr/bin/mysqldump",
            ),
            patch.object(instance_migrate.subprocess, "Popen", side_effect=fake_popen),
        ):
            output = io.BytesIO()
            instance_migrate.stream_source_db(cfg, selector="/var/www/example", output=output)

        argv = captured["argv"]
        self.assertEqual(argv[0], "/usr/bin/mariadb-dump")
        self.assertIn("--routines", argv)
        self.assertIn("--triggers", argv)
        self.assertNotIn("--events", argv)

    def test_target_db_stream_rewrites_mysql8_date_format_generated_columns(self) -> None:
        sql = (
            "CREATE TABLE `ss_campaign_leads` (\n"
            "  `date_added` datetime DEFAULT NULL,\n"
            "  `generated_date_added_hour` datetime GENERATED ALWAYS AS "
            "(date_format(`date_added`,_utf8mb4'%Y-%m-%d %H:00')) STORED COMMENT '(DC2Type:generated)',\n"
            "  `generated_date_added_day` date GENERATED ALWAYS AS "
            "(date_format(`date_added`,_utf8mb4'%Y-%m-%d')) STORED COMMENT '(DC2Type:generated)',\n"
            "  `generated_date_added_week` char(7) GENERATED ALWAYS AS "
            "(date_format(`date_added`,_utf8mb4'%Y %U')) STORED COMMENT '(DC2Type:generated)',\n"
            "  `generated_date_added_month` char(7) GENERATED ALWAYS AS "
            "(date_format(`date_added`,_utf8mb4'%Y-%m')) STORED COMMENT '(DC2Type:generated)',\n"
            "  `generated_date_added_year` year GENERATED ALWAYS AS "
            "(date_format(`date_added`,_utf8mb4'%Y')) STORED COMMENT '(DC2Type:generated)'\n"
            ") ENGINE=InnoDB;\n"
        )
        gzipped = io.BytesIO()
        with gzip.GzipFile(fileobj=gzipped, mode="wb") as gz:
            gz.write(sql.encode("utf-8"))
        gzipped.seek(0)

        class FakeStdin(io.BytesIO):
            def close(self) -> None:
                pass

        fake_stdin = FakeStdin()

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = fake_stdin
                self.stdout = io.BytesIO(b"")
                self.stderr = io.BytesIO(b"")
                self.returncode = 0

            def communicate(self):
                self.returncode = 0
                return b"", b""

            def kill(self):
                self.returncode = -9

        proc = FakeProc()

        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc),
        ):
            result = instance_migrate.import_target_db_stream(
                target_db_name="baza_target",
                target_db_user="korisnik_target",
                target_db_password="target_password",
                input_stream=gzipped,
            )

        imported_sql = fake_stdin.getvalue().decode("utf-8")
        self.assertTrue(result["ok"])
        self.assertNotIn("date_format(", imported_sql)
        self.assertIn("timestamp(date(`date_added`), maketime(hour(`date_added`),0,0))", imported_sql)
        self.assertIn("date(`date_added`)", imported_sql)
        self.assertIn("concat(year(`date_added`),' ',lpad(week(`date_added`,0),2,'0'))", imported_sql)
        self.assertIn("concat(year(`date_added`),'-',lpad(month(`date_added`),2,'0'))", imported_sql)
        self.assertIn("year(`date_added`)", imported_sql)


if __name__ == "__main__":
    unittest.main()
