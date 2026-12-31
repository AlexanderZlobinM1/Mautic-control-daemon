from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from mcd_agent.instance_fallback import InstanceFallbackError, fallback_path, read_fallback, write_fallback
from mcd_agent.mautic_patch_stage import application_root


def _write(tmp_path, monkeypatch, *, role: str = "active", prepare_system: bool = True, nested: bool = False):
    app = tmp_path / "example.sales-snap.ru" / "public_html"
    app.mkdir(parents=True)
    physical_root = app
    if nested:
        (app / "docroot/app").mkdir(parents=True)
        (app / "docroot/plugins").mkdir()
        (app / "bin").mkdir()
        (app / "bin/console").touch()
        physical_root = application_root(app)
    if prepare_system:
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        monkeypatch.setattr(os, "chown", lambda *_args, **_kwargs: None)
        monkeypatch.setattr(os, "fchown", lambda *_args, **_kwargs: None)
        monkeypatch.setattr("mcd_agent.instance_fallback.pwd.getpwnam", lambda _user: SimpleNamespace(pw_uid=1234, pw_gid=4321))
    return app, write_fallback(
        canonical_domain="example.sales-snap.ru",
        instance_uid="mcd-example",
        instance_code=None,
        application_root=str(physical_root),
        install_type="composer",
        local_host="source.example",
        local_root=str(app),
        active_host="active.example",
        active_root=str(app),
        role=role,
        runtime_user="mautic-runtime",
        migration_receipt_revision="mcd-instance-migration-result-v1",
        migration_receipt_digest="sha256:" + "a" * 64,
    )


def test_writes_atomic_static_fallback_only_with_allowed_fields(tmp_path, monkeypatch):
    app, receipt = _write(tmp_path, monkeypatch)
    path = fallback_path(app)
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert receipt["schema"] == "mcd-instance-fallback-receipt-v1"
    assert receipt["role"] == "active"
    assert receipt["owner"] == {"user": "mautic-runtime", "uid": 1234, "gid": 4321}
    assert receipt["path"] == str(path)
    assert payload["schema"] == "mcd-instance-fallback-v1"
    assert payload["application_root"] == str(app.resolve())
    assert payload["local"]["root"] == str(app.resolve())
    assert payload["active"]["host"] == "active.example"
    assert set(payload) == {
        "schema", "canonical_domain", "instance_uid", "application_root", "install_type",
        "local", "active", "role", "provenance",
    }
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert read_fallback(app) == payload


def test_nested_composer_fallback_keeps_the_registered_root_sibling(tmp_path, monkeypatch):
    root, receipt = _write(tmp_path, monkeypatch, role="migration_artifact", nested=True)

    assert receipt["path"] == str(fallback_path(root))
    assert receipt["local"]["root"] == str(root)
    assert read_fallback(root)["application_root"] == str(root / "docroot")
    assert not fallback_path(root / "docroot").exists()


def test_roles_and_root_privilege_are_fail_closed(tmp_path, monkeypatch):
    app = tmp_path / "site" / "public_html"
    app.mkdir(parents=True)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(InstanceFallbackError, match="root_required"):
        write_fallback(
            canonical_domain="example.sales-snap.ru", instance_uid=None, instance_code=None,
            application_root=str(app), install_type="composer", local_host="local", local_root=str(app),
            active_host="active", active_root=str(app), role="active",
            runtime_user="mautic-runtime",
            migration_receipt_revision="migration-v1", migration_receipt_digest="b" * 64,
        )

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *_args: None)
    with pytest.raises(InstanceFallbackError, match="role_invalid"):
        write_fallback(
            canonical_domain="example.sales-snap.ru", instance_uid=None, instance_code=None,
            application_root=str(app), install_type="composer", local_host="local", local_root=str(app),
            active_host="active", active_root=str(app), role="stale",
            runtime_user="mautic-runtime",
            migration_receipt_revision="migration-v1", migration_receipt_digest="b" * 64,
        )


def test_migration_artifact_retains_local_and_active_bindings(tmp_path, monkeypatch):
    app, receipt = _write(tmp_path, monkeypatch, role="migration_artifact")
    payload = read_fallback(app)
    assert payload is not None
    assert payload["role"] == "migration_artifact"
    assert receipt["local"] == payload["local"]
    assert receipt["active"] == payload["active"]


def test_recursively_aligns_existing_mcd_namespace_to_runtime_owner(tmp_path, monkeypatch):
    app = tmp_path / "example.sales-snap.ru" / "public_html"
    legacy = app.parent / ".mcd" / "nested" / "old-state.json"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("{}", encoding="utf-8")
    ownership_calls: list[tuple[str, int, int]] = []
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        os,
        "chown",
        lambda path, uid, gid, **_kwargs: ownership_calls.append((str(path), uid, gid)),
    )
    monkeypatch.setattr(
        os,
        "fchown",
        lambda _fd, uid, gid: ownership_calls.append(("fd", uid, gid)),
    )
    monkeypatch.setattr(
        "mcd_agent.instance_fallback.pwd.getpwnam",
        lambda _user: SimpleNamespace(pw_uid=1234, pw_gid=4321),
    )

    _write(tmp_path, monkeypatch, prepare_system=False)

    paths = {path for path, _uid, _gid in ownership_calls}
    assert str(app.parent / ".mcd") in paths
    assert str(legacy.parent) in paths
    assert str(legacy) in paths
    assert all((uid, gid) == (1234, 4321) for _path, uid, gid in ownership_calls)
    assert legacy.stat().st_mode & 0o777 == 0o600
    assert legacy.parent.stat().st_mode & 0o777 == 0o700


def test_missing_runtime_user_fails_closed(tmp_path, monkeypatch):
    app = tmp_path / "site" / "public_html"
    app.mkdir(parents=True)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr("mcd_agent.instance_fallback.pwd.getpwnam", lambda _user: (_ for _ in ()).throw(KeyError("missing")))

    with pytest.raises(InstanceFallbackError, match="runtime_user_unavailable"):
        write_fallback(
            canonical_domain="example.sales-snap.ru", instance_uid=None, instance_code=None,
            application_root=str(app), install_type="composer", local_host="local", local_root=str(app),
            active_host="active", active_root=str(app), role="active", runtime_user="missing-runtime",
            migration_receipt_revision="migration-v1", migration_receipt_digest="b" * 64,
        )
