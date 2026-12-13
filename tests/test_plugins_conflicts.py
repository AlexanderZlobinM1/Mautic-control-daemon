from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import mcd_agent.state_backend as state_backend
from mcd_agent.plugins import (
    _auto_remove_conflicting_installed_bundles,
    _apply_plugin_file_changes,
    _cleanup_conflicting_plugin_rows,
    _confirm_plugin_apply_inventory,
    _cluster_plugin_cache_clear_all,
    _cluster_pre_sql_is_dangerous,
    _cluster_plugin_note_node,
    _cluster_plugin_local_is_reference,
    _cluster_plugin_reference_host,
    _cluster_plugin_row_signature,
    _cluster_plugin_wait_file_sync,
    _canonical_plugin_uid,
    _canonical_package_uid,
    _assert_plugin_bundles_registered,
    _ensure_plugin_reload_runtime_packages,
    _registration_aware_status,
    _reset_plugin_prod_cache,
    _run_plugin_cache_clear,
    _run_plugin_cache_warmup,
    _run_cluster_plugin_operation,
    _run_plugin_install_reload,
    _run_post_steps,
    _run_plugin_template,
    _plugin_selection_digest,
    _protected_plugin_path_names,
    _apply_plugin_config_metadata_patch,
    _prealign_metadataless_plugin_versions,
    _run_manifest_sql_fixes,
    _exclusive_counterparts,
    _plugin_status,
)


