from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import shutil
import sys
import tarfile
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from mcd_agent import __version__, self_update


def _canonical_source_fixture(parent: Path) -> tuple[Path, str]:
    """Test the real payload with isolated refs, independent of the user's branch."""
    repository = Path(__file__).parents[1]
    source = parent / "source"
    source.mkdir()
    shutil.copytree(repository / "mcd_agent", source / "mcd_agent", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name in ("pyproject.toml", "requirements.txt", "README.md", "sitecustomize.py"):
        shutil.copyfile(repository / name, source / name)
    # This fixture represents the historical monolithic package lane.
    for name in ("mcd_agent/__init__.py", "pyproject.toml"):
        metadata = source / name
        text = metadata.read_text()
        assert f'"{__version__}"' in text
        metadata.write_text(text.replace(f'"{__version__}"', '"1.7.124"', 1))
    (source / "tests").mkdir()
    (source / "tests" / "excluded.py").write_text("# development only\n")
    (source / "docs").mkdir()
    (source / "docs" / "excluded.md").write_text("development only\n")
    for args in (["init", "-q"], ["config", "user.name", "Runtime QA"], ["config", "user.email", "runtime-qa@example.invalid"], ["add", "."], ["commit", "-qm", "Canonical runtime fixture"]):
        subprocess.run(["git", *args], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=source, check=True, capture_output=True)
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=source, text=True).strip()
    remote = parent / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=source, check=True, capture_output=True)
    subprocess.run(["git", "update-ref", "refs/remotes/origin/main", commit], cwd=source, check=True)
    return source, commit


