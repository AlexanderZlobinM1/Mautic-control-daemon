from __future__ import annotations

import gzip
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from importlib import resources

from mcd_agent.models import DBConfig, MauticInstall
import mcd_agent.instance_migrate as instance_migrate


def _complete_db_stream(sql: bytes, stream_id: str = "a" * 32) -> io.BytesIO:
    payload = io.BytesIO()
    with gzip.GzipFile(fileobj=payload, mode="wb") as gz:
        gz.write(instance_migrate._db_stream_marker("BEGIN", stream_id))
        gz.write(sql)
        gz.write(b"\n")
        gz.write(instance_migrate._db_stream_marker("COMPLETE", stream_id))
    payload.seek(0)
    return payload


class InstanceMigrateProbeTests(unittest.TestCase):
    def setUp(self):
        activation = patch.object(instance_migrate, "_source_activation_proof", return_value={"ok": True, "nginx_config_included": True, "http_503_verified": True, "https_required": False, "https_503_verified": False, "probes": []})
        activation.start()
        self.addCleanup(activation.stop)

    def _assert_clean_source_receipt(self, receipt):
        # MCC requires this evidence before reopening focused admission or
        # completing source finalization; nested runtime_restore is insufficient.
        self.assertEqual(receipt["scope"], "instance")
        self.assertIs(receipt["host_maintenance_active"], False)
        self.assertIs(receipt["cron_stopped"], False)
        self.assertIs(type(receipt["processes_killed"]), int)
        self.assertEqual(receipt["processes_killed"], 0)
        self.assertIs(receipt["kill_orphans"], False)

    def test_migration_cli_exposes_target_certificate_and_removes_certificate_transfer(self) -> None:
        from mcd_agent.cli import _build_parser

        parser = _build_parser()
        parsed = parser.parse_args(
            [
                "instance-migrate",
                "target-issue-certificate",
                "--target-root",
                "/var/www/example/public_html",
                "--domains-json",
                '["example.sales-snap.com"]',
                "--instance-uid",
                "a1179058-985d-4117-91b8-e951fa734a66",
                "--instance-code",
                "00007",
            ]
        )

        self.assertEqual(parsed.op, "target-issue-certificate")
        for source_op in ("source-quiesce", "source-restore", "source-finalize"):
            parsed_source = parser.parse_args(
                [
                    "instance-migrate",
                    source_op,
                    "--root",
                    "/var/www/example/public_html",
                    "--domains-json",
                    '["example.sales-snap.com"]',
                    "--instance-uid",
                    "a1179058-985d-4117-91b8-e951fa734a66",
                    "--instance-code",
                    "00007",
                ]
            )
            self.assertEqual(parsed_source.op, source_op)
        for removed in ("source-stream-letsencrypt", "target-receive-letsencrypt"):
            with self.assertRaises(SystemExit), patch("sys.stderr", new=io.StringIO()):
                parser.parse_args(["instance-migrate", removed])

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
        self.assertEqual(payload["name"], "mautic")
        self.assertEqual(payload["user"], "u")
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

    def test_managed_target_cleanup_uses_exact_durable_identity_and_is_idempotent(self) -> None:
        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"
        domain = "example.sales-snap.com"
        with tempfile.TemporaryDirectory() as td:
            migration_root = Path(td) / "www"
            target = migration_root / f"{domain}_{code}" / "public_html"
            target.mkdir(parents=True)
            (target / "index.php").write_text("<?php\n", encoding="utf-8")
            instance_migrate.write_instance_identity(
                target,
                instance_uid=uid,
                instance_code=code,
                primary_domain=domain,
            )
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", migration_root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                removed = instance_migrate._remove_exact_migration_target(
                    target=target,
                    domains=[domain],
                    instance_uid=uid,
                    instance_code=code,
                )
                repeated = instance_migrate._remove_exact_migration_target(
                    target=target,
                    domains=[domain],
                    instance_uid=uid,
                    instance_code=code,
                )

        self.assertTrue(removed)
        self.assertFalse(repeated)
        self.assertFalse(target.exists())

    def test_managed_target_cleanup_rejects_different_durable_identity(self) -> None:
        code = "00007"
        domain = "example.sales-snap.com"
        with tempfile.TemporaryDirectory() as td:
            migration_root = Path(td) / "www"
            target = migration_root / f"{domain}_{code}" / "public_html"
            target.mkdir(parents=True)
            (target / "index.php").write_text("<?php\n", encoding="utf-8")
            instance_migrate.write_instance_identity(
                target,
                instance_uid="actual-instance-uid",
                instance_code=code,
                primary_domain=domain,
            )
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", migration_root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                with self.assertRaisesRegex(RuntimeError, "durable instance identity does not match"):
                    instance_migrate._remove_exact_migration_target(
                        target, domains=[domain], instance_uid="different-instance-uid", instance_code=code,
                    )
                target_survived = target.is_dir()

        self.assertTrue(target_survived)

    def test_managed_target_cleanup_accepts_exact_transient_marker(self) -> None:
        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"
        domain = "example.sales-snap.com"
        with tempfile.TemporaryDirectory() as td:
            migration_root = Path(td) / "www"
            target = migration_root / f"{domain}_{code}" / "public_html"
            target.mkdir(parents=True)
            (target / "index.php").write_text("<?php\n", encoding="utf-8")
            instance_migrate._write_migration_target_marker(
                target,
                domains=[domain],
                instance_uid=uid,
                instance_code=code,
            )
            with (
                patch.object(instance_migrate, "MIGRATION_ROOT", migration_root),
                patch.object(instance_migrate, "_target_db_exists", return_value=False),
                patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/tool"),
            ):
                result = instance_migrate._remove_exact_migration_target(
                    target, domains=[domain], instance_uid=uid, instance_code=code,
                )

        self.assertTrue(result)
        self.assertFalse(target.exists())

    def test_write_nginx_vhost_is_http_only_before_dns_cutover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            app_root = root / "app" / "public_html"
            (app_root / "docroot").mkdir(parents=True)
            (app_root / "docroot" / "index.php").write_text("<?php\n", encoding="utf-8")
            php_socket = root / "php8.3-fpm.sock"
            php_socket.touch()
            available = root / "sites-available"
            enabled = root / "sites-enabled"
            available.mkdir()
            enabled.mkdir()

            old_available = instance_migrate.NGINX_SITES_AVAILABLE
            old_enabled = instance_migrate.NGINX_SITES_ENABLED
            try:
                instance_migrate.NGINX_SITES_AVAILABLE = available
                instance_migrate.NGINX_SITES_ENABLED = enabled
                with (
                    patch.object(instance_migrate, "_ensure_nginx_sites_layout"),
                    patch.object(instance_migrate, "_detect_php_version", return_value="8.3"),
                    patch.object(instance_migrate, "_php_fpm_socket", return_value=php_socket),
                    patch.object(instance_migrate, "_run_checked", return_value=""),
                    patch.object(instance_migrate, "_nginx_supports_http2_directive", return_value=False),
                ):
                    site = instance_migrate._write_nginx_vhost(
                        root=app_root,
                        domains=["winwin.sales-snap.com"],
                        php_version="8.3",
                    )
            finally:
                instance_migrate.NGINX_SITES_AVAILABLE = old_available
                instance_migrate.NGINX_SITES_ENABLED = old_enabled

            content = Path(site).read_text(encoding="utf-8")

        self.assertIn("listen 80;", content)
        self.assertNotIn("listen 443", content)
        self.assertNotIn("ssl_certificate", content)
        self.assertNotIn("/etc/letsencrypt", content)
        self.assertIn("# BEGIN MCD managed form embed", content)
        self.assertIn("frame-ancestors 'self'", content)

    def test_target_finalize_prepares_http_vhost_without_source_certificate(self) -> None:
        db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_target",
            user="target_user",
            password="target_password",
            table_prefix="",
        )
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def rescan(self, _config):
                raise AssertionError("finalize must not register target")

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "public_html"
            target.mkdir()
            instance_migrate._write_migration_target_marker(
                target,
                domains=["example.sales-snap.com"],
                instance_uid="a1179058-985d-4117-91b8-e951fa734a66",
                instance_code="00007",
            )
            with (
                patch.object(instance_migrate, "_target_db_from_direct_values", return_value=db),
                patch.object(instance_migrate, "_patch_local_php_db"),
                patch.object(instance_migrate, "_patch_local_php_instance_paths"),
                patch.object(instance_migrate, "_write_nginx_vhost", return_value="/etc/nginx/sites-available/example.conf"),
                patch.object(instance_migrate, "_run_checked", return_value=""),
                patch.object(instance_migrate, "_target_healthcheck", return_value=["ok"]),
                patch.object(instance_migrate, "write_instance_identity"),
                patch.object(instance_migrate, "identity_readback", return_value={"status": "ok"}),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            ):
                result = instance_migrate.finalize_target_relay(
                    type("Cfg", (), {"state_db_path": str(Path(td) / "state.sqlite")})(),
                    target_root=str(target),
                    target_db_name="baza_target",
                    target_db_user="target_user",
                    target_db_password="target_password",
                    domains_json='["example.sales-snap.com"]',
                    instance_uid="a1179058-985d-4117-91b8-e951fa734a66",
                    instance_code="00007",
                )

            marker = instance_migrate._read_migration_target_marker(target)

        self.assertTrue(result["ok"])
        self.assertEqual(result["phase"], "target_prepared")
        self.assertFalse(result["migration_complete"])
        self.assertTrue(result["dns_cutover_ready"])
        self.assertTrue(result["tls_pending"])
        self.assertFalse(result["source_certificate_used"])
        self.assertEqual(result["next_operation"], "target-issue-certificate")
        self.assertEqual(marker["phase"], "target_prepared")

    def test_target_finalize_rejects_identity_mismatch_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "public_html"
            target.mkdir()
            instance_migrate._write_migration_target_marker(
                target,
                domains=["example.sales-snap.com"],
                instance_uid="a1179058-985d-4117-91b8-e951fa734a66",
                instance_code="00007",
            )
            with (
                patch.object(instance_migrate, "_patch_local_php_db") as patch_db,
                patch.object(instance_migrate, "_write_nginx_vhost") as write_vhost,
                self.assertRaisesRegex(RuntimeError, "UID does not match"),
            ):
                instance_migrate.finalize_target_relay(
                    type("Cfg", (), {"state_db_path": str(Path(td) / "state.sqlite")})(),
                    target_root=str(target),
                    target_db_name="baza_target",
                    target_db_user="target_user",
                    target_db_password="target_password",
                    domains_json='["example.sales-snap.com"]',
                    instance_uid="different-uid",
                    instance_code="00007",
                )

            patch_db.assert_not_called()
            write_vhost.assert_not_called()

    def test_target_certificate_success_requires_source_finalize(self) -> None:
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def rescan(self, _config):
                raise AssertionError("certificate must not register target")

        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"
        domains = ["example.sales-snap.com", "alias.sales-snap.com"]
        captured: dict[str, list[str]] = {}

        def fake_certbot(args, *, timeout_sec):
            captured["args"] = list(args)
            return 0, "ok"

        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "public_html"
            target.mkdir()
            instance_migrate._write_migration_target_marker(
                target,
                domains=domains,
                instance_uid=uid,
                instance_code=code,
            )
            instance_migrate._mark_migration_target_prepared(target)
            with (
                patch.object(
                    instance_migrate,
                    "identity_readback",
                    return_value={
                        "instance_uid": uid,
                        "instance_code": code,
                        "primary_domain": domains[0],
                        "root": str(target.resolve()),
                    },
                ),
                patch.object(instance_migrate, "_detect_php_version", return_value="8.3"),
                patch.object(instance_migrate, "_run_certbot", side_effect=fake_certbot),
                patch.object(
                    instance_migrate,
                    "_load_pem_certificate_identity",
                    return_value={
                        "status": "ok",
                        "dns_names": domains,
                        "not_after": "2027-02-19T00:00:00+00:00",
                    },
                ),
                patch.object(instance_migrate, "_verify_image_https", return_value={"status": "ok", "tls_verified": True}),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            ):
                result = instance_migrate.issue_target_certificate(
                    type("Cfg", (), {"state_db_path": str(Path(td) / "state.sqlite")})(),
                    target_root=str(target),
                    domains_json='["example.sales-snap.com","alias.sales-snap.com"]',
                    instance_uid=uid,
                    instance_code=code,
                    php_version="8.3",
                )

            marker_exists = instance_migrate._migration_target_marker(target).exists()
            marker = instance_migrate._read_migration_target_marker(target)

        self.assertTrue(result["ok"])
        self.assertFalse(result["migration_complete"])
        self.assertEqual(result["phase"], "target_tls_verified")
        self.assertEqual(result["next_operation"], "source-finalize")
        self.assertFalse(result["rollback_required"])
        self.assertTrue(marker_exists)
        self.assertEqual(marker["phase"], "target_tls_verified")
        self.assertEqual(captured["args"].count("-d"), 2)
        self.assertIn("--cert-name", captured["args"])
        self.assertEqual(len(result["instances"]), 1)
        self.assertEqual(result["instances"][0]["instance_uid"], uid)
        self.assertEqual(result["instances"][0]["instance_code"], code)
        self.assertEqual(result["instances"][0]["root"], str(target.resolve()))
        self.assertEqual(result["instances"][0]["observed_at_utc"], result["completed_at_utc"])
        self.assertTrue(
            {
                "schema", "ok", "phase", "migration_complete", "target_root", "domains",
                "instance_uid", "instance_code", "identity", "source_certificate_used",
                "rollback_required", "rollback_contract", "target_ready", "tls_pending",
                "next_operation", "certificate", "verification", "instances", "completed_at_utc",
            }.issubset(result)
        )

    def test_target_certificate_failure_requires_dns_and_source_rollback(self) -> None:
        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "public_html"
            target.mkdir()
            instance_migrate._write_migration_target_marker(
                target,
                domains=["example.sales-snap.com"],
                instance_uid=uid,
                instance_code=code,
            )
            instance_migrate._mark_migration_target_prepared(target)
            with (
                patch.object(instance_migrate, "identity_readback", return_value={"status": "ok"}),
                patch.object(instance_migrate, "_detect_php_version", return_value="8.3"),
                patch.object(instance_migrate, "_run_certbot", return_value=(1, "challenge failed")),
            ):
                result = instance_migrate.issue_target_certificate(
                    type("Cfg", (), {"state_db_path": str(Path(td) / "state.sqlite")})(),
                    target_root=str(target),
                    domains_json='["example.sales-snap.com"]',
                    instance_uid=uid,
                    instance_code=code,
                )
            marker = instance_migrate._read_migration_target_marker(target)

        self.assertFalse(result["ok"])
        self.assertFalse(result["migration_complete"])
        self.assertTrue(result["rollback_required"])
        self.assertEqual(result["phase"], "certificate_failed")
        self.assertEqual(result["error_code"], "certbot_failed")
        self.assertEqual(result["rollback_contract"]["dns"], "restore_source_route")
        self.assertEqual(marker["state"], "failed")
        self.assertTrue(
            {
                "schema", "ok", "phase", "migration_complete", "target_root", "domains",
                "instance_uid", "instance_code", "identity", "source_certificate_used",
                "rollback_required", "rollback_contract", "error_code", "error", "failed_at_utc",
            }.issubset(result)
        )

    def test_target_certificate_preflight_failure_is_a_strict_json_receipt(self) -> None:
        result = instance_migrate.issue_target_certificate(
            type("Cfg", (), {"state_db_path": "/tmp/state.sqlite"})(),
            target_root="/var/www/missing/public_html",
            domains_json='["example.sales-snap.com"]',
            instance_uid="a1179058-985d-4117-91b8-e951fa734a66",
            instance_code="00007",
        )

        self.assertFalse(result["ok"])
        self.assertEqual(result["phase"], "certificate_failed")
        self.assertEqual(result["error_code"], "preflight_failed")
        self.assertTrue(result["rollback_required"])
        json.dumps(result)

    def test_source_operation_preflight_failures_are_strict_json_receipts(self) -> None:
        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"

        class EmptyInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return []

        with tempfile.TemporaryDirectory() as td, patch.object(
            instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", Path(td) / "source-state"
        ), patch.object(instance_migrate, "InstanceInventory", EmptyInventory), patch.object(
            instance_migrate, "ensure_seeded"
        ):
            cfg = type(
                "Cfg",
                (),
                {
                    "state_db_path": str(Path(td) / "state.sqlite"),
                    "scheduler_pause_flag_path": str(Path(td) / "scheduler.pause"),
                },
            )()
            quiesce = instance_migrate.quiesce_migration_source(
                cfg,
                selector="/var/www/missing/public_html",
                domains_json='["example.sales-snap.com"]',
                instance_uid=uid,
                instance_code=code,
            )
            restore = instance_migrate.restore_migration_source(
                cfg,
                selector="/var/www/missing/public_html",
                domains_json='["example.sales-snap.com"]',
                instance_uid=uid,
                instance_code=code,
            )
            finalize = instance_migrate.finalize_migration_source(
                cfg,
                selector="/var/www/missing/public_html",
                domains_json='["example.sales-snap.com"]',
                instance_uid=uid,
                instance_code=code,
            )

        expected = {
            "source-quiesce": (
                quiesce,
                {
                    "schema", "ok", "phase", "source_quiescent", "source_authoritative",
                    "source_root", "domains", "instance_uid", "instance_code",
                    "identity_adoption",
                    "maintenance_vhost_active", "maintenance_vhost_static_503", "task_drain",
                    "web_request_drain", "preservation", "error", "restore_errors", "rollback_required",
                },
            ),
            "source-restore": (
                restore,
                {
                    "schema", "ok", "phase", "source_authoritative", "source_quiescent",
                    "original_vhost_active", "source_root", "domains", "instance_uid",
                    "instance_code", "identity_adoption", "preservation", "runtime_restore", "error",
                    "rollback_required", "retryable",
                },
            ),
            "source-finalize": (
                finalize,
                {
                    "schema", "ok", "phase", "migration_complete", "source_authoritative",
                    "source_quiescent", "recoverable_artifact", "maintenance_vhost_active",
                    "source_root", "domains", "instance_uid", "instance_code", "artifact_state",
                    "identity_adoption", "preservation", "runtime_restore", "error", "rollback_required", "retryable",
                },
            ),
        }
        for operation, (receipt, fields) in expected.items():
            self.assertFalse(receipt["ok"], operation)
            self.assertTrue(fields.issubset(receipt), operation)
            json.dumps(receipt)

    def _source_migration_fixture(self, td: str):
        uid = "a1179058-985d-4117-91b8-e951fa734a66"
        code = "00007"
        domain = "example.sales-snap.com"
        base = Path(td).resolve()
        root = base / "source" / "public_html"
        root.mkdir(parents=True)
        (root / "index.php").write_text("<?php\n", encoding="utf-8")
        instance_migrate.write_instance_identity(
            root,
            instance_uid=uid,
            instance_code=code,
            primary_domain=domain,
        )
        available = base / "nginx" / "sites-available"
        enabled = base / "nginx" / "sites-enabled"
        available.mkdir(parents=True)
        enabled.mkdir(parents=True)
        original = available / "example.conf"
        original_text = (
            "server {\n"
            "    listen 80;\n"
            "    listen 443 ssl;\n"
            f"    server_name {domain};\n"
            f"    root {root};\n"
            "    ssl_certificate /etc/letsencrypt/live/example/fullchain.pem;\n"
            "    ssl_certificate_key /etc/letsencrypt/live/example/privkey.pem;\n"
            "    location ~ \\.php$ { fastcgi_pass unix:/run/php/php8.3-fpm.sock; }\n"
            "}\n"
        )
        original.write_text(original_text, encoding="utf-8")
        active = enabled / "example.conf"
        active.symlink_to(original)
        install = MauticInstall(
            instance_uid=uid,
            instance_code=code,
            name=domain,
            root=str(root),
            console_path=str(root / "bin" / "console"),
            primary_domain=domain,
            domains=[domain],
        )
        cfg = type(
            "Cfg",
            (),
            {
                "state_db_path": str(base / "state.sqlite"),
                "scheduler_pause_flag_path": str(base / "mcd" / "scheduler.pause"),
            },
        )()
        instance_migrate.instance_maintenance(cfg, install, action="on")
        return uid, code, domain, root, original, original_text, active, available, enabled, install, cfg

    def test_source_quiesce_materializes_missing_legacy_marker_from_exact_mcc_identity(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, _original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            marker = root / instance_migrate.INSTANCE_IDENTITY_MARKER
            marker.unlink()
            install.instance_uid = "legacy-domain-derived-uid"
            install.instance_code = None
            FakeInventory.installs = [install]
            state_root = Path(td) / "mcd" / "source-state"
            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", Path(td) / "mcd" / "maintenance"),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
                patch.object(instance_migrate, "collect_maintenance_state", return_value={"cron_marker_present": False}),
                patch.object(instance_migrate, "stop_cron_service", return_value={"ok": True}),
                patch.object(instance_migrate, "_focused_source_drain", return_value={"ok": True}),
                patch.object(instance_migrate, "_drain_reloaded_nginx_workers", return_value={"ok": True}),
                patch.object(instance_migrate, "restore_cron_service_if_needed", return_value={"ok": True}),
                patch.object(instance_migrate, "_run_checked", return_value=""),
            ):
                result = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )
                maintenance_target = active.readlink()
                restored = instance_migrate.restore_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )
                restored_again = instance_migrate.restore_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            observed = instance_migrate.read_instance_identity(root)
            persisted = json.loads((state_root / f"{uid}.json").read_text(encoding="utf-8"))
            self.assertTrue(result["ok"])
            self.assertTrue(result["identity_adoption"]["materialized_from_mcc"])
            self.assertEqual(result["identity_adoption"]["reason"], "legacy_source_marker_missing")
            self.assertEqual(result["identity_adoption"]["inventory_identity"]["instance_uid"], "legacy-domain-derived-uid")
            self.assertNotEqual(maintenance_target, original)
            self.assertEqual(result["preservation"]["original_symlink_target"], str(original))
            self.assertEqual(persisted["original_symlink_target"], str(original))
            self.assertTrue(restored["ok"])
            self.assertEqual(restored["preservation"]["original_symlink_target"], str(original))
            self.assertTrue(restored_again["ok"])
            self.assertEqual(restored_again["preservation"]["original_symlink_target"], str(original))
            self.assertEqual(active.readlink(), original)
            self.assertEqual(observed["instance_uid"], uid)
            self.assertEqual(observed["instance_code"], code)
            self.assertEqual(observed["primary_domain"], domain)

    def test_source_quiesce_never_overwrites_invalid_existing_identity_marker(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, _original, _original_text, _active, _available, _enabled, install, cfg = self._source_migration_fixture(td)
            marker = root / instance_migrate.INSTANCE_IDENTITY_MARKER
            marker.write_text("{invalid\n", encoding="utf-8")
            before = marker.read_bytes()
            FakeInventory.installs = [install]
            with (
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", Path(td) / "mcd" / "source-state"),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
            ):
                result = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            self.assertFalse(result["ok"])
            self.assertIn("present but invalid", result["error"])
            self.assertEqual(marker.read_bytes(), before)
            self.assertEqual(result["identity_adoption"], {})

    def test_legacy_identity_adoption_requires_exact_root_and_inventory_domain(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, _original, _original_text, _active, _available, _enabled, install, cfg = self._source_migration_fixture(td)
            marker = root / instance_migrate.INSTANCE_IDENTITY_MARKER
            marker.unlink()
            install.instance_uid = "legacy-domain-derived-uid"
            install.instance_code = None
            FakeInventory.installs = [install]
            with (
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", Path(td) / "mcd" / "source-state"),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
            ):
                non_root = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=domain,
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )
                wrong_domain = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json='["other.sales-snap.com"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            self.assertFalse(non_root["ok"])
            self.assertIn("exact absolute source root", non_root["error"])
            self.assertFalse(wrong_domain["ok"])
            self.assertIn("inventory primary domain", wrong_domain["error"])
            self.assertFalse(marker.exists())

    def test_source_quiesce_uses_static_503_and_rollback_restores_original_symlink(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

            def rescan(self, _config):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            FakeInventory.installs = [install]
            state_root = Path(td) / "mcd" / "source-state"
            maintenance_root = Path(td) / "mcd" / "maintenance"
            atomic_symlink_replace = instance_migrate._atomic_symlink_replace
            snapshot_before_switch = {}

            def observed_atomic_symlink_replace(link: Path, target: str) -> None:
                if not snapshot_before_switch:
                    state_path = state_root / f"{uid}.json"
                    snapshot_before_switch.update(json.loads(state_path.read_text(encoding="utf-8")))
                atomic_symlink_replace(link, target)

            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", maintenance_root),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
                patch.object(instance_migrate, "collect_maintenance_state", return_value={"cron_marker_present": False}),
                patch.object(instance_migrate, "stop_cron_service", side_effect=AssertionError("host cron must not stop")),
                patch.object(
                    instance_migrate,
                    "_focused_source_drain",
                    return_value={"ok": True, "stable_snapshots": 3, "tracked_running": 0},
                ),
                patch.object(
                    instance_migrate,
                    "_drain_reloaded_nginx_workers",
                    return_value={"ok": True, "stable_snapshots": 3, "remaining_worker_pids": []},
                ),
                patch.object(instance_migrate, "restore_cron_service_if_needed", side_effect=AssertionError("host cron must not change")),
                patch.object(instance_migrate, "_atomic_symlink_replace", side_effect=observed_atomic_symlink_replace),
                patch.object(instance_migrate, "_run_checked", return_value=""),
            ):
                quiesced = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )
                maintenance_config = Path(quiesced["preservation"]["original_config"]).parent / f"zz-mcd-migration-maintenance-{code}.conf"
                active_target_during_quiescence = (active.parent / active.readlink()).resolve()
                maintenance_text = maintenance_config.read_text(encoding="utf-8")
                restored = instance_migrate.restore_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            self.assertTrue(quiesced["ok"])
            self.assertTrue(quiesced["source_quiescent"])
            self.assertEqual(quiesced["scope"], "instance")
            self.assertFalse(quiesced["host_maintenance_active"])
            self.assertFalse(quiesced["cron_stopped"])
            self.assertEqual(quiesced["processes_killed"], 0)
            self.assertFalse(quiesced["kill_orphans"])
            self.assertTrue(instance_migrate.instance_maintenance(cfg, install, action="status")["active"])
            self.assertFalse(Path(cfg.scheduler_pause_flag_path).exists())
            self.assertTrue(
                {
                    "schema", "ok", "phase", "source_quiescent", "source_authoritative",
                    "source_root", "domains", "instance_uid", "instance_code",
                    "identity_adoption",
                    "maintenance_vhost_active", "maintenance_vhost_static_503", "task_drain",
                    "web_request_drain", "preservation",
                }.issubset(quiesced)
            )
            self.assertIn("return 503", maintenance_text)
            self.assertIn("listen 443 ssl", maintenance_text)
            self.assertIn("/etc/letsencrypt/live/example/fullchain.pem", maintenance_text)
            self.assertNotIn("fastcgi", maintenance_text.lower())
            self.assertNotIn("proxy_pass", maintenance_text.lower())
            self.assertEqual(active_target_during_quiescence, maintenance_config.resolve())
            self.assertEqual(snapshot_before_switch["original_symlink_target"], str(original))
            self.assertNotIn("original_link_target", snapshot_before_switch)
            self.assertEqual(quiesced["preservation"]["original_symlink_target"], str(original))
            self.assertNotIn("original_link_target", quiesced["preservation"])
            self.assertEqual(original.read_text(encoding="utf-8"), original_text)
            self.assertTrue(restored["ok"])
            self.assertTrue(
                {
                    "schema", "ok", "phase", "source_authoritative", "source_quiescent",
                    "original_vhost_active", "source_root", "domains", "instance_uid",
                    "instance_code", "identity_adoption", "preservation", "runtime_restore",
                }.issubset(restored)
            )
            self.assertEqual(active.readlink(), original)
            self.assertEqual(restored["preservation"]["original_symlink_target"], str(original))
            self.assertTrue(restored["preservation"]["original_config_unchanged"])
            self._assert_clean_source_receipt(restored)

    def test_source_finalize_keeps_files_and_vhost_as_recoverable_artifact(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

            def rescan(self, _config):
                return []

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            FakeInventory.installs = [install]
            state_root = Path(td) / "mcd" / "source-state"
            maintenance_root = Path(td) / "mcd" / "maintenance"
            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", maintenance_root),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
                patch.object(instance_migrate, "collect_maintenance_state", return_value={"cron_marker_present": False}),
                patch.object(instance_migrate, "stop_cron_service", return_value={"ok": True}),
                patch.object(instance_migrate, "_focused_source_drain", return_value={"ok": True}),
                patch.object(instance_migrate, "_drain_reloaded_nginx_workers", return_value={"ok": True}),
                patch.object(instance_migrate, "restore_cron_service_if_needed", return_value={"ok": True}),
                patch.object(instance_migrate, "_run_checked", return_value=""),
            ):
                quiesced = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )
                maintenance_target = (active.parent / active.readlink()).resolve()
                finalized = instance_migrate.finalize_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            state = json.loads((root / ".mcd" / "state" / "instance-state.json").read_text(encoding="utf-8"))
            self.assertTrue(quiesced["ok"])
            self.assertTrue(finalized["ok"])
            self.assertTrue(finalized["migration_complete"])
            self._assert_clean_source_receipt(finalized)
            self.assertTrue(
                {
                    "schema", "ok", "phase", "migration_complete", "source_authoritative",
                    "source_quiescent", "recoverable_artifact", "maintenance_vhost_active",
                    "source_root", "domains", "instance_uid", "instance_code", "artifact_state",
                    "identity_adoption", "preservation", "runtime_restore",
                }.issubset(finalized)
            )
            self.assertFalse(finalized["source_authoritative"])
            self.assertTrue(finalized["recoverable_artifact"])
            self.assertEqual(finalized["preservation"]["original_symlink_target"], str(original))
            self.assertEqual(state["profile"], "artifact")
            self.assertTrue(root.is_dir())
            self.assertEqual(original.read_text(encoding="utf-8"), original_text)
            self.assertEqual((active.parent / active.readlink()).resolve(), maintenance_target)

    def test_source_restore_rejects_legacy_or_conflicting_symlink_snapshot(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        for invalid_snapshot in ("legacy_alias_only", "conflicting_canonical", "missing_scope", "host_scope"):
            with self.subTest(invalid_snapshot=invalid_snapshot), tempfile.TemporaryDirectory() as td:
                uid, code, domain, root, original, _original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
                FakeInventory.installs = [install]
                state_root = Path(td) / "mcd" / "source-state"
                with (
                    patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                    patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                    patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                    patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", Path(td) / "mcd" / "maintenance"),
                    patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                    patch.object(instance_migrate, "ensure_seeded"),
                    patch.object(instance_migrate, "collect_maintenance_state", return_value={"cron_marker_present": False}),
                    patch.object(instance_migrate, "stop_cron_service", return_value={"ok": True}),
                    patch.object(instance_migrate, "_focused_source_drain", return_value={"ok": True}),
                    patch.object(instance_migrate, "_drain_reloaded_nginx_workers", return_value={"ok": True}),
                    patch.object(instance_migrate, "restore_cron_service_if_needed", return_value={"ok": True}),
                    patch.object(instance_migrate, "_run_checked", return_value=""),
                ):
                    quiesced = instance_migrate.quiesce_migration_source(
                        cfg,
                        selector=str(root),
                        domains_json=f'["{domain}"]',
                        instance_uid=uid,
                        instance_code=code,
                    )
                    maintenance_target = active.readlink()
                    state_path = state_root / f"{uid}.json"
                    state = json.loads(state_path.read_text(encoding="utf-8"))
                    self.assertNotIn("original_link_target", state)
                    if invalid_snapshot == "legacy_alias_only":
                        state.pop("original_symlink_target")
                        state["original_link_target"] = str(original)
                    elif invalid_snapshot == "conflicting_canonical":
                        state["original_symlink_target"] = str(available / "wrong.conf")
                    elif invalid_snapshot == "missing_scope":
                        state.pop("maintenance_scope")
                    else:
                        state["maintenance_scope"] = "host"
                    state_path.write_text(json.dumps(state), encoding="utf-8")
                    restored = instance_migrate.restore_migration_source(
                        cfg,
                        selector=str(root),
                        domains_json=f'["{domain}"]',
                        instance_uid=uid,
                        instance_code=code,
                    )

                self.assertTrue(quiesced["ok"])
                self.assertFalse(restored["ok"])
                self.assertEqual(restored["phase"], "source_restore_failed")
                self.assertTrue(restored["rollback_required"])
                self.assertEqual(active.readlink(), maintenance_target)
                if invalid_snapshot in {"missing_scope", "host_scope"}:
                    with patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root):
                        finalized = instance_migrate.finalize_migration_source(
                            cfg, selector=str(root), domains_json=f'["{domain}"]',
                            instance_uid=uid, instance_code=code,
                        )
                    self.assertFalse(finalized["ok"])
                    self.assertIn("instance-scoped maintenance evidence", finalized["error"])
                    self.assertEqual(active.readlink(), maintenance_target)
                    self.assertFalse((root / ".mcd" / "state" / "instance-state.json").exists())

    def test_source_quiesce_rejects_broken_original_symlink(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, _original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            FakeInventory.installs = [install]
            original.unlink()
            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", Path(td) / "mcd" / "source-state"),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
            ):
                result = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            self.assertFalse(result["ok"])
            self.assertIn("active source nginx symlink was not found", result["error"])
            self.assertTrue(active.is_symlink())
            self.assertFalse(active.exists())

    def test_source_quiesce_failure_restores_original_vhost_and_runtime(self) -> None:
        class FakeInventory:
            installs = []

            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return list(self.installs)

        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, original_text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            FakeInventory.installs = [install]
            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", Path(td) / "mcd" / "source-state"),
                patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", Path(td) / "mcd" / "maintenance"),
                patch.object(instance_migrate, "InstanceInventory", FakeInventory),
                patch.object(instance_migrate, "ensure_seeded"),
                patch.object(instance_migrate, "collect_maintenance_state", return_value={"cron_marker_present": False}),
                patch.object(instance_migrate, "stop_cron_service", return_value={"ok": True}),
                patch.object(
                    instance_migrate,
                    "_focused_source_drain",
                    return_value={"ok": False, "tracked_running": 1, "drain_timed_out": True},
                ),
                patch.object(instance_migrate, "restore_cron_service_if_needed", return_value={"ok": True}),
                patch.object(instance_migrate, "_run_checked", return_value=""),
            ):
                result = instance_migrate.quiesce_migration_source(
                    cfg,
                    selector=str(root),
                    domains_json=f'["{domain}"]',
                    instance_uid=uid,
                    instance_code=code,
                )

            self.assertFalse(result["ok"])
            self.assertEqual(result["phase"], "source_quiesce_failed")
            self.assertFalse(result["rollback_required"])
            self.assertEqual(active.readlink(), original)
            self.assertEqual(original.read_text(encoding="utf-8"), original_text)
            self.assertFalse(Path(cfg.scheduler_pause_flag_path).exists())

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

    def test_nginx_sites_layout_is_created_for_target_finalize(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            available = root / "sites-available"
            enabled = root / "sites-enabled"

            old_available = instance_migrate.NGINX_SITES_AVAILABLE
            old_enabled = instance_migrate.NGINX_SITES_ENABLED
            try:
                instance_migrate.NGINX_SITES_AVAILABLE = available
                instance_migrate.NGINX_SITES_ENABLED = enabled
                with patch.object(instance_migrate, "ensure_nginx_baseline", return_value={"status": "ok"}):
                    instance_migrate._ensure_nginx_sites_layout()

                self.assertTrue(available.is_dir())
                self.assertTrue(enabled.is_dir())
            finally:
                instance_migrate.NGINX_SITES_AVAILABLE = old_available
                instance_migrate.NGINX_SITES_ENABLED = old_enabled

    def test_generated_target_nginx_vhost_is_ipv4_only(self) -> None:
        template = resources.files("mcd_agent.templates.nginx").joinpath("instance_migrate_vhost.conf").read_text(encoding="utf-8")

        self.assertIn("{{LISTEN_DIRECTIVES}}", template)
        self.assertNotIn("listen [::]", template)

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
            patch.object(instance_migrate, "_dump_supports_network_timeout", return_value=True),
            patch.object(instance_migrate, "_dump_supports_option", return_value=True),
        ):
            output = io.BytesIO()
            instance_migrate.stream_source_db(cfg, selector="/var/www/example", output=output)

        argv = captured["argv"]
        self.assertEqual(argv[0], "/usr/bin/mariadb-dump")
        self.assertIn("--routines", argv)
        self.assertIn("--triggers", argv)
        self.assertIn("--max-allowed-packet=1073741824", argv)
        self.assertIn("--network-timeout", argv)
        self.assertIn(
            "--init-command=SET SESSION net_write_timeout=31536000, net_read_timeout=31536000",
            argv,
        )
        self.assertNotIn("--events", argv)

    def test_source_db_stream_emits_complete_large_table_only_after_dump_success(self) -> None:
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [
                    MauticInstall(
                        instance_uid="uid-large",
                        name="large",
                        root="/var/www/large",
                        console_path="/var/www/large/bin/console",
                    )
                ]

        audit_rows = b"INSERT INTO `ss_audit_log` VALUES (1,'payload');\n" * 40000

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(audit_rows)

            def wait(self):
                return 0

        cfg = type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})()
        db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_large",
            user="source_user",
            password="source_password",
            table_prefix="ss_",
        )

        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_db_from_local_php", return_value=db),
            patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/mariadb-dump"),
            patch.object(instance_migrate, "_dump_supports_network_timeout", return_value=False),
            patch.object(instance_migrate.subprocess, "Popen", return_value=FakeProc()),
            patch.object(instance_migrate.secrets, "token_hex", return_value="b" * 32),
        ):
            class SlowOutput(io.BytesIO):
                def write(self, value):
                    time.sleep(0.001)
                    return super().write(value)

            output = SlowOutput()
            result = instance_migrate.stream_source_db(cfg, selector="/var/www/large", output=output)

        with gzip.GzipFile(fileobj=io.BytesIO(output.getvalue()), mode="rb") as gz:
            emitted = gz.read()
        self.assertEqual(result, 0)
        self.assertTrue(emitted.startswith(instance_migrate._db_stream_marker("BEGIN", "b" * 32)))
        self.assertIn(audit_rows, emitted)
        self.assertTrue(emitted.rstrip().endswith(instance_migrate._db_stream_marker("COMPLETE", "b" * 32).rstrip()))

    def test_source_db_stream_propagates_dump_failure_with_error_fence(self) -> None:
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [
                    MauticInstall(
                        instance_uid="uid-failed",
                        name="failed",
                        root="/var/www/failed",
                        console_path="/var/www/failed/bin/console",
                    )
                ]

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"INSERT INTO `ss_audit_log` VALUES (353013);\n")

            def wait(self):
                return 3

        def fake_popen(_argv, **kwargs):
            kwargs["stderr"].write(
                b"mariadb-dump: Error 2013: Lost connection to server during query "
                b"when dumping table ss_audit_log at row: 353013\n"
            )
            return FakeProc()

        cfg = type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})()
        db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_failed",
            user="source_user",
            password="source_password",
            table_prefix="ss_",
        )
        output = io.BytesIO()
        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_db_from_local_php", return_value=db),
            patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/mariadb-dump"),
            patch.object(instance_migrate, "_dump_supports_network_timeout", return_value=False),
            patch.object(instance_migrate.subprocess, "Popen", side_effect=fake_popen),
        ):
            with self.assertRaisesRegex(RuntimeError, r"rc=3.*Lost connection.*ss_audit_log"):
                instance_migrate.stream_source_db(cfg, selector="/var/www/failed", output=output)

        # The source is now a backpressured relay: partial gzip bytes may have
        # crossed the transport, but the producer's primary rc/stderr is still
        # carried in-band and the completion fence never appears.
        self.assertNotEqual(output.getvalue(), b"")
        with gzip.GzipFile(fileobj=io.BytesIO(output.getvalue()), mode="rb") as gz:
            emitted = gz.read()
        self.assertIn(b"MCD-DB-STREAM-V1 BEGIN", emitted)
        self.assertNotIn(b" MCD-DB-STREAM-V1 COMPLETE ", emitted)
        error_lines = [line for line in emitted.splitlines() if b" MCD-DB-STREAM-V1 ERROR " in line]
        self.assertEqual(len(error_lines), 1)
        stream_id = instance_migrate._stream_begin_id(emitted.splitlines(keepends=True)[0])
        error = instance_migrate._parse_db_stream_error(error_lines[0] + b"\n", stream_id=stream_id)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error["rc"], 3)
        self.assertIn("ss_audit_log", error["detail"])

    def test_target_db_cleans_partial_import_after_truncated_source(self) -> None:
        truncated = io.BytesIO()
        with gzip.GzipFile(fileobj=truncated, mode="wb") as gz:
            gz.write(instance_migrate._db_stream_marker("BEGIN", "c" * 32))
            gz.write(b"CREATE TABLE `ss_audit_log` (`id` int);\n")
            gz.write(b"INSERT INTO `ss_audit_log` VALUES (1);\n")
        truncated.seek(0)

        class FakeStdin(io.BytesIO):
            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = FakeStdin()
                self.returncode = 0

            def communicate(self):
                return b"", b""

            def kill(self):
                self.returncode = -9

        proc = FakeProc()
        with (
            patch.object(instance_migrate, "_prepare_target_db") as prepare,
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc) as popen,
            patch.object(instance_migrate, "_mysql_exec") as mysql_exec,
        ):
            with self.assertRaisesRegex(RuntimeError, "completion marker is missing"):
                instance_migrate.import_target_db_stream(
                    target_db_name="baza_target",
                    target_db_user="korisnik_target",
                    target_db_password="target_password",
                    input_stream=truncated,
                )

        prepare.assert_called_once()
        popen.assert_called_once()
        mysql_exec.assert_any_call("DROP DATABASE IF EXISTS `baza_target`", timeout_sec=20)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'localhost'", timeout_sec=3)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'127.0.0.1'", timeout_sec=3)

    def test_target_db_preserves_source_stream_error_and_cleans_partial_db(self) -> None:
        source = io.BytesIO()
        with gzip.GzipFile(fileobj=source, mode="wb") as gz:
            gz.write(instance_migrate._db_stream_marker("BEGIN", "d" * 32))
            gz.write(b"CREATE TABLE `ss_audit_log` (`id` int);\n")
            gz.write(
                instance_migrate._db_stream_error_marker(
                    "d" * 32,
                    rc=3,
                    detail="mariadb-dump: Lost connection while dumping ss_audit_log",
                )
            )
        source.seek(0)

        class FakeStdin(io.BytesIO):
            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = FakeStdin()
                self.returncode = 0

            def communicate(self):
                return b"", b""

            def kill(self):
                self.returncode = -9

        proc = FakeProc()
        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc),
            patch.object(instance_migrate, "_mysql_exec") as mysql_exec,
        ):
            with self.assertRaisesRegex(RuntimeError, r"source database stream failed rc=3.*ss_audit_log"):
                instance_migrate.import_target_db_stream(
                    target_db_name="baza_target",
                    target_db_user="korisnik_target",
                    target_db_password="target_password",
                    input_stream=source,
                )

        mysql_exec.assert_any_call("DROP DATABASE IF EXISTS `baza_target`", timeout_sec=20)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'localhost'", timeout_sec=3)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'127.0.0.1'", timeout_sec=3)

    def test_target_db_cleanup_retries_after_scoped_blockers(self) -> None:
        calls: list[tuple[str, int]] = []

        def fake_mysql_exec(sql: str, *, timeout_sec: int = 120) -> str:
            calls.append((sql, timeout_sec))
            if sql == "DROP DATABASE IF EXISTS `baza_target`" and sum(
                1 for item, _timeout in calls if item == sql
            ) == 1:
                raise RuntimeError("drop timed out")
            if sql.startswith("SELECT ID FROM INFORMATION_SCHEMA.PROCESSLIST"):
                return "101\n102\n"
            return ""

        with patch.object(instance_migrate, "_mysql_exec", side_effect=fake_mysql_exec):
            instance_migrate._cleanup_target_database("baza_target")

        self.assertEqual(calls[0], ("DROP DATABASE IF EXISTS `baza_target`", 20))
        self.assertIn(("KILL 101", 3), calls)
        self.assertIn(("KILL 102", 3), calls)
        self.assertEqual(calls[-1], ("DROP DATABASE IF EXISTS `baza_target`", 20))

    def test_target_db_cleanup_reports_retry_failure_without_masking_details(self) -> None:
        calls: list[str] = []

        def fake_mysql_exec(sql: str, *, timeout_sec: int = 120) -> str:
            del timeout_sec
            calls.append(sql)
            if sql.startswith("DROP DATABASE"):
                if calls.count(sql) == 1:
                    raise RuntimeError("initial drop timed out")
                raise RuntimeError("retry drop failed")
            if sql.startswith("SELECT ID FROM INFORMATION_SCHEMA.PROCESSLIST"):
                return "201\n"
            return ""

        with patch.object(instance_migrate, "_mysql_exec", side_effect=fake_mysql_exec):
            with self.assertRaisesRegex(
                RuntimeError,
                r"target database cleanup failed.*initial=.*initial drop timed out.*retry=.*retry drop failed.*blockers=201",
            ):
                instance_migrate._cleanup_target_database("baza_target")

    def test_source_db_stream_relays_before_dump_process_exits(self) -> None:
        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [
                    MauticInstall(
                        instance_uid="uid-relay",
                        name="relay",
                        root="/var/www/relay",
                        console_path="/var/www/relay/bin/console",
                    )
                ]

        output = io.BytesIO()

        class FakeProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(b"CREATE TABLE `ss_contacts` (`id` int);\n")
                self.wait_saw_relay = False

            def wait(self, *_args, **_kwargs):
                self.wait_saw_relay = bool(output.getvalue())
                return 0

        proc = FakeProc()
        cfg = type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})()
        db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_relay",
            user="source_user",
            password="source_password",
            table_prefix="ss_",
        )

        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_db_from_local_php", return_value=db),
            patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/mariadb-dump"),
            patch.object(instance_migrate, "_dump_supports_network_timeout", return_value=False),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc),
        ):
            result = instance_migrate.stream_source_db(cfg, selector="/var/www/relay", output=output)

        self.assertEqual(result, 0)
        self.assertTrue(proc.wait_saw_relay)

    def test_target_db_starts_mysql_before_large_relay_is_consumed(self) -> None:
        sql = b"INSERT INTO `ss_contacts` VALUES (1);\n" * 40000
        compressed = _complete_db_stream(sql).getvalue()

        class ChunkedInput(io.BytesIO):
            def __init__(self, value: bytes) -> None:
                super().__init__(value)
                self.popen_started = False
                self.read_after_popen = False

            def read(self, size: int = -1):
                if self.popen_started:
                    self.read_after_popen = True
                if size < 0:
                    size = 64
                return super().read(min(size, 64))

        class FakeStdin(io.BytesIO):
            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = FakeStdin()
                self.returncode = 0

            def communicate(self):
                return b"", b""

            def kill(self):
                self.returncode = -9

        source = ChunkedInput(compressed)
        proc = FakeProc()

        def fake_popen(*_args, **_kwargs):
            source.popen_started = True
            return proc

        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", side_effect=fake_popen),
        ):
            result = instance_migrate.import_target_db_stream(
                target_db_name="baza_target",
                target_db_user="korisnik_target",
                target_db_password="target_password",
                input_stream=source,
            )

        self.assertTrue(result["ok"])
        self.assertTrue(source.read_after_popen)

    def test_target_db_surfaces_mysql_consumer_error_and_cleans_partial_db(self) -> None:
        source = _complete_db_stream(b"CREATE TABLE `ss_contacts` (`id` int);\n")

        class FailingStdin(io.BytesIO):
            def write(self, _value):
                raise BrokenPipeError("mysql stdin closed")

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = FailingStdin()
                self.returncode = 1

            def communicate(self):
                return b"", b"ERROR 1146 (42S02): target consumer failed\n"

            def kill(self):
                self.returncode = -9

        proc = FakeProc()
        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc),
            patch.object(instance_migrate, "_mysql_exec") as mysql_exec,
        ):
            with self.assertRaisesRegex(RuntimeError, r"target mysql consumer failed.*ERROR 1146"):
                instance_migrate.import_target_db_stream(
                    target_db_name="baza_target",
                    target_db_user="korisnik_target",
                    target_db_password="target_password",
                    input_stream=source,
                )

        mysql_exec.assert_any_call("DROP DATABASE IF EXISTS `baza_target`", timeout_sec=20)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'localhost'", timeout_sec=3)
        mysql_exec.assert_any_call("DROP USER IF EXISTS 'korisnik_target'@'127.0.0.1'", timeout_sec=3)

    def test_target_db_drains_relay_after_consumer_failure(self) -> None:
        source = _complete_db_stream(b"INSERT INTO `ss_contacts` VALUES (1);\n" * 50000)

        class FailingStdin(io.BytesIO):
            def write(self, _value):
                raise BrokenPipeError("mysql stdin closed")

            def close(self) -> None:
                pass

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = FailingStdin()
                self.returncode = None

            def communicate(self):
                self.returncode = 7
                return b"", b"ERROR 1064 (42000): target SQL rejected\n"

            def kill(self):
                self.returncode = -9

            def poll(self):
                return self.returncode

        proc = FakeProc()
        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=proc),
            patch.object(instance_migrate, "_mysql_exec"),
            patch.object(instance_migrate, "_drain_gzip_stream", wraps=instance_migrate._drain_gzip_stream) as drain,
        ):
            with self.assertRaisesRegex(RuntimeError, r"target mysql consumer failed rc=7.*ERROR 1064"):
                instance_migrate.import_target_db_stream(
                    target_db_name="baza_target",
                    target_db_user="korisnik_target",
                    target_db_password="target_password",
                    input_stream=source,
                )

        drain.assert_called_once()

    def test_source_to_target_stream_completes_with_mysql_shape(self) -> None:
        source_sql = b"CREATE TABLE `ss_contacts` (`id` int);\nINSERT INTO `ss_contacts` VALUES (1);\n"
        source_output = io.BytesIO()

        class FakeInventory:
            def __init__(self, _path: str) -> None:
                pass

            def list_instances(self):
                return [
                    MauticInstall(
                        instance_uid="uid-e2e",
                        name="e2e",
                        root="/var/www/e2e",
                        console_path="/var/www/e2e/bin/console",
                    )
                ]

        class SourceProc:
            def __init__(self) -> None:
                self.stdout = io.BytesIO(source_sql)

            def wait(self):
                return 0

        source_db = DBConfig(
            host="localhost",
            port=3306,
            name="baza_source",
            user="source_user",
            password="source_password",
            table_prefix="ss_",
        )
        cfg = type("Cfg", (), {"state_db_path": "/tmp/mcd-state.sqlite"})()
        with (
            patch.object(instance_migrate, "InstanceInventory", FakeInventory),
            patch.object(instance_migrate, "ensure_seeded", return_value=None),
            patch.object(instance_migrate, "_db_from_local_php", return_value=source_db),
            patch.object(instance_migrate.shutil, "which", return_value="/usr/bin/mariadb-dump"),
            patch.object(instance_migrate, "_dump_supports_network_timeout", return_value=False),
            patch.object(instance_migrate.subprocess, "Popen", return_value=SourceProc()),
        ):
            self.assertEqual(instance_migrate.stream_source_db(cfg, selector="/var/www/e2e", output=source_output), 0)

        class CapturingStdin(io.BytesIO):
            def close(self) -> None:
                pass

        captured = CapturingStdin()

        class TargetProc:
            def __init__(self) -> None:
                self.stdin = captured
                self.returncode = 0

            def communicate(self):
                return b"", b""

            def kill(self):
                self.returncode = -9

        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=TargetProc()),
        ):
            result = instance_migrate.import_target_db_stream(
                target_db_name="baza_target",
                target_db_user="korisnik_target",
                target_db_password="target_password",
                input_stream=io.BytesIO(source_output.getvalue()),
            )

        self.assertTrue(result["ok"])
        self.assertIn(source_sql.decode("utf-8"), captured.getvalue().decode("utf-8"))

    def test_target_db_stream_completes_with_slow_consumer_backpressure(self) -> None:
        source = _complete_db_stream(b"INSERT INTO `ss_contacts` VALUES (1);\n" * 50000)

        class SlowStdin(io.BytesIO):
            def close(self) -> None:
                pass

            def write(self, value):
                time.sleep(0.00005)
                return super().write(value)

        captured = SlowStdin()

        class FakeProc:
            def __init__(self) -> None:
                self.stdin = captured
                self.returncode = 0

            def communicate(self):
                return b"", b""

            def kill(self):
                self.returncode = -9

        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=FakeProc()),
        ):
            result = instance_migrate.import_target_db_stream(
                target_db_name="baza_target",
                target_db_user="korisnik_target",
                target_db_password="target_password",
                input_stream=source,
            )

        self.assertTrue(result["ok"])
        self.assertGreater(len(captured.getvalue()), 1_000_000)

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
        gzipped = _complete_db_stream(sql.encode("utf-8"))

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

    def test_target_db_stream_omits_any_generated_column_from_import_rows(self) -> None:
        sql = (
            "CREATE TABLE `ss_email_stats` (\n"
            "  `id` int NOT NULL,\n"
            "  `date_sent` datetime NOT NULL,\n"
            "  `generated_sent_date` date GENERATED ALWAYS AS (date(`date_sent`)) VIRTUAL,\n"
            "  PRIMARY KEY (`id`)\n"
            ") ENGINE=InnoDB;\n"
            "CREATE TABLE `custom_derived_rows` (\n"
            "  `id` int NOT NULL,\n"
            "  `base_value` int NOT NULL,\n"
            "  `derived_value` int GENERATED ALWAYS AS (`base_value` * 2) STORED,\n"
            "  PRIMARY KEY (`id`)\n"
            ") ENGINE=InnoDB;\n"
            "INSERT INTO `ss_email_stats` VALUES\n"
            "(1,'2026-05-27 10:00:00','2026-05-27');\n"
            "INSERT INTO `custom_derived_rows` VALUES\n"
            "(1,21,42);\n"
        )
        gzipped = _complete_db_stream(sql.encode("utf-8"))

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

        with (
            patch.object(instance_migrate, "_prepare_target_db", return_value=None),
            patch.object(instance_migrate, "_mysql_admin_base", return_value=["mysql"]),
            patch.object(instance_migrate.subprocess, "Popen", return_value=FakeProc()),
        ):
            result = instance_migrate.import_target_db_stream(
                target_db_name="baza_target",
                target_db_user="korisnik_target",
                target_db_password="target_password",
                input_stream=gzipped,
            )

        imported_sql = fake_stdin.getvalue().decode("utf-8")
        self.assertTrue(result["ok"])
        self.assertIn(
            "INSERT INTO `ss_email_stats` (`id`,`date_sent`) VALUES\n"
            "(1,'2026-05-27 10:00:00');",
            imported_sql,
        )
        self.assertIn(
            "INSERT INTO `custom_derived_rows` (`id`,`base_value`) VALUES\n"
            "(1,21);",
            imported_sql,
        )
        self.assertNotIn("'2026-05-27');", imported_sql)
        self.assertNotIn("(1,21,42);", imported_sql)


    def _legacy_source_snapshot(self, uid, code, domain, root, original, active, available):
        return {
            "schema": instance_migrate.MIGRATION_SOURCE_STATE_SCHEMA, "state": "quiescent",
            "instance_uid": uid, "instance_code": code, "source_root": str(root), "domains": [domain],
            "active_link": str(active), "original_symlink_target": str(original),
            "original_config": str(original), "original_config_sha256": instance_migrate._sha256_file(original),
            "maintenance_config": str(available / "old-maintenance.conf"),
            "task_drain": {"ok": True, "stale_assertion": True},
        }

    def test_legacy_quiescent_ledger_requires_fresh_scope_and_preserves_exact_history(self):
        with tempfile.TemporaryDirectory() as td:
            uid, code, domain, root, original, text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
            # File names are not domain authority; content and selected root are.
            renamed = original.with_name("unrelated-label.conf")
            original.rename(renamed)
            active.unlink()
            active = enabled / renamed.name
            active.symlink_to(renamed)
            original = renamed
            neighbor = available / "neighbor.conf"
            neighbor.write_text("server { server_name neighbor.example.com; }", encoding="utf-8")
            neighbor_before = neighbor.read_bytes()
            state_root = Path(td) / "source-state"
            state_root.mkdir()
            state_path = state_root / f"{uid}.json"
            old = self._legacy_source_snapshot(uid, code, domain, root, original, active, available)
            raw = json.dumps(old, indent=3).encode() + b"\n"
            state_path.write_bytes(raw)
            inventory = type("Inventory", (), {"__init__": lambda self, path: None, "list_instances": lambda self: [install]})
            fresh_drain = {"ok": True, "running_observation_complete": True, "drained": True,
                           "running_tasks": {"tracked": 0, "external": 0, "sql": 0}}
            with (
                patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", Path(td) / "maintenance"),
                patch.object(instance_migrate, "InstanceInventory", inventory),
                patch.object(instance_migrate, "ensure_seeded"),
                patch.object(instance_migrate, "_run", return_value=(0, f"# configuration file {original}:\n{text}")),
                patch.object(instance_migrate, "_run_checked", return_value=""),
                patch.object(instance_migrate, "_focused_source_drain", return_value=fresh_drain) as drain,
                patch.object(instance_migrate, "_drain_reloaded_nginx_workers", return_value={"ok": True}),
            ):
                quiesced = instance_migrate.quiesce_migration_source(
                    cfg, selector=str(root), domains_json=json.dumps([domain]), instance_uid=uid, instance_code=code,
                )
                self.assertTrue(quiesced["ok"], quiesced)
                state = json.loads(state_path.read_bytes())
                self.assertEqual(state["maintenance_scope"], "instance")
                self.assertEqual(state["task_drain"], fresh_drain)
                self.assertEqual(drain.call_count, 2)
                history = state["prior_ledger"]
                self.assertEqual(Path(history["archive_path"]).read_bytes(), raw)
                self.assertEqual(history["sha256"], instance_migrate.hashlib.sha256(raw).hexdigest())
                self.assertTrue(history["restored_baseline"]["nginx_config_included"])
                restored = instance_migrate.restore_migration_source(
                    cfg, selector=str(root), domains_json=json.dumps([domain]), instance_uid=uid, instance_code=code,
                )
                self.assertTrue(restored["ok"], restored)
            self.assertEqual(active.readlink(), original)
            self.assertEqual(original.read_text(), text)
            self.assertEqual(neighbor.read_bytes(), neighbor_before)
            self.assertEqual(Path(history["archive_path"]).read_bytes(), raw)

    def test_unproven_legacy_ledger_never_mutates_or_lends_receipt_authority(self):
        cases = ("root", "domain", "uid", "hash", "active_maintenance", "not_included", "not_drained", "host_scope", "symlink_state")
        for case in cases:
            with self.subTest(case=case), tempfile.TemporaryDirectory() as td:
                uid, code, domain, root, original, text, active, available, enabled, install, cfg = self._source_migration_fixture(td)
                state_root = Path(td) / "source-state"
                state_root.mkdir()
                state_path = state_root / f"{uid}.json"
                old = self._legacy_source_snapshot(uid, code, domain, root, original, active, available)
                if case == "root": old["source_root"] = str(root.parent / "foreign")
                elif case == "domain": old["domains"] = ["foreign.example.com"]
                elif case == "uid": old["instance_uid"] = "caef92b5-337a-45b5-b410-865031547d6a"
                elif case == "hash": old["original_config_sha256"] = "0" * 64
                elif case == "host_scope": old["maintenance_scope"] = "host"
                elif case == "active_maintenance":
                    maintenance = Path(old["maintenance_config"])
                    maintenance.write_text("server { return 503; }", encoding="utf-8")
                    active.unlink()
                    active.symlink_to(maintenance)
                raw = json.dumps(old).encode()
                state_path.write_bytes(raw)
                if case == "symlink_state":
                    backing = state_root / "preserved.json"
                    state_path.rename(backing)
                    state_path.symlink_to(backing)
                link_before = active.readlink()
                files_before = {str(f): f.read_bytes() for f in available.iterdir() if f.is_file()}
                inventory = type("Inventory", (), {"__init__": lambda self, path: None, "list_instances": lambda self: [install]})
                included = "" if case == "not_included" else f"# configuration file {original}:\n{text}"
                with (
                    patch.object(instance_migrate, "NGINX_SITES_AVAILABLE", available),
                    patch.object(instance_migrate, "NGINX_SITES_ENABLED", enabled),
                    patch.object(instance_migrate, "MIGRATION_SOURCE_STATE_ROOT", state_root),
                    patch.object(instance_migrate, "MIGRATION_SOURCE_MAINTENANCE_ROOT", Path(td) / "maintenance"),
                    patch.object(instance_migrate, "InstanceInventory", inventory),
                    patch.object(instance_migrate, "ensure_seeded"),
                    patch.object(instance_migrate, "_run", return_value=(0, included)),
                    patch.object(instance_migrate, "_run_checked") as mutate,
                    patch.object(instance_migrate, "_focused_source_drain", return_value={"ok": case != "not_drained"}),
                ):
                    result = instance_migrate.quiesce_migration_source(
                        cfg, selector=str(root), domains_json=json.dumps([domain]), instance_uid=uid, instance_code=code,
                    )
                self.assertFalse(result["ok"], result)
                self.assertEqual(result["source_root"], str(root))
                self.assertEqual(result["preservation"], {})
                self.assertFalse(result["source_authoritative"])
                self.assertFalse(result["ledger_evidence_valid"])
                mutate.assert_not_called()
                self.assertEqual(state_path.read_bytes(), raw)
                self.assertEqual(active.readlink(), link_before)
                self.assertEqual({str(f): f.read_bytes() for f in available.iterdir() if f.is_file()}, files_before)
                self.assertFalse(list(state_root.glob("*.legacy-*.json")))


    def test_legacy_history_never_overwrites_changed_state_or_existing_archive(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            raw = b'{"old": true}\n'
            path.write_bytes(b'{"changed": true}\n')
            with self.assertRaisesRegex(RuntimeError, "source_legacy_state_changed"):
                instance_migrate._archive_legacy_source_state(path, raw)
            self.assertEqual(len(list(Path(td).iterdir())), 1)
            path.write_bytes(raw)
            evidence = instance_migrate._archive_legacy_source_state(path, raw)
            archive = Path(evidence["archive_path"])
            self.assertEqual(archive.read_bytes(), raw)
            self.assertEqual(instance_migrate._archive_legacy_source_state(path, raw), evidence)
            archive.write_bytes(b"corrupt history")
            with self.assertRaisesRegex(RuntimeError, "source_legacy_state_archive_conflict"):
                instance_migrate._archive_legacy_source_state(path, raw)
            self.assertEqual(archive.read_bytes(), b"corrupt history")
            self.assertEqual(path.read_bytes(), raw)


if __name__ == "__main__":
    unittest.main()