class PluginConflictPathTests(unittest.TestCase):
    def setUp(self) -> None:
        def external(_config, *, operation, runtime):
            if operation == "plugin_filesystem_status":
                bundle = str(runtime.get("bundle") or "")
                if bundle in {"OtherBundle", "MigratingBundle"}:
                    return {"schema": "mcd-plugin-filesystem-status-v1", "status": "ok", "plugin_status": "ok", "installed_version": "1.2.3", "digest": "0" * 64, "state": None, "has_doctrine_entity_metadata": False, "has_native_migrations": bundle == "MigratingBundle", "bundles": []}
                return {"schema": "mcd-plugin-filesystem-status-v1", "status": "ok", "plugin_status": "missing", "installed_version": "-", "digest": "0" * 64, "state": None, "has_doctrine_entity_metadata": False, "has_native_migrations": False, "bundles": []}
            if operation == "plugin_filesystem_apply":
                return {"status": "applied", "changed_paths": ["plugins"]}
            if operation in {"plugin_filesystem_cleanup", "plugin_alias_cleanup", "plugin_cache_reset"}:
                return {"status": "noop", "changed_paths": []}
            return {"status": "error", "reason": "unsupported_test_operation"}
        self._external_patch = patch("mcd_agent.plugins._configured_plugin_filesystem_operation", side_effect=external)
        self._external_patch.start()
        # These fixtures isolate plugin reload behavior. The catalog integration
        # tests below override this with their explicit success/error outcomes;
        # the real cached catalog executor is tested in test_unified_patch_catalog.
        self._catalog_patch = patch("mcd_agent.mautic_patch_runtime.run", return_value={"status": "success", "selected": []})
        self._catalog_patch.start()

    def tearDown(self) -> None:
        self._catalog_patch.stop()
        self._external_patch.stop()

    def test_plugin_reload_passes_discovered_table_prefix_to_mautic(self) -> None:
        cfg = SimpleNamespace(php_bin="/usr/bin/php", mautic_run_as_user="www-data", command_timeout_sec=60)
        install = SimpleNamespace(
            root="/var/www/ss/public_html",
            db=SimpleNamespace(table_prefix="ss_"),
        )

        with patch("mcd_agent.plugins.execute_mautic_command_template", return_value=(0, "ok")) as execute:
            result = _run_plugin_template(cfg, install, "mautic:plugin:install")

        self.assertEqual(result, (0, "ok"))
        self.assertEqual(execute.call_args.kwargs["command_env"], {"MAUTIC_TABLE_PREFIX": "ss_"})

    def test_non_reload_plugin_command_does_not_inject_table_prefix(self) -> None:
        cfg = SimpleNamespace(php_bin="/usr/bin/php", mautic_run_as_user="www-data", command_timeout_sec=60)
        install = SimpleNamespace(
            root="/var/www/ss/public_html",
            db=SimpleNamespace(table_prefix="ss_"),
        )

        with patch("mcd_agent.plugins.execute_mautic_command_template", return_value=(0, "ok")) as execute:
            _run_plugin_template(cfg, install, "cache:clear")

        self.assertIsNone(execute.call_args.kwargs["command_env"])

    def test_unregistered_plugin_files_are_reported_broken(self) -> None:
        status, reason = _registration_aware_status(
            "OK",
            "version+sha match",
            "OracleHospitalityBundle",
            {"AdvancedReportsBundle"},
        )

        self.assertEqual(status, "BROKEN")
        self.assertIn("registration is missing", reason)

    def test_registered_plugin_keeps_package_status(self) -> None:
        status, reason = _registration_aware_status(
            "OK",
            "version+sha match",
            "OracleHospitalityBundle",
            {"OracleHospitalityBundle"},
        )

        self.assertEqual((status, reason), ("OK", "version+sha match"))

    def test_registration_assertion_rejects_missing_bundle(self) -> None:
        install = SimpleNamespace(root="/var/www/mautic", db={"driver": "pdo_mysql"})
        db = SimpleNamespace(fetch_rows=Mock(return_value=[{"bundle": "OtherBundle"}]))

        with patch("mcd_agent.plugins.MauticDB", return_value=db):
            with self.assertRaisesRegex(RuntimeError, "OracleHospitalityBundle"):
                _assert_plugin_bundles_registered(install, {"OracleHospitalityBundle"})

    def test_m7_plugin_preflight_installs_php_parser_without_scripts(self) -> None:
        cfg = SimpleNamespace()
        install = SimpleNamespace(
            root="/var/www/mautic",
            console_path="/var/www/mautic/bin/console",
            mautic_major=7,
        )

        with patch("mcd_agent.plugins.ensure_composer_runtime_packages", return_value=True) as ensure:
            changed = _ensure_plugin_reload_runtime_packages(cfg, install)

        self.assertTrue(changed)
        ensure.assert_called_once_with(
            config=cfg,
            root=install.root,
            console_path=install.console_path,
            packages={"nikic/php-parser:^5.0"},
            reason="mautic7-plugin-registration",
            no_scripts=True,
        )

    def test_m6_plugin_preflight_does_not_change_composer(self) -> None:
        install = SimpleNamespace(root="/var/www/mautic", console_path="bin/console", mautic_major=6)

        with patch("mcd_agent.plugins.ensure_composer_runtime_packages") as ensure:
            changed = _ensure_plugin_reload_runtime_packages(SimpleNamespace(), install)

        self.assertFalse(changed)
        ensure.assert_not_called()

    def test_plugin_status_treats_custom_patch_version_as_current(self) -> None:
        with TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp)
            external = {"schema":"mcd-plugin-filesystem-status-v1","status":"ok","plugin_status":"ok","installed_version":"1.0.36.1","digest":"a"*64,"state":None,"has_doctrine_entity_metadata":False,"has_native_migrations":False}
            with patch("mcd_agent.plugins._plugin_filesystem_status_external", return_value=external):
                status, reason, installed = _plugin_status(
                    plugins_dir,
                    {"bundle": "AmazonSesUpstreamBundle", "version": "1.0.36", "install_bundle": "AmazonSesBundle"},
                    ".mcd-plugin-state.json",
                    install_bundle="AmazonSesBundle",
                    config=SimpleNamespace(plugins_state_filename=".mcd-plugin-state.json"),
                )

            self.assertEqual(status, "OK")
            self.assertEqual(installed, "1.0.36.1")
            self.assertIn("installed newer", reason)

    def test_shared_install_bundle_reports_only_recorded_runtime_variant_installed(self) -> None:
        with TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp)
            observed = {
                "schema": "mcd-plugin-filesystem-status-v1",
                "status": "ok",
                "plugin_status": "ok",
                "installed_version": "6.1.1.1",
                "digest": "a" * 64,
                "state": {
                    "bundle": "HostnetAuthManagedBundle",
                    "version": "6.1.1.1",
                    "sha256": "b" * 64,
                },
                "has_doctrine_entity_metadata": False,
                "has_native_migrations": False,
            }
            cfg = SimpleNamespace(plugins_state_filename=".mcd-plugin.json")
            unmanaged = {
                "bundle": "HostnetAuthBundle",
                "version": "6.1.1",
                "sha256": "c" * 64,
                "replaces": ["HostnetAuthManagedBundle"],
            }
            managed = {
                "bundle": "HostnetAuthManagedBundle",
                "install_bundle": "HostnetAuthBundle",
                "version": "6.1.1.1",
                "sha256": "b" * 64,
                "replaces": ["HostnetAuthBundle"],
            }

            with patch("mcd_agent.plugins._plugin_filesystem_status_external", return_value=observed):
                unmanaged_status = _plugin_status(
                    plugins_dir,
                    unmanaged,
                    cfg.plugins_state_filename,
                    install_bundle="HostnetAuthBundle",
                    config=cfg,
                )
                managed_status = _plugin_status(
                    plugins_dir,
                    managed,
                    cfg.plugins_state_filename,
                    install_bundle="HostnetAuthBundle",
                    config=cfg,
                )

            self.assertEqual(
                unmanaged_status,
                ("MISSING", "counterpart installed=HostnetAuthManagedBundle", "-"),
            )
            self.assertEqual(managed_status, ("OK", "version match", "6.1.1.1"))

    def test_selected_install_bundle_is_protected_from_conflict_aliases(self) -> None:
        selected = [
            {
                "bundle": "AmazonSesBundle",
                "install_bundle": "AmazonSesBundle",
                "item": {
                    "replaces": ["AmazonSesBundleDev", "AmazonSesOriginalBundle"],
                },
            }
        ]

        self.assertEqual(
            _auto_remove_conflicting_installed_bundles(
                selected,
                Path("/tmp/plugins"),
                context={
                    "installed_plugins": {
                        "AmazonSesBundleDev": "1.0.0",
                        "AmazonSesOriginalBundle": "1.0.0",
                    },
                },
            ),
            ["AmazonSesBundleDev", "AmazonSesOriginalBundle"],
        )
        self.assertEqual(_protected_plugin_path_names(selected), {"AmazonSesBundle"})

    def test_replaces_uses_factual_inventory_for_orphaned_competitor(self) -> None:
        selected = [{
            "bundle": "AuthGuardBundle",
            "install_bundle": "AuthGuardBundle",
            "item": {
                "replaces": ["HostnetAuthBundle", "HostnetAuthManagedBundle"],
            },
        }]

        with TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp)
            for inventory in (
                {"HostnetAuthBundle": "6.1.1.1"},
                {"HostnetAuthManagedBundle": "5.4.0"},
                {
                    "HostnetAuthBundle": "6.0.0",
                    "HostnetAuthManagedBundle": "6.1.1.1",
                },
            ):
                replaced = _auto_remove_conflicting_installed_bundles(
                    selected,
                    plugins_dir,
                    context={"installed_plugins": inventory},
                )
                assert replaced == sorted(inventory)

            db_only = _auto_remove_conflicting_installed_bundles(
                selected,
                plugins_dir,
                context={
                    "installed_plugins": {},
                    "registered_plugins": {"HostnetAuthManagedBundle"},
                },
            )

            absent = _auto_remove_conflicting_installed_bundles(
                selected,
                plugins_dir,
                context={"installed_plugins": {}},
            )

        assert db_only == ["HostnetAuthManagedBundle"]
        assert absent == []

    def test_replaces_rejects_invalid_successor_contract(self) -> None:
        selected = [{
            "bundle": "AuthGuardBundle",
            "install_bundle": "AuthGuardBundle",
            "item": {"replaces": "HostnetAuthBundle"},
        }]

        with self.assertRaisesRegex(RuntimeError, "plugin_replaces_contract_invalid"):
            _auto_remove_conflicting_installed_bundles(
                selected,
                Path("/tmp/plugins"),
                context={"installed_plugins": {"HostnetAuthBundle": "6.1.1.1"}},
            )

    def test_failed_predecessor_removal_stops_successor_install_with_terminal_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "plugins").mkdir()
            cfg = SimpleNamespace(
                plugins_state_filename=".mcd-plugin.json",
                plugins_cache_relative_paths=["var/cache/prod"],
                mcc_token="",
                cluster_id="",
            )
            install = SimpleNamespace(
                root=str(root),
                db=None,
                mautic_major=7,
                console_path=str(root / "bin" / "console"),
            )
            selected = [{
                "bundle": "AuthGuardBundle",
                "install_bundle": "AuthGuardBundle",
                "item": {
                    "bundle": "AuthGuardBundle",
                    "version": "7.2.1",
                    "url": "https://mcc.example/authguardbundle-m7.tar.gz",
                    "replaces": ["HostnetAuthBundle"],
                },
                "package": "authguardbundle-m7.tar.gz",
                "status": "MISSING",
            }]
            output = io.StringIO()

            with redirect_stdout(output), patch(
                "mcd_agent.plugins._plugin_interaction_context",
                return_value={"installed_plugins": {"HostnetAuthBundle": "6.1.1.1"}},
            ), patch(
                "mcd_agent.plugins._configured_plugin_filesystem_operation",
                return_value={"status": "error", "reason": "competitor_remove_denied"},
            ), patch("mcd_agent.plugins._install_or_replace_plugin") as install_plugin, patch(
                "mcd_agent.plugins._plugin_files_applied_observed", return_value=False
            ):
                with self.assertRaisesRegex(RuntimeError, "competitor_remove_denied"):
                    _apply_plugin_file_changes(
                        config=cfg,
                        install=install,
                        install_root=str(root),
                        manifest_dir="https://mcc.example/",
                        fallback_ip=None,
                        action="install",
                        selected=selected,
                        auto_remove_bundles=["HostnetAuthBundle"],
                        rows_by_bundle={},
                        run_post_steps=True,
                        operation_id="authguard-replacement-failed-1",
                    )

            install_plugin.assert_not_called()
            results = [
                json.loads(line.split("=", 1)[1])
                for line in output.getvalue().splitlines()
                if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
            ]
            self.assertEqual(len(results), 1)
            self.assertTrue(results[0]["terminal"])
            self.assertEqual(results[0]["overall_status"], "failed")
            self.assertEqual(results[0]["rc"], 1)

    def test_missing_cache_paths_fails_before_any_plugin_mutation(self) -> None:
        root = "/tmp/mcd-plugin-cache-preflight"
        cfg = SimpleNamespace(
            plugins_post_cache_clear=True,
            plugins_post_install=True,
            plugins_state_filename=".mcd-plugin.json",
            mcc_token="",
            cluster_id="",
        )
        install = SimpleNamespace(
            root=root,
            db=None,
            mautic_major=7,
            console_path=f"{root}/bin/console",
        )
        selected = [{
            "bundle": "DemoBundle",
            "install_bundle": "DemoBundle",
            "item": {
                "bundle": "DemoBundle",
                "version": "1.0.0",
                "url": "https://mcc.example/DemoBundle.tar.gz",
            },
            "package": "DemoBundle.tar.gz",
            "status": "UPDATE",
        }]
        output = io.StringIO()

        with redirect_stdout(output), patch(
            "mcd_agent.plugins._cleanup_conflicting_plugin_rows"
        ) as cleanup_rows, patch(
            "mcd_agent.plugins._ensure_plugin_reload_runtime_packages"
        ) as prepare_runtime, patch(
            "mcd_agent.plugins._install_or_replace_plugin"
        ) as install_plugin, patch(
            "mcd_agent.plugins._run_post_steps"
        ) as post_steps, patch(
            "mcd_agent.plugins._plugin_files_applied_observed"
        ) as observe_files:
            with self.assertRaisesRegex(RuntimeError, "plugin_cache_paths_not_configured"):
                _apply_plugin_file_changes(
                    config=cfg,
                    install=install,
                    install_root=root,
                    manifest_dir="https://mcc.example/",
                    fallback_ip=None,
                    action="update",
                    selected=selected,
                    auto_remove_bundles=[],
                    rows_by_bundle={},
                    run_post_steps=True,
                    operation_id="cache-path-preflight-1",
                )

        cleanup_rows.assert_not_called()
        prepare_runtime.assert_not_called()
        install_plugin.assert_not_called()
        post_steps.assert_not_called()
        observe_files.assert_not_called()
        results = [
            json.loads(line.split("=", 1)[1])
            for line in output.getvalue().splitlines()
            if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
        ]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["files_applied"])
        self.assertEqual(results[0]["post_step_status"], "failed")
        self.assertEqual(results[0]["overall_status"], "failed")
        self.assertEqual(results[0]["error"], "plugin_cache_paths_not_configured")

    def test_conflict_cleanup_does_not_delete_selected_runtime_path(self) -> None:
        selected = [
            {
                "bundle": "AmazonSesBundle",
                "install_bundle": "AmazonSesBundle",
                "item": {
                    "replaces": ["AmazonSesBundleDev"],
                },
            }
        ]
        protected = _protected_plugin_path_names(selected)

        with TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp)
            selected_path = plugins_dir / "AmazonSesBundle"
            selected_path.mkdir()

            # AmazonSesBundleDev is a manifest variant that installs into the same
            # runtime directory. Auto-clean must not remove the selected path.
            self.assertIn("AmazonSesBundle", protected)
            self.assertTrue(selected_path.is_dir())

    def test_dependency_matrix_can_make_enhanced_variant_displace_callback_plugins(self) -> None:
        self.assertEqual(
            _exclusive_counterparts(
                "AmazonSesManagedBundle",
                {
                    "dependency_matrix": [
                        {
                            "phase": ["selection"],
                            "selection_conflicts": ["AmazonSnsCallbackBundle", "MauticAmazonSesBundle"],
                        }
                    ],
                },
            ),
            {"AmazonSnsCallbackBundle", "MauticAmazonSesBundle"},
        )
        self.assertEqual(_exclusive_counterparts("AmazonSesBundle"), {"AmazonSesBundleDev"})
        self.assertEqual(
            _exclusive_counterparts("AmazonSnsCallbackBundle"),
            {"MauticAmazonSesBundle"},
        )
        self.assertEqual(
            _exclusive_counterparts("MauticAmazonSesBundle"),
            {"AmazonSnsCallbackBundle"},
        )

    def test_dependency_matrix_can_remove_enhanced_runtime_when_callback_is_selected(self) -> None:
        selected = [
            {
                "bundle": "AmazonSnsCallbackBundle",
                "install_bundle": "AmazonSnsCallbackBundle",
                "item": {
                    "bundle": "AmazonSnsCallbackBundle",
                    "dependency_matrix": [
                        {
                            "phase": ["selection"],
                            "when": {
                                "version_rules": [
                                    {"bundle": "AmazonSesBundle", "equals": "1.0.36.1"},
                                ]
                            },
                            "selection_conflicts": ["AmazonSesBundle"],
                        }
                    ],
                },
            }
        ]

        with TemporaryDirectory() as tmp:
            removed = _auto_remove_conflicting_installed_bundles(
                selected,
                Path(tmp),
                context={
                    "sender_type": "mautic+ses+api",
                    "installed_plugins": {
                        "AmazonSesBundle": "1.0.36.1",
                    },
                },
            )

        self.assertEqual(removed, ["AmazonSesBundle"])

    def test_dependency_matrix_can_allow_mainstream_runtime_to_coexist(self) -> None:
        selected = [
            {
                "bundle": "AmazonSnsCallbackBundle",
                "install_bundle": "AmazonSnsCallbackBundle",
                "item": {
                    "bundle": "AmazonSnsCallbackBundle",
                    "dependency_matrix": [
                        {
                            "phase": ["selection"],
                            "when": {
                                "version_rules": [
                                    {"bundle": "AmazonSesBundle", "equals": "1.0.36.1"},
                                ]
                            },
                            "selection_conflicts": ["AmazonSesBundle"],
                        }
                    ],
                },
            }
        ]

        with TemporaryDirectory() as tmp:
            plugins_dir = Path(tmp)
            upstream = plugins_dir / "AmazonSesBundle"
            (upstream / "Config").mkdir(parents=True)
            (upstream / "Config" / "config.php").write_text(
                "<?php\nreturn ['version' => '1.0.36'];\n",
                encoding="utf-8",
            )

            removed = _auto_remove_conflicting_installed_bundles(
                selected,
                plugins_dir,
                context={
                    "sender_type": "mautic+ses+api",
                    "installed_plugins": {
                        "AmazonSesBundle": "1.0.36",
                    },
                },
            )

        self.assertEqual(removed, [])

    def test_cluster_plugin_reference_is_first_cache_host(self) -> None:
        cfg = SimpleNamespace(
            cluster_id="cluster-a",
            cluster_routing_enabled=True,
            cluster_route_cache_hosts=["host-a", "host-b"],
            cluster_node_index=1,
            mcc_host_name="host-a",
        )

        self.assertEqual(_cluster_plugin_reference_host(cfg), "host-a")
        self.assertTrue(_cluster_plugin_local_is_reference(cfg))

    def test_plugin_selection_digest_tracks_bundle_content(self) -> None:
        with patch("mcd_agent.plugins._plugin_filesystem_status_external", side_effect=[
            {"digest": "a" * 64, "plugin_status": "ok", "details": {}},
            {"digest": "b" * 64, "plugin_status": "ok", "details": {}},
        ]):
            first = _plugin_selection_digest("/srv/app", ["DemoBundle"], config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))
            second = _plugin_selection_digest("/srv/app", ["DemoBundle"], config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertEqual(first["status"], "ok")
            self.assertEqual(second["status"], "ok")
            self.assertNotEqual(first["digest"], second["digest"])

    def test_remove_action_deletes_manifest_bundle_and_install_alias(self) -> None:
        cfg = SimpleNamespace(plugins_post_cache_clear=False, plugins_post_install=False, plugins_managed_root="/srv/app")
        install = SimpleNamespace(root="", db=None, mautic_major=6)
        selected = [
            {
                "bundle": "DemoBundleDev",
                "install_bundle": "DemoBundle",
                "item": {"bundle": "DemoBundleDev"},
                "status": "OK",
            }
        ]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugins = root / "plugins"
            calls = []
            def external(_config, *, operation, runtime):
                calls.append((operation, runtime))
                if operation == "plugin_filesystem_status":
                    return {"schema":"mcd-plugin-filesystem-status-v1","status":"ok","plugin_status":"missing","installed_version":"-","digest":"a"*64,"state":None,"bundles":[],"has_doctrine_entity_metadata":False,"has_native_migrations":False}
                return {"status": "cleaned", "changed_paths": runtime.get("paths", [runtime.get("bundle")])}
            with patch("mcd_agent.plugins._configured_plugin_filesystem_operation", side_effect=external):
              changed = _apply_plugin_file_changes(
                config=cfg,
                install=install,
                install_root=str(root),
                manifest_dir="https://mcc.example/plugins/",
                fallback_ip=None,
                action="remove",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
                run_post_steps=False,
            )

            self.assertTrue(changed)
            self.assertEqual(
                [runtime for operation, runtime in calls if operation == "plugin_filesystem_cleanup"],
                [
                    {"plugins_root": str(plugins), "bundle": "DemoBundle"},
                    {"plugins_root": str(plugins), "bundle": "DemoBundleDev"},
                ],
            )
            self.assertNotIn("plugin_alias_cleanup", [operation for operation, _runtime in calls])

    def test_cluster_plugin_signature_changes_with_package_version(self) -> None:
        base = [
            {
                "bundle": "DemoBundle",
                "install_bundle": "DemoBundle",
                "plugin_uid": "demo:6",
                "server_version": "1.0.0",
                "item": {"version": "1.0.0", "sha256": "a"},
            }
        ]
        changed = [
            {
                "bundle": "DemoBundle",
                "install_bundle": "DemoBundle",
                "plugin_uid": "demo:6",
                "server_version": "1.0.1",
                "item": {"version": "1.0.1", "sha256": "b"},
            }
        ]

        self.assertNotEqual(
            _cluster_plugin_row_signature("update", base, []),
            _cluster_plugin_row_signature("update", changed, []),
        )

    def test_cluster_pre_sql_blocks_dangerous_ddl_before_db_call(self) -> None:
        cfg = SimpleNamespace(cluster_id="cluster-a")
        install = SimpleNamespace(root="/var/www/ss/public_html", db={"driver": "pdo_mysql"})
        rows = [{"bundle": "DemoBundle", "item": {"pre_sql": ["ALTER TABLE ss_leads ADD demo INT"]}}]

        with patch("mcd_agent.plugins.MauticDB") as db_cls:
            with self.assertRaisesRegex(RuntimeError, "blocked in cluster mode"):
                _run_manifest_sql_fixes(cfg, install, rows)
            db_cls.assert_not_called()

    def test_cluster_pre_sql_blocks_ddl_after_comments_and_multi_statement(self) -> None:
        self.assertTrue(
            _cluster_pre_sql_is_dangerous(
                "/* plugin migration */\nALTER TABLE ss_leads ADD demo INT"
            )
        )
        self.assertTrue(
            _cluster_pre_sql_is_dangerous(
                "UPDATE ss_plugins SET is_published = 1; ALTER TABLE ss_leads ADD demo INT"
            )
        )
        self.assertTrue(
            _cluster_pre_sql_is_dangerous(
                "/*!50000 ALTER TABLE ss_leads ADD demo INT */"
            )
        )
        self.assertFalse(
            _cluster_pre_sql_is_dangerous(
                "-- normal DML\nUPDATE ss_plugins SET is_published = 1 WHERE bundle = 'DemoBundle'"
            )
        )

    def test_cluster_pre_sql_allows_safe_dml(self) -> None:
        cfg = SimpleNamespace(cluster_id="cluster-a")
        install = SimpleNamespace(root="/var/www/ss/public_html", db={"driver": "pdo_mysql"})
        rows = [{"bundle": "DemoBundle", "item": {"pre_sql": ["UPDATE ss_plugins SET is_published = 1"]}}]

        db = SimpleNamespace(execute_sql_template=Mock(return_value=1))
        with patch("mcd_agent.plugins.MauticDB", return_value=db):
            _run_manifest_sql_fixes(cfg, install, rows)

        db.execute_sql_template.assert_called_once_with("UPDATE ss_plugins SET is_published = 1")

    def test_conflict_db_cleanup_protects_selected_install_bundle_alias(self) -> None:
        install = SimpleNamespace(root="/var/www/ss/public_html", db={"driver": "pdo_mysql"})
        rows = [
            {
                "bundle": "AmazonSesManagedBundle",
                "install_bundle": "AmazonSesBundle",
                "item": {
                    "bundle": "AmazonSesManagedBundle",
                    "install_bundle": "AmazonSesBundle",
                    "replaces": [
                        "AmazonSesBundle",
                        "AmazonSesBundleDev",
                        "AmazonSesUpstreamBundle",
                        "AmazonSnsCallbackBundle",
                        "MauticAmazonSesBundle",
                    ],
                },
            }
        ]
        with patch("mcd_agent.plugins.MauticDB") as db_cls, \
             patch("mcd_agent.plugins.plugin_registration.unregister", return_value=1) as unregister:
            _cleanup_conflicting_plugin_rows(install, rows, extra_conflicts=["AmazonSnsCallbackBundle", "MauticAmazonSesBundle"])

        names = unregister.call_args.args[1]
        self.assertNotIn("AmazonSesBundle", names)
        self.assertIn("AmazonSnsCallbackBundle", names)
        self.assertIn("MauticAmazonSesBundle", names)
        self.assertNotIn("purge", unregister.call_args.kwargs)

    def test_plugin_metadata_repair_skips_when_column_is_absent(self) -> None:
        cfg = SimpleNamespace()
        install = SimpleNamespace(root="/var/www/ss/public_html", db={"driver": "pdo_mysql"})
        db = SimpleNamespace(
            table_has_column=Mock(return_value=False),
            execute_sql_template=Mock(return_value=1),
        )

        with patch("mcd_agent.plugins.MauticDB", return_value=db), \
             patch("mcd_agent.plugins._run_plugin_template", return_value=(0, "ok")) as run_template:
            _run_plugin_install_reload(cfg, install)

        db.table_has_column.assert_not_called()
        db.execute_sql_template.assert_not_called()
        run_template.assert_called_once()

    def test_plugin_reload_catalog_contract_block_stops_before_native_mutation(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example")
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None, mautic_major=7)

        with patch(
            "mcd_agent.mautic_patch_runtime.run",
            return_value={"status": "error", "reason": "agent_patch_contract_mismatch"},
        ) as run_catalog, patch(
            "mcd_agent.plugins._run_plugin_template", return_value=(0, "plugins reloaded")
        ) as run_template:
            with self.assertRaisesRegex(
                RuntimeError,
                "Catalog plugin reload preflight failed: agent_patch_contract_mismatch",
            ):
                _run_plugin_install_reload(cfg, install, expected_bundles={"SalesSnapEcommerceBundle"})

        run_catalog.assert_called_once_with(
            cfg,
            install,
            phase="before_plugin_reload",
            trigger="daemon_reconcile",
        )
        run_template.assert_not_called()

    def test_plugin_reload_applies_catalog_preflight_before_native_mutation(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example")
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None, mautic_major=4)
        events: list[str] = []

        def catalog_preflight(*_args, **_kwargs):
            events.append("catalog-preflight")
            return {
                "status": "success",
                "selected": ["FIXTURE-PRE-RELOAD-GUARD"],
            }

        def native_reload(*_args, **_kwargs):
            events.append("native-reload")
            return 0, "plugins reloaded"

        with patch(
            "mcd_agent.mautic_patch_runtime.run",
            side_effect=catalog_preflight,
        ) as run_catalog, patch(
            "mcd_agent.plugins._run_plugin_template",
            side_effect=native_reload,
        ) as run_template:
            _run_plugin_install_reload(cfg, install, expected_bundles={"ExampleBundle"})

        self.assertEqual(events, ["catalog-preflight", "native-reload"])
        run_catalog.assert_called_once_with(
            cfg,
            install,
            phase="before_plugin_reload",
            trigger="daemon_reconcile",
        )
        run_template.assert_called_once_with(cfg, install, "mautic:plugin:install")

    def test_plugin_reload_unknown_catalog_precondition_fails_before_native_mutation(self) -> None:
        cfg = SimpleNamespace(mcc_url="https://mcc.example")
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None, mautic_major=4)

        with patch(
            "mcd_agent.mautic_patch_runtime.run",
            return_value={"status": "error", "reason": "required_predicate_missing"},
        ) as run_catalog, patch(
            "mcd_agent.plugins._run_plugin_template",
        ) as run_template:
            with self.assertRaisesRegex(
                RuntimeError,
                "Catalog plugin reload preflight failed: required_predicate_missing",
            ):
                _run_plugin_install_reload(cfg, install, expected_bundles={"ExampleBundle"})

        run_catalog.assert_called_once_with(
            cfg,
            install,
            phase="before_plugin_reload",
            trigger="daemon_reconcile",
        )
        run_template.assert_not_called()

    def test_plugin_reload_keeps_exact_failure_repair_on_failure_trigger(self) -> None:
        cfg = SimpleNamespace(
            mcc_url="https://mcc.example",
            mautic6_core_patch_policy="required",
        )
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None, mautic_major=6)

        with patch(
            "mcd_agent.mautic_patch_runtime.run",
            side_effect=[
                {"status": "success", "selected": []},
                {"status": "success", "selected": ["M6-PLUGIN-METADATA-REPAIR"]},
            ],
        ) as run_catalog, patch(
            "mcd_agent.plugins._run_plugin_template",
            side_effect=[
                (1, "PluginUpdateEvent metadata must be of type array, null given"),
                (0, "plugins reloaded"),
            ],
        ) as run_template:
            _run_plugin_install_reload(cfg, install, expected_bundles={"ExampleBundle"})

        self.assertEqual(
            [call.kwargs["trigger"] for call in run_catalog.call_args_list],
            ["daemon_reconcile", "plugin_reload_failure"],
        )
        self.assertEqual(
            [call.kwargs["phase"] for call in run_catalog.call_args_list],
            ["before_plugin_reload", "legacy_runtime_plugin_repair"],
        )
        self.assertEqual(run_template.call_count, 2)

    def test_mautic6_plugin_reload_retries_inactive_transaction_once(self) -> None:
        cfg = SimpleNamespace()
        install = SimpleNamespace(
            root="/var/www/ss/public_html",
            db={"driver": "pdo_mysql"},
            mautic_major=6,
        )
        db = SimpleNamespace(table_has_column=Mock(return_value=False))

        with patch("mcd_agent.plugins.MauticDB", return_value=db), patch(
            "mcd_agent.plugins._run_plugin_template",
            side_effect=[(1, "There is no active transaction"), (0, "ok")],
        ) as run_template:
            _run_plugin_install_reload(cfg, install)

        self.assertEqual(run_template.call_count, 2)

    def test_non_mautic6_plugin_reload_does_not_retry_transaction_error(self) -> None:
        cfg = SimpleNamespace()
        install = SimpleNamespace(
            root="/var/www/ss/public_html",
            db={"driver": "pdo_mysql"},
            mautic_major=7,
        )
        db = SimpleNamespace(table_has_column=Mock(return_value=False))

        with patch("mcd_agent.plugins.MauticDB", return_value=db), patch(
            "mcd_agent.plugins._run_plugin_template",
            return_value=(1, "There is no active transaction"),
        ) as run_template:
            with self.assertRaisesRegex(RuntimeError, "mautic:plugin:install failed"):
                _run_plugin_install_reload(cfg, install)

        run_template.assert_called_once()

    def test_plugin_config_metadata_patch_adds_metadata_without_core_patch(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "plugins" / "DemoBundle" / "Config" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text(
                "<?php\nreturn [\n"
                "    \"name\"        => \"Demo\",\n"
                "    \"version\"     => \"1.0.0\",\n"
                "    \"author\"      => \"Test\",\n"
                "];\n",
                encoding="utf-8",
            )
            install = SimpleNamespace(root=str(root))
            selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {}}]

            changed = _apply_plugin_config_metadata_patch(install, selected)

            self.assertFalse(changed)
            text = config.read_text(encoding="utf-8")
            self.assertNotIn('"metadata"    => []', text)
            self.assertFalse((root / "app" / "bundles" / "PluginBundle" / "Helper" / "ReloadHelper.php").exists())


    def test_plugin_config_metadata_patch_covers_all_installed_plugins(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for bundle in ("DemoBundle", "OtherBundle"):
                config = root / "plugins" / bundle / "Config" / "config.php"
                config.parent.mkdir(parents=True)
                config.write_text(
                    "<?php\nreturn [\n"
                    f"    \"name\"        => \"{bundle}\",\n"
                    "    \"version\"     => \"1.0.0\",\n"
                    "    \"author\"      => \"Test\",\n"
                    "];\n",
                    encoding="utf-8",
                )
            install = SimpleNamespace(root=str(root))
            selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {}}]

            changed = _apply_plugin_config_metadata_patch(install, selected)

            self.assertFalse(changed)
            for bundle in ("DemoBundle", "OtherBundle"):
                text = (root / "plugins" / bundle / "Config" / "config.php").read_text(encoding="utf-8")
                self.assertNotIn('"metadata"    => []', text)


    def test_m6_metadataless_plugin_version_prealign_updates_db_row(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = SimpleNamespace(root=str(root), mautic_major=6, db={"driver": "pdo_mysql"})
            selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {}}]
            db = SimpleNamespace(align_plugin_version=Mock(return_value=1))

            with patch("mcd_agent.plugins.MauticDB", return_value=db), patch("mcd_agent.plugins._plugin_filesystem_status_external", return_value={"plugin_status":"ok","installed_version":"1.2.3","has_doctrine_entity_metadata":False,"has_native_migrations":False,"digest":"a"*64}):
                changed = _prealign_metadataless_plugin_versions(install, selected, config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertTrue(changed)
            db.align_plugin_version.assert_called_once_with("DemoBundle", "1.2.3")

    def test_m6_plugin_version_prealign_covers_installed_metadataless_plugins(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = SimpleNamespace(root=str(root), mautic_major=6, db={"driver": "pdo_mysql"})
            selected = [{"bundle": b, "install_bundle": b, "item": {}} for b in ("DemoBundle", "OtherBundle")]
            db = SimpleNamespace(align_plugin_version=Mock(side_effect=[1, 1]))

            def status(_config, *, bundle, **_kwargs):
                return {"plugin_status":"ok","installed_version":{"DemoBundle":"1.2.3","OtherBundle":"2.0.1"}[bundle],"has_doctrine_entity_metadata":False,"has_native_migrations":False,"digest":"a"*64}
            with patch("mcd_agent.plugins.MauticDB", return_value=db), patch("mcd_agent.plugins._plugin_filesystem_status_external", side_effect=status):
                changed = _prealign_metadataless_plugin_versions(install, selected, config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertTrue(changed)
            db.align_plugin_version.assert_any_call("DemoBundle", "1.2.3")
            db.align_plugin_version.assert_any_call("OtherBundle", "2.0.1")
            self.assertEqual(db.align_plugin_version.call_count, 2)

    def test_m6_plugin_version_prealign_preserves_selected_native_migration_bundle(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            install = SimpleNamespace(root=str(root), mautic_major=6, db={"driver": "pdo_mysql"})
            selected = [{"bundle": b, "install_bundle": b, "item": {}} for b in ("MigratingBundle", "OtherBundle")]
            db = SimpleNamespace(align_plugin_version=Mock(return_value=1))

            def status(_config, *, bundle, **_kwargs):
                return {"plugin_status":"ok","installed_version":{"MigratingBundle":"1.2.3","OtherBundle":"2.0.1"}[bundle],"has_doctrine_entity_metadata":False,"has_native_migrations":bundle == "MigratingBundle","digest":"a"*64}
            with patch("mcd_agent.plugins.MauticDB", return_value=db), patch("mcd_agent.plugins._plugin_filesystem_status_external", side_effect=status):
                changed = _prealign_metadataless_plugin_versions(install, selected, config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertTrue(changed)
            db.align_plugin_version.assert_called_once_with("OtherBundle", "2.0.1")

    def test_m6_native_migration_reload_uses_stock_core_when_it_succeeds(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            migration = root / "plugins" / "MigratingBundle" / "Migrations" / "Version_1_2_3.php"
            migration.parent.mkdir(parents=True)
            migration.write_text("<?php\n", encoding="utf-8")
            helper = root / "app" / "bundles" / "PluginBundle" / "Helper" / "ReloadHelper.php"
            helper.parent.mkdir(parents=True)
            original = "$metadata        = $pluginMetadata[$pluginConfig['namespace']] ?? null;\n"
            helper.write_text(original, encoding="utf-8")
            install = SimpleNamespace(root=str(root), mautic_major=6, db=None)
            cfg = SimpleNamespace()

            def assert_unmodified(*_args, **_kwargs):
                self.assertEqual(helper.read_text(encoding="utf-8"), original)
                return 0, "ok"

            with patch("mcd_agent.plugins._run_plugin_template", side_effect=assert_unmodified) as run_template:
                _run_plugin_install_reload(cfg, install, expected_bundles={"MigratingBundle"})

            run_template.assert_called_once()
            self.assertEqual(helper.read_text(encoding="utf-8"), original)

    def test_m6_native_migration_reload_temporarily_patches_only_after_native_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            migration = root / "plugins" / "MigratingBundle" / "Migrations" / "Version_1_2_3.php"
            migration.parent.mkdir(parents=True)
            migration.write_text("<?php\n", encoding="utf-8")
            helper = root / "app" / "bundles" / "PluginBundle" / "Helper" / "ReloadHelper.php"
            helper.parent.mkdir(parents=True)
            original = "$metadata        = $pluginMetadata[$pluginConfig['namespace']] ?? null;\n"
            helper.write_text(original, encoding="utf-8")
            install = SimpleNamespace(root=str(root), mautic_major=6, db=None)
            cfg = SimpleNamespace()
            calls = 0

            def native_then_compatibility(*_args, **_kwargs):
                nonlocal calls
                calls += 1
                if calls == 1:
                    self.assertEqual(helper.read_text(encoding="utf-8"), original)
                    return 1, "PluginUpdateEvent metadata must be of type array, null given"
                self.assertIn("?? [];", helper.read_text(encoding="utf-8"))
                return 0, "ok"

            with patch("mcd_agent.plugins._run_plugin_template", side_effect=native_then_compatibility):
                with self.assertRaisesRegex(RuntimeError, "mautic:plugin:install failed"):
                    _run_plugin_install_reload(cfg, install, expected_bundles={"MigratingBundle"})

            self.assertEqual(calls, 1)
            self.assertEqual(helper.read_text(encoding="utf-8"), original)


    def test_m6_metadata_failure_without_native_migration_keeps_existing_behavior(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "plugins" / "PlainBundle" / "Config" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text("<?php\nreturn ['version' => '1.0.0'];\n", encoding="utf-8")
            install = SimpleNamespace(root=str(root), mautic_major=6, db=None)
            cfg = SimpleNamespace()

            with patch(
                "mcd_agent.plugins._run_plugin_template",
                return_value=(1, "PluginUpdateEvent metadata must be of type array, null given"),
            ) as run_template:
                with self.assertRaisesRegex(RuntimeError, "mautic:plugin:install failed"):
                    _run_plugin_install_reload(cfg, install, expected_bundles={"PlainBundle"})

            run_template.assert_called_once()

    def test_m6_plugin_version_prealign_skips_entity_plugins(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle_dir = root / "plugins" / "DemoBundle"
            config = bundle_dir / "Config" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text("<?php\nreturn ['version' => '1.2.3'];\n", encoding="utf-8")
            entity = bundle_dir / "Entity" / "Demo.php"
            entity.parent.mkdir(parents=True)
            entity.write_text("<?php\nclass Demo {}\n", encoding="utf-8")
            install = SimpleNamespace(root=str(root), mautic_major=6, db={"driver": "pdo_mysql"})
            selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {}}]

            with patch("mcd_agent.plugins.MauticDB") as db_cls:
                changed = _prealign_metadataless_plugin_versions(install, selected, config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertFalse(changed)
            db_cls.assert_not_called()

    def test_m6_plugin_version_prealign_skips_other_mautic_majors(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "plugins" / "DemoBundle" / "Config" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text("<?php\nreturn ['version' => '1.2.3'];\n", encoding="utf-8")
            install = SimpleNamespace(root=str(root), mautic_major=7, db={"driver": "pdo_mysql"})
            selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {}}]

            with patch("mcd_agent.plugins.MauticDB") as db_cls:
                changed = _prealign_metadataless_plugin_versions(install, selected, config=SimpleNamespace(plugins_state_filename=".mcd-plugin.json"))

            self.assertFalse(changed)
            db_cls.assert_not_called()

    def test_previous_failed_plugin_update_runs_reload_after_version_prealign(self) -> None:
        cfg = SimpleNamespace(
            plugins_post_cache_clear=True,
            plugins_post_install=True,
            plugins_cache_relative_paths=["var/cache/prod"],
        )
        install = SimpleNamespace(root="/tmp/missing-root", db=None, mautic_major=6)
        selected = [
            {
                "bundle": "DemoBundle",
                "install_bundle": "DemoBundle",
                "item": {"bundle": "DemoBundle", "version": "1.2.3"},
                "package": "DemoBundle.zip",
                "status": "OK",
            }
        ]

        with patch("mcd_agent.plugins._prealign_metadataless_plugin_versions", return_value=True) as prealign, \
             patch("mcd_agent.plugins._run_post_steps") as post_steps, \
             patch("mcd_agent.plugins._confirm_plugin_apply_inventory", return_value=[]):
            changed = _apply_plugin_file_changes(
                config=cfg,
                install=install,
                install_root=install.root,
                manifest_dir="https://mcc.example/plugins/",
                fallback_ip=None,
                action="update",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
                run_post_steps=True,
            )

        self.assertTrue(changed)
        prealign.assert_called_once_with(install, selected)
        post_steps.assert_called_once_with(cfg, install, expected_bundles={"DemoBundle"})

    def test_post_install_rebuilds_container_after_native_reload(self) -> None:
        cfg = SimpleNamespace(plugins_post_cache_clear=True, plugins_post_install=True)
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None)
        events: list[str] = []

        with patch(
            "mcd_agent.plugins._run_plugin_cache_clear",
            side_effect=lambda *_args, **_kwargs: events.append("cache-clear"),
        ), patch(
            "mcd_agent.plugins._run_plugin_install_reload",
            side_effect=lambda *_args, **_kwargs: events.append("plugin-install"),
        ), patch(
            "mcd_agent.plugins._run_plugin_cache_warmup",
            return_value={"schema": "mcd-plugin-container-bootstrap-v1", "status": "verified"},
        ) as warmup, patch("mcd_agent.plugins._assert_plugin_bundles_registered"):
            evidence = _run_post_steps(cfg, install, expected_bundles={"AuthGuardBundle"})

        self.assertEqual(events, ["cache-clear", "plugin-install", "cache-clear"])
        warmup.assert_called_once_with(cfg, install)
        self.assertTrue(evidence["container_bootstrap_verified"])

    def test_update_action_repairs_broken_plugin_registration(self) -> None:
        cfg = SimpleNamespace(
            plugins_post_cache_clear=True,
            plugins_post_install=True,
            mcc_token="",
            plugins_state_filename=".mcd-plugin.json",
            plugins_cache_relative_paths=["var/cache/prod"],
        )
        install = SimpleNamespace(
            root="/tmp/missing-root",
            console_path="/tmp/missing-root/bin/console",
            db=None,
            mautic_major=7,
        )
        selected = [
            {
                "bundle": "OracleHospitalityBundle",
                "install_bundle": "OracleHospitalityBundle",
                "item": {"bundle": "OracleHospitalityBundle", "version": "1.0.0"},
                "package": "OracleHospitalityBundle.tar.gz",
                "status": "BROKEN",
            }
        ]

        with (
            patch("mcd_agent.plugins._ensure_plugin_reload_runtime_packages"),
            patch("mcd_agent.plugins.ensure_mailer_packages_for_bundles"),
            patch("mcd_agent.plugins._install_or_replace_plugin") as install_plugin,
            patch("mcd_agent.plugins._apply_plugin_config_metadata_patch", return_value=False),
            patch("mcd_agent.plugins._prealign_metadataless_plugin_versions", return_value=False),
            patch("mcd_agent.plugins._run_manifest_sql_fixes"),
            patch("mcd_agent.plugins._cleanup_conflicting_plugin_rows"),
            patch("mcd_agent.plugins._run_post_steps") as post_steps,
            patch("mcd_agent.plugins._confirm_plugin_apply_inventory", return_value=[]) as confirm_inventory,
        ):
            changed = _apply_plugin_file_changes(
                config=cfg,
                install=install,
                install_root=install.root,
                manifest_dir="https://mcc.example/plugins/",
                fallback_ip=None,
                action="update",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
                run_post_steps=True,
            )

        self.assertTrue(changed)
        install_plugin.assert_called_once()
        post_steps.assert_called_once_with(
            cfg,
            install,
            expected_bundles={"OracleHospitalityBundle"},
        )
        confirm_inventory.assert_called_once()

    def test_files_applied_then_cache_warmup_fatal_remains_terminal_failure(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "var" / "cache").mkdir(parents=True)
            install = SimpleNamespace(root=str(root), db=None, mautic_major=6, console_path=str(root / "bin/console"))
            cfg = SimpleNamespace(
                plugins_post_cache_clear=True,
                plugins_post_install=True,
                plugins_state_filename=".mcd-plugin.json",
                plugins_cache_relative_paths=["var/cache/prod"],
                mcc_token="",
                cluster_id="",
            )
            selected = [{
                "bundle": "SalesSnapBundle",
                "install_bundle": "SalesSnapBundle",
                "item": {"bundle": "SalesSnapBundle", "version": "2.8.3", "url": "https://mcc.example/SalesSnapBundle.zip"},
                "package": "SalesSnapBundle.zip",
                "status": "UPDATE",
            }]
            output = io.StringIO()

            def install_files(**_kwargs):
                bundle = root / "plugins" / "SalesSnapBundle"
                config_file = bundle / "Config" / "config.php"
                config_file.parent.mkdir(parents=True)
                config_file.write_text("<?php return ['version' => '2.8.3'];\n", encoding="utf-8")
                (bundle / "SalesSnapBundle.php").write_text("<?php class SalesSnapBundle {}\n", encoding="utf-8")

            def post_step(_config, _install, template):
                if template == "cache:clear":
                    return 0, "cleared"
                if template == "mautic:plugin:install":
                    return 0, "reloaded"
                if template == "cache:warmup":
                    self.assertIn('"event":"files_applied"', output.getvalue())
                    return 1, "PHP Fatal error during warmup"
                self.fail(f"unexpected post-step {template}")

            with redirect_stdout(output), patch("mcd_agent.plugins._ensure_plugin_reload_runtime_packages"), patch(
                "mcd_agent.plugins.ensure_mailer_packages_for_bundles"
            ), patch("mcd_agent.plugins._install_or_replace_plugin", side_effect=install_files), patch(
                "mcd_agent.plugins._apply_plugin_config_metadata_patch", return_value=False
            ), patch("mcd_agent.plugins._prealign_metadataless_plugin_versions", return_value=False), patch(
                "mcd_agent.plugins._run_manifest_sql_fixes"
            ), patch("mcd_agent.plugins._cleanup_conflicting_plugin_rows"), patch("mcd_agent.plugins._plugin_interaction_context", return_value={"installed_plugins": {}}), patch("mcd_agent.plugins._run_plugin_template", side_effect=post_step):
                with self.assertRaisesRegex(RuntimeError, "plugin container bootstrap verification failed"):
                    _apply_plugin_file_changes(
                        config=cfg,
                        install=install,
                        install_root=str(root),
                        manifest_dir="https://mcc.example/",
                        fallback_ip=None,
                        action="update",
                        selected=selected,
                        auto_remove_bundles=[],
                        rows_by_bundle={},
                        run_post_steps=True,
                    )

            results = [
                json.loads(line.split("=", 1)[1])
                for line in output.getvalue().splitlines()
                if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
            ]
            self.assertEqual(len(results), 2)
            self.assertTrue(results[0]["files_applied"])
            self.assertEqual(results[0]["post_step_status"], "pending")
            self.assertEqual(results[0]["overall_status"], "pending")
            self.assertIsNone(results[0]["rc"])
            self.assertEqual(results[1]["post_step_status"], "failed")
            self.assertFalse(results[1]["cache_inventory_confirmed"])
            self.assertEqual(results[1]["overall_status"], "failed")
            self.assertEqual(results[1]["rc"], 1)
            self.assertIn("PHP Fatal error during warmup", results[1]["error"])

    def test_inventory_confirmation_requires_exact_selected_target_version(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = SimpleNamespace(plugins_state_filename=".mcd-plugin.json")
            selected = [{
                "bundle": "DemoBundle",
                "install_bundle": "DemoBundle",
                "item": {"bundle": "DemoBundle", "version": "2.0.4"},
            }]

            with patch("mcd_agent.plugins._plugin_filesystem_status_external", return_value={"schema":"mcd-plugin-filesystem-status-v1","status":"ok","plugin_status":"ok","installed_version":"2.0.3","digest":"a"*64,"state":None,"has_doctrine_entity_metadata":False,"has_native_migrations":False}):
              with self.assertRaisesRegex(
                RuntimeError,
                "target version mismatch expected=2.0.4 installed=2.0.3",
              ):
                _confirm_plugin_apply_inventory(
                    config=cfg,
                    install_root=str(root),
                    action="update",
                    selected=selected,
                )

    def test_no_file_change_runs_post_steps_and_rejects_stale_target(self) -> None:
        root = "/tmp/mcd-plugin-target-version-noop"
        cfg = SimpleNamespace(
            plugins_state_filename=".mcd-plugin.json",
            plugins_cache_relative_paths=["var/cache/prod"],
            mcc_token="",
        )
        install = SimpleNamespace(root=root, db=None, mautic_major=6)
        selected = [{
            "bundle": "DemoBundle",
            "install_bundle": "DemoBundle",
            "item": {"bundle": "DemoBundle", "version": "2.0.4"},
            "package": "DemoBundle.zip",
            "status": "OK",
        }]
        output = io.StringIO()

        with redirect_stdout(output), patch(
            "mcd_agent.plugins._apply_hostnet_mautic4_tx_patch", return_value=False
        ), patch(
            "mcd_agent.plugins._apply_plugin_config_metadata_patch", return_value=False
        ), patch(
            "mcd_agent.plugins._prealign_metadataless_plugin_versions", return_value=False
        ), patch("mcd_agent.plugins._run_post_steps") as post_steps, patch(
            "mcd_agent.plugins._confirm_plugin_apply_inventory",
            side_effect=RuntimeError("target version mismatch expected=2.0.4 installed=2.0.3"),
        ) as confirm_inventory:
            with self.assertRaisesRegex(RuntimeError, "target version mismatch"):
                _apply_plugin_file_changes(
                    config=cfg,
                    install=install,
                    install_root=root,
                    manifest_dir="https://mcc.example/",
                    fallback_ip=None,
                    action="update",
                    selected=selected,
                    auto_remove_bundles=[],
                    rows_by_bundle={},
                    run_post_steps=True,
                )

        post_steps.assert_called_once_with(cfg, install, expected_bundles={"DemoBundle"})
        confirm_inventory.assert_called_once()
        result = [
            json.loads(line.split("=", 1)[1])
            for line in output.getvalue().splitlines()
            if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
        ][-1]
        self.assertEqual(result["overall_status"], "failed")
        self.assertFalse(result["cache_inventory_confirmed"])
        self.assertEqual(result["rc"], 1)

    def test_file_phase_exception_still_emits_terminal_failed_result(self) -> None:
        root = "/tmp/mcd-plugin-apply-result-missing"
        cfg = SimpleNamespace(
            plugins_post_cache_clear=True,
            plugins_post_install=True,
            plugins_state_filename=".mcd-plugin.json",
            plugins_cache_relative_paths=["var/cache/prod"],
            mcc_token="",
            cluster_id="",
        )
        install = SimpleNamespace(root=root, db=None, mautic_major=6, console_path=f"{root}/bin/console")
        selected = [{
            "bundle": "DemoBundle",
            "install_bundle": "DemoBundle",
            "item": {"bundle": "DemoBundle", "version": "2.0.0", "url": "https://mcc.example/DemoBundle.zip"},
            "package": "DemoBundle.zip",
            "status": "UPDATE",
        }]
        output = io.StringIO()

        with redirect_stdout(output), patch("mcd_agent.plugins._ensure_plugin_reload_runtime_packages"), patch(
            "mcd_agent.plugins.ensure_mailer_packages_for_bundles"
        ), patch("mcd_agent.plugins._install_or_replace_plugin", side_effect=RuntimeError("download failed")), patch(
            "mcd_agent.plugins._plugin_files_applied_observed", return_value=False
        ):
            with self.assertRaisesRegex(RuntimeError, "download failed"):
                _apply_plugin_file_changes(
                    config=cfg,
                    install=install,
                    install_root=root,
                    manifest_dir="https://mcc.example/",
                    fallback_ip=None,
                    action="update",
                    selected=selected,
                    auto_remove_bundles=[],
                    rows_by_bundle={},
                    run_post_steps=True,
                )

        results = [
            json.loads(line.split("=", 1)[1])
            for line in output.getvalue().splitlines()
            if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
        ]
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["terminal"])
        self.assertFalse(results[0]["files_applied"])
        self.assertEqual(results[0]["post_step_status"], "failed")
        self.assertFalse(results[0]["cache_inventory_confirmed"])
        self.assertEqual(results[0]["overall_status"], "failed")
        self.assertEqual(results[0]["rc"], 1)

    def test_cluster_node_status_is_written_to_node_scoped_runtime_row(self) -> None:
        calls = []

        def fake_mutate(config, key, mutator, *, host_name=None):
            payload = {"nodes": {"old": {"status": "stale"}}}
            mutator(payload)
            calls.append((host_name, payload))

        with patch("mcd_agent.plugins._cluster_plugin_mutate", side_effect=fake_mutate):
            _cluster_plugin_note_node(
                SimpleNamespace(cluster_id="cluster-a"),
                key="op-key",
                host="host-b",
                status="files_synced",
                message="ok",
                digest="abc",
            )

        self.assertEqual(calls[0][0], "host-b")
        self.assertEqual(calls[0][1]["kind"], "plugin_node_status")
        self.assertEqual(calls[0][1]["status"], "files_synced")
        self.assertEqual(calls[0][1]["digest"], "abc")
        self.assertNotIn("nodes", calls[0][1])

    def test_cluster_file_sync_checks_reference_locally_without_manual_request(self) -> None:
        cfg = SimpleNamespace(
            cluster_id="cluster-a",
            plugins_cluster_file_sync_wait_sec=30,
            cluster_routing_enabled=True,
            cluster_route_cache_hosts=["host-a", "host-b"],
            cluster_node_index=1,
            mcc_host_name="host-a",
        )
        install = SimpleNamespace(root="/var/www/ss/public_html")

        with patch("mcd_agent.plugins._plugin_selection_digest", return_value={"digest": "abc", "status": "ok"}), \
             patch("mcd_agent.plugins._cluster_plugin_set_phase"), \
             patch("mcd_agent.plugins._cluster_plugin_enqueue_manual_request", return_value=42) as enqueue, \
             patch("mcd_agent.plugins._wait_manual_requests", return_value=(True, {("host-b", 42): "done"})) as wait, \
             patch("mcd_agent.plugins._cluster_plugin_read_payload", return_value={"status": "files_synced", "digest": "abc"}), \
             patch("mcd_agent.plugins._cluster_plugin_note_node") as note:
            _cluster_plugin_wait_file_sync(
                config=cfg,
                install=install,
                key="op-key",
                request_hash="req",
                expected_hosts=["host-a", "host-b"],
                reference_host="host-a",
                sync_bundles=["DemoBundle"],
                expected_digest="abc",
            )

        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["target_host_name"], "host-b")
        wait.assert_called_once()
        note.assert_called_once()
        self.assertEqual(note.call_args.kwargs["host"], "host-a")

    def test_cluster_cache_clear_runs_reference_locally_without_manual_request(self) -> None:
        cfg = SimpleNamespace(
            cluster_id="cluster-a",
            plugins_cluster_cache_clear_wait_sec=60,
            php_bin="/usr/bin/php",
            mautic_run_as_user="www-data",
            cluster_routing_enabled=True,
            cluster_route_cache_hosts=["host-a", "host-b"],
            cluster_node_index=1,
            mcc_host_name="host-a",
        )
        install = SimpleNamespace(root="/var/www/ss/public_html")

        with patch("mcd_agent.plugins._run_plugin_cache_clear") as local_clear, \
             patch("mcd_agent.plugins.build_mautic_exec_args", return_value=["sudo", "-u", "www-data", "php", "bin/console", "cache:clear"]), \
             patch("mcd_agent.plugins._cluster_plugin_enqueue_manual_request", return_value=43) as enqueue, \
             patch("mcd_agent.plugins._wait_manual_requests", return_value=(True, {("host-b", 43): "done"})) as wait, \
             patch("mcd_agent.plugins._cluster_plugin_set_phase"):
            _cluster_plugin_cache_clear_all(
                config=cfg,
                install=install,
                key="op-key",
                request_hash="req",
                expected_hosts=["host-a", "host-b"],
                reference_host="host-a",
            )

        local_clear.assert_called_once_with(cfg, install)
        enqueue.assert_called_once()
        self.assertEqual(enqueue.call_args.kwargs["target_host_name"], "host-b")
        wait.assert_called_once()

    def test_non_reference_cluster_plugin_operation_delegates_without_local_apply(self) -> None:
        cfg = SimpleNamespace(cluster_id="cluster-a")
        install = SimpleNamespace(root="/var/www/ss/public_html")
        selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {"version": "1.0.0"}}]

        with patch("mcd_agent.plugins.mysql_state_enabled", return_value=True), \
             patch("mcd_agent.plugins._cluster_plugin_reference_host", return_value="host-a"), \
             patch("mcd_agent.plugins._cluster_local_host_name", return_value="host-b"), \
             patch("mcd_agent.plugins._cluster_plugin_expected_hosts", return_value=["host-a", "host-b"]), \
             patch("mcd_agent.plugins._cluster_plugin_local_is_reference", return_value=False), \
             patch("mcd_agent.plugins._cluster_plugin_delegate_to_reference", return_value=0) as delegate, \
             patch("mcd_agent.plugins._confirm_plugin_apply_inventory", return_value=[{"bundle": "DemoBundle", "expected_version": "1.0.0", "installed_version": "1.0.0", "confirmed": True}]), \
             patch("mcd_agent.plugins._apply_plugin_file_changes") as apply_local:
            rc = _run_cluster_plugin_operation(
                config=cfg,
                install=install,
                install_root=install.root,
                manifest_dir="https://mcc.example/manifest/",
                fallback_ip=None,
                action="update",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
            )

        self.assertEqual(rc, 0)
        delegate.assert_called_once()
        apply_local.assert_not_called()

    def test_cluster_no_change_emits_exact_confirmed_inventory_after_post_steps(self) -> None:
        cfg = SimpleNamespace(
            cluster_id="cluster-a",
            plugins_post_cache_clear=True,
            plugins_post_install=True,
            plugins_cache_relative_paths=["var/cache/prod"],
            command_timeout_sec=60,
        )
        install = SimpleNamespace(root="/var/www/ss/public_html", db=None)
        selected = [{
            "bundle": "DemoBundle",
            "install_bundle": "DemoBundle",
            "item": {"bundle": "DemoBundle", "version": "2.0.4"},
        }]
        inventory = [{
            "bundle": "DemoBundle",
            "install_bundle": "DemoBundle",
            "expected_version": "2.0.4",
            "installed_version": "2.0.4",
            "status": "OK",
            "confirmed": True,
            "reason": "version match",
        }]
        output = io.StringIO()

        with redirect_stdout(output), patch(
            "mcd_agent.plugins.mysql_state_enabled", return_value=True
        ), patch(
            "mcd_agent.plugins._cluster_plugin_reference_host", return_value="host-a"
        ), patch(
            "mcd_agent.plugins._cluster_local_host_name", return_value="host-a"
        ), patch(
            "mcd_agent.plugins._cluster_plugin_expected_hosts", return_value=["host-a", "host-b"]
        ), patch(
            "mcd_agent.plugins._cluster_plugin_local_is_reference", return_value=True
        ), patch(
            "mcd_agent.plugins._cluster_plugin_begin_reference", return_value={"action": "execute"}
        ), patch(
            "mcd_agent.plugins._cluster_plugin_set_phase"
        ), patch(
            "mcd_agent.plugins._apply_plugin_file_changes", return_value=False
        ), patch(
            "mcd_agent.plugins._cluster_sync_bundle_names", return_value=["DemoBundle"]
        ), patch(
            "mcd_agent.plugins._plugin_selection_digest", return_value={"digest": "exact-digest", "status": "ok"}
        ), patch(
            "mcd_agent.plugins._cluster_plugin_wait_file_sync"
        ) as wait_sync, patch(
            "mcd_agent.plugins._cluster_plugin_cache_clear_all"
        ) as cache_clear, patch(
            "mcd_agent.plugins._run_plugin_install_reload"
        ) as plugin_reload, patch(
            "mcd_agent.plugins._run_plugin_cache_warmup"
        ) as cache_warmup, patch(
            "mcd_agent.plugins._confirm_plugin_apply_inventory", return_value=inventory
        ) as confirm_inventory:
            rc = _run_cluster_plugin_operation(
                config=cfg,
                install=install,
                install_root=install.root,
                manifest_dir="https://mcc.example/manifest/",
                fallback_ip=None,
                action="update",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
            )

        self.assertEqual(rc, 0)
        wait_sync.assert_called_once()
        self.assertEqual(cache_clear.call_count, 2)
        plugin_reload.assert_called_once_with(cfg, install, expected_bundles={"DemoBundle"})
        cache_warmup.assert_called_once_with(cfg, install)
        confirm_inventory.assert_called_once()
        results = [
            json.loads(line.split("=", 1)[1])
            for line in output.getvalue().splitlines()
            if line.startswith("MCD_PLUGIN_APPLY_RESULT=")
        ]
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0]["files_applied"])
        self.assertEqual(results[0]["post_step_status"], "success")
        self.assertTrue(results[0]["cache_inventory_confirmed"])
        self.assertEqual(results[0]["overall_status"], "success")
        self.assertEqual(results[0]["inventory"], inventory)

    def test_cluster_remove_verifies_sync_even_when_reference_already_absent(self) -> None:
        cfg = SimpleNamespace(
            cluster_id="cluster-a",
            plugins_post_cache_clear=False,
            plugins_post_install=False,
        )
        install = SimpleNamespace(root="/var/www/ss/public_html")
        selected = [{"bundle": "DemoBundle", "install_bundle": "DemoBundle", "item": {"version": "1.0.0"}}]

        with patch("mcd_agent.plugins.mysql_state_enabled", return_value=True), \
             patch("mcd_agent.plugins._cluster_plugin_reference_host", return_value="host-a"), \
             patch("mcd_agent.plugins._cluster_local_host_name", return_value="host-a"), \
             patch("mcd_agent.plugins._cluster_plugin_expected_hosts", return_value=["host-a", "host-b"]), \
             patch("mcd_agent.plugins._cluster_plugin_local_is_reference", return_value=True), \
             patch("mcd_agent.plugins._cluster_plugin_begin_reference", return_value={"action": "execute"}), \
             patch("mcd_agent.plugins._cluster_plugin_set_phase"), \
             patch("mcd_agent.plugins._apply_plugin_file_changes", return_value=False), \
             patch("mcd_agent.plugins._cluster_sync_bundle_names", return_value=["DemoBundle"]), \
             patch("mcd_agent.plugins._plugin_selection_digest", return_value={"digest": "missing-digest", "status": "ok"}), \
             patch("mcd_agent.plugins._cluster_plugin_wait_file_sync") as wait_sync:
            rc = _run_cluster_plugin_operation(
                config=cfg,
                install=install,
                install_root=install.root,
                manifest_dir="https://mcc.example/manifest/",
                fallback_ip=None,
                action="remove",
                selected=selected,
                auto_remove_bundles=[],
                rows_by_bundle={},
            )

        self.assertEqual(rc, 0)
        wait_sync.assert_called_once()

    def test_canonical_plugin_uid_matches_catalog_selector_contract(self) -> None:
        self.assertEqual(
            _canonical_plugin_uid({}, "AiEmailSectionsBundle"),
            "aiemailsectionsbundle:5-6-7",
        )
        self.assertEqual(
            _canonical_plugin_uid(
                {"mautic_majors": [7, 5, 6]}, "MauticLocaleFixBundle"
            ),
            "mauticlocalefixbundle:5-6-7",
        )
        self.assertEqual(
            _canonical_plugin_uid({"plugin_uid": "Vendor.Custom:6"}, "IgnoredBundle"),
            "vendor.custom:6",
        )
        self.assertEqual(
            _canonical_package_uid(
                {"package_uid": "Hostnet.Auth.Managed:6-7"},
                "HostnetAuthManagedBundle",
            ),
            "hostnet.auth.managed:6-7",
        )
        self.assertEqual(
            _canonical_package_uid({}, "HostnetAuthBundle"),
            "legacy.hostnetauthbundle",
        )

    def test_existing_state_connection_does_not_ensure_schema(self) -> None:
        sentinel = object()
        cfg = SimpleNamespace()

        with patch.object(state_backend, "_mysql_preflight", return_value=(True, "ok")) as preflight, \
             patch.object(state_backend, "_mysql_conn", return_value=sentinel) as mysql_conn, \
             patch.object(state_backend, "ensure_mysql_state_ready") as ensure_ready, \
             patch.object(state_backend, "_mysql_backoff_clear") as backoff_clear:
            conn = state_backend.mysql_state_existing_connection(cfg)

        self.assertIs(conn, sentinel)
        preflight.assert_called_once_with(cfg)
        mysql_conn.assert_called_once_with(cfg)
        backoff_clear.assert_called_once_with(cfg)
        ensure_ready.assert_not_called()


if __name__ == "__main__":
    unittest.main()