class RuntimePackageTests(unittest.TestCase):
    @staticmethod
    def _builder_module():
        path = Path(__file__).parents[1] / "tools" / "build-runtime-archive.py"
        spec = importlib.util.spec_from_file_location("mcd_build_runtime_archive", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_canonical_gate_rejects_stale_remote_wrong_sha_and_unknown_lane(self) -> None:
        builder = self._builder_module()
        with tempfile.TemporaryDirectory(prefix="mcd-canonical-stale-") as temporary:
            source, commit = _canonical_source_fixture(Path(temporary))
            with self.assertRaisesRegex(RuntimeError, "source commit mismatch"):
                builder._canonical_source_commit(source, "0" * 40)
            with self.assertRaisesRegex(RuntimeError, "unsupported release lane"):
                builder._canonical_source_commit(source, commit, "arbitrary")
            subprocess.run(["git", "commit", "--allow-empty", "-qm", "Remote advanced"], cwd=source, check=True, capture_output=True)
            subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=source, check=True, capture_output=True)
            subprocess.run(["git", "checkout", "-q", "--detach", commit], cwd=source, check=True, capture_output=True)
            subprocess.run(["git", "update-ref", "refs/remotes/origin/main", commit], cwd=source, check=True)
            with self.assertRaisesRegex(RuntimeError, "remote readback mismatch"):
                builder._canonical_source_commit(source, commit)

    def test_wheel_excludes_deleted_modules_in_reused_build_directory(self) -> None:
        builder = self._builder_module()
        with tempfile.TemporaryDirectory(prefix="mcd-stale-wheel-") as temporary:
            root = Path(temporary)
            source, _commit = _canonical_source_fixture(root)
            stale = source / "build/lib/mcd_agent/retired_os_recipe.py"
            stale.parent.mkdir(parents=True)
            stale.write_text("raise RuntimeError('retired OS recipe')\n")
            untracked = source / "mcd_agent/untracked_recipe.py"
            untracked.write_text("# not part of the selected source commit\n")
            wheel = builder._build_wheel(source, root / "wheel")
            with zipfile.ZipFile(wheel) as archive:
                self.assertNotIn("mcd_agent/retired_os_recipe.py", archive.namelist())
                self.assertNotIn("mcd_agent/untracked_recipe.py", archive.namelist())
                self.assertEqual(archive.read("mcd_agent/__init__.py"), (source / "mcd_agent/__init__.py").read_bytes())
            self.assertTrue(stale.exists())
            self.assertTrue(untracked.exists())

    def test_explicit_dev_lane_uses_only_the_maintained_remote_ref(self) -> None:
        builder = self._builder_module()
        commit = "1" * 40
        with (
            patch.object(builder, "_git_commit", side_effect=[commit, commit]),
            patch.object(builder, "_remote_branch_commit", return_value=commit) as remote,
            patch.object(builder, "_source_version", return_value="1.7.104"),
        ):
            resolved, metadata = builder._canonical_source_commit(Path("/tmp/source"), commit, "dev")
        self.assertEqual(resolved, commit)
        self.assertEqual(metadata["local_ref"], "origin/codex/mcd-1.7.17-plugin-config")
        self.assertEqual(metadata["remote_ref"], "refs/heads/codex/mcd-1.7.17-plugin-config")
        remote.assert_called_once_with(Path("/tmp/source"), "refs/heads/codex/mcd-1.7.17-plugin-config")

    def test_explicit_dev_lane_accepts_named_mcd_transport_ref(self) -> None:
        builder = self._builder_module()
        commit = "4" * 40
        with (
            patch.object(builder, "_git_commit", side_effect=[commit, commit]),
            patch.object(builder, "_remote_branch_commit", return_value=commit) as remote,
            patch.object(builder, "_source_version", return_value="1.7.123"),
        ):
            resolved, metadata = builder._canonical_source_commit(
                Path("/tmp/source"),
                commit,
                "dev",
                "refs/heads/codex/mcd-agent-https-operations",
            )
        self.assertEqual(resolved, commit)
        self.assertEqual(metadata["local_ref"], "origin/codex/mcd-agent-https-operations")
        self.assertEqual(metadata["remote_ref"], "refs/heads/codex/mcd-agent-https-operations")
        remote.assert_called_once_with(
            Path("/tmp/source"), "refs/heads/codex/mcd-agent-https-operations"
        )

    def test_canonical_ref_override_rejects_non_mcd_branch(self) -> None:
        builder = self._builder_module()
        with self.assertRaisesRegex(RuntimeError, "codex/mcd-\\* branch"):
            builder._canonical_source_commit(
                Path("/tmp/source"), "", "dev", "refs/heads/codex/other"
            )

    def test_canonical_ref_override_is_dev_only(self) -> None:
        builder = self._builder_module()
        with self.assertRaisesRegex(RuntimeError, "Dev lane"):
            builder._canonical_source_commit(
                Path("/tmp/source"), "", "stable", "refs/heads/codex/mcd-other"
            )

    def test_dev_lane_rejects_non_17_version(self) -> None:
        builder = self._builder_module()
        commit = "2" * 40
        with (
            patch.object(builder, "_git_commit", side_effect=[commit, commit]),
            patch.object(builder, "_remote_branch_commit", return_value=commit),
            patch.object(builder, "_source_version", return_value="1.6.203"),
        ):
            with self.assertRaisesRegex(RuntimeError, "1.7.x"):
                builder._canonical_source_commit(Path("/tmp/source"), commit, "dev")

    def test_stable_lane_keeps_origin_main_as_default(self) -> None:
        builder = self._builder_module()
        commit = "3" * 40
        with (
            patch.object(builder, "_git_commit", side_effect=[commit, commit]),
            patch.object(builder, "_remote_branch_commit", return_value=commit) as remote,
            patch.object(builder, "_source_version", return_value="1.6.204"),
        ):
            resolved, metadata = builder._canonical_source_commit(Path("/tmp/source"), commit)
        self.assertEqual(resolved, commit)
        self.assertEqual(metadata["local_ref"], "origin/main")
        self.assertEqual(metadata["remote_ref"], "refs/heads/main")
        remote.assert_called_once_with(Path("/tmp/source"), "refs/heads/main")

    def test_scheduler_core_uses_the_canonical_18_release_branch(self) -> None:
        builder = self._builder_module()
        source = Path("/tmp/source")
        commit = "3" * 40
        with (
            patch.object(builder, "_git_commit", return_value=commit) as local,
            patch.object(builder, "_remote_branch_commit", return_value=commit) as remote,
            patch.object(builder, "_source_version", return_value="1.8.0"),
            patch.object(builder, "_project_version", return_value="1.8.0"),
        ):
            resolved, metadata = builder._canonical_source_commit(source, commit, core_layout=True)
        self.assertEqual(resolved, commit)
        self.assertEqual(metadata["local_ref"], "origin/release/mcd-1.8")
        local.assert_any_call(source, "origin/release/mcd-1.8")
        remote.assert_called_once_with(source, "refs/heads/release/mcd-1.8")

    def test_monolithic_lane_cannot_package_the_scheduler_core_version(self) -> None:
        builder = self._builder_module()
        commit = "3" * 40
        with (
            patch.object(builder, "_git_commit", return_value=commit),
            patch.object(builder, "_remote_branch_commit", return_value=commit),
            patch.object(builder, "_source_version", return_value="1.8.0"),
        ):
            for lane in ("stable", "dev"):
                with self.assertRaisesRegex(RuntimeError, "scheduler-core package"):
                    builder._canonical_source_commit(Path("/tmp/source"), commit, lane)

    def test_runtime_manifest_is_hash_bound_and_rejects_checkout_material(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mcd-runtime-manifest-") as tmp:
            root = Path(tmp)
            package = root / "mcd_agent"
            package.mkdir()
            init = package / "__init__.py"
            init.write_text('__version__ = "1.5.134"\n', encoding="utf-8")
            required_runtime_files = []
            for name in ("daemon.py", "mcd_control.py", "state_push.py"):
                path = package / name
                path.write_text(f"# {name}\n", encoding="utf-8")
                required_runtime_files.append(path)
            requirements = root / "requirements.txt"
            requirements.write_text("PyMySQL>=1.1.1\n", encoding="utf-8")
            wheel_dir = root / "wheel"
            wheel_dir.mkdir()
            wheel = wheel_dir / "mcd_agent-1.5.134-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("mcd_agent/__init__.py", init.read_bytes())
            payload = {}
            for path in (init, *required_runtime_files, requirements, wheel):
                payload[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
            (root / "mcd-runtime-manifest.json").write_text(
                json.dumps(
                    {
                        "schema": "mcd-runtime-package-v1",
                        "version": "1.5.134",
                        "wheel": "wheel/mcd_agent-1.5.134-py3-none-any.whl",
                        "requirements": "requirements.txt",
                        "payload_sha256": payload,
                    }
                ),
                encoding="utf-8",
            )

            manifest = self_update._runtime_manifest(root)
            self.assertEqual(manifest["version"], "1.5.134")
            self.assertEqual(self_update._runtime_wheel(root), wheel.resolve())
            scenario = root / "scenario" / "mautic-upgrade" / "1.0.0" / "scenario.sh"
            scenario.parent.mkdir(parents=True)
            scenario.write_text("#!/bin/sh\n", encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "mutable cache directory"):
                self_update._runtime_manifest(root)
            manifest = self_update._runtime_manifest(root, allow_runtime_cache=True)
            self.assertEqual(manifest["version"], "1.5.134")
            (root / "README.md").write_text("checkout material\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                self_update._runtime_manifest(root, allow_runtime_cache=True)

    def test_runtime_cache_is_preserved_without_accepting_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="mcd-runtime-cache-") as tmp:
            root = Path(tmp)
            active = root / "runtime"
            staged = root / "runtime.next"
            scenario = active / "scenario" / "mautic-upgrade" / "1.0.0" / "scenario.sh"
            scenario.parent.mkdir(parents=True)
            scenario.write_text("#!/bin/sh\n", encoding="utf-8")
            staged.mkdir()

            self.assertEqual(self_update._preserve_runtime_cache(active, staged), ["scenario"])
            self.assertEqual(
                (staged / "scenario" / "mautic-upgrade" / "1.0.0" / "scenario.sh").read_text(encoding="utf-8"),
                "#!/bin/sh\n",
            )

            shutil.rmtree(staged / "scenario")
            (scenario.parent / "escape").symlink_to(root)
            with self.assertRaisesRegex(RuntimeError, "contains a symlink"):
                self_update._preserve_runtime_cache(active, staged)

    def test_builder_emits_runtime_only_archive_with_detached_provenance(self) -> None:
        root = Path(__file__).parents[1]
        builder = root / "tools" / "build-runtime-archive.py"
        with tempfile.TemporaryDirectory(prefix="mcd-runtime-test-") as tmp:
            source, canonical_commit = _canonical_source_fixture(Path(tmp))
            archive = Path(tmp) / "mcd-agent-runtime.tar.gz"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(builder),
                    "--source",
                    str(source),
                    "--output",
                    str(archive),
                    "--source-commit",
                    canonical_commit,
                    "--source-archive-sha256",
                    "a" * 64,
                ],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            self.assertTrue(archive.is_file())

            with tarfile.open(archive, "r:gz") as tar:
                names = tar.getnames()
                self.assertIn("mcd-runtime-manifest.json", names)
                self.assertIn("mcd_agent/__init__.py", names)
                self.assertIn("mcd_agent/mcd_control.py", names)
                self.assertIn("mcd_agent/empty_leads_cleanup.py", names)
                self.assertIn("mcd_agent/state_push.py", names)
                wheel_names = [name for name in names if name.startswith("wheel/") and name.endswith(".whl")]
                self.assertEqual(len(wheel_names), 1)
                forbidden = {
                    "tests",
                    "docs",
                    "README.md",
                    "ALGORITHM.md",
                    "TEST_ALGORITHM.md",
                    "CHANGELOG.md",
                    "pyproject.toml",
                }
                self.assertFalse(
                    [name for name in names if name.split("/", 1)[0] in forbidden or name.endswith((".pyc", "/__pycache__"))]
                )
                manifest = json.loads(tar.extractfile("mcd-runtime-manifest.json").read())  # type: ignore[union-attr]
                self.assertEqual(manifest["schema"], "mcd-runtime-package-v1")
                self.assertEqual(manifest["source_commit"], canonical_commit)
                self.assertNotIn("source_archive_sha256", manifest)

                wheel_data = tar.extractfile(wheel_names[0]).read()  # type: ignore[union-attr]
                with tempfile.TemporaryDirectory(prefix="mcd-wheel-test-") as wheel_tmp:
                    wheel_path = Path(wheel_tmp) / Path(wheel_names[0]).name
                    wheel_path.write_bytes(wheel_data)
                    with zipfile.ZipFile(wheel_path) as wheel:
                        wheel_entries = wheel.namelist()
                        self.assertIn("mcd_agent/__init__.py", wheel_entries)
                        self.assertFalse(any(entry.startswith(("tests/", "docs/")) for entry in wheel_entries))

            receipt = json.loads(Path(str(archive) + ".receipt.json").read_text(encoding="utf-8"))
            self.assertTrue(receipt["runtime_only"])
            self.assertEqual(receipt["source_commit"], canonical_commit)
            self.assertEqual(receipt["source_archive_sha256"], "a" * 64)
            self.assertEqual(len(receipt["archive_sha256"]), 64)

    def test_builder_rejects_noncanonical_source_commit(self) -> None:
        root = Path(__file__).parents[1]
        builder = root / "tools" / "build-runtime-archive.py"
        with tempfile.TemporaryDirectory(prefix="mcd-runtime-provenance-") as tmp:
            source, _canonical_commit = _canonical_source_fixture(Path(tmp))
            archive = Path(tmp) / "mcd-agent-runtime.tar.gz"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(builder),
                    "--source",
                    str(source),
                    "--output",
                    str(archive),
                    "--source-commit",
                    "0" * 40,
                ],
                cwd=root,
                capture_output=True,
                text=True,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("source commit mismatch", proc.stderr or proc.stdout)


    def test_builder_rejects_feature_checkout_without_weakening_release_gate(self) -> None:
        builder = Path(__file__).parents[1] / "tools" / "build-runtime-archive.py"
        with tempfile.TemporaryDirectory(prefix="mcd-runtime-feature-") as tmp:
            source, canonical = _canonical_source_fixture(Path(tmp))
            (source / "README.md").write_text("feature checkout\n")
            subprocess.run(["git", "add", "README.md"], cwd=source, check=True)
            subprocess.run(["git", "commit", "-qm", "Feature fixture"], cwd=source, check=True)
            archive = Path(tmp) / "must-not-exist.tar.gz"
            proc = subprocess.run([sys.executable, str(builder), "--source", str(source), "--output", str(archive), "--source-commit", canonical], capture_output=True, text=True)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("not canonical origin/main", proc.stderr)
            self.assertFalse(archive.exists())


if __name__ == "__main__":
    unittest.main()
