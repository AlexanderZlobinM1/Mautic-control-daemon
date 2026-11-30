from __future__ import annotations

import json
import os

import pytest

from mcd_agent.instance_fallback import InstanceFallbackError, fallback_path, read_fallback, write_fallback


def _write(tmp_path, monkeypatch, *, role: str = "active"):
    app = tmp_path / "example.sales-snap.ru" / "public_html"
    app.mkdir(parents=True)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *_args: None)
    monkeypatch.setattr(os, "fchown", lambda *_args: None)
    return app, write_fallback(
        canonical_domain="example.sales-snap.ru",
        instance_uid="mcd-example",
        instance_code=None,
        application_root=str(app),
        install_type="composer",
        local_host="source.example",
        local_root=str(app),
        active_host="active.example",
        active_root=str(app),
        role=role,
        migration_receipt_revision="mcd-instance-migration-result-v1",
        migration_receipt_digest="sha256:" + "a" * 64,
    )


def test_writes_atomic_static_fallback_only_with_allowed_fields(tmp_path, monkeypatch):
    app, receipt = _write(tmp_path, monkeypatch)
    path = fallback_path(app)
    payload = json.loads(path.read_text(encoding="utf-8"))

    assert receipt["schema"] == "mcd-instance-fallback-receipt-v1"
    assert receipt["role"] == "active"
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


def test_roles_and_root_privilege_are_fail_closed(tmp_path, monkeypatch):
    app = tmp_path / "site" / "public_html"
    app.mkdir(parents=True)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    with pytest.raises(InstanceFallbackError, match="root_required"):
        write_fallback(
            canonical_domain="example.sales-snap.ru", instance_uid=None, instance_code=None,
            application_root=str(app), install_type="composer", local_host="local", local_root=str(app),
            active_host="active", active_root=str(app), role="active",
            migration_receipt_revision="migration-v1", migration_receipt_digest="b" * 64,
        )

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(os, "chown", lambda *_args: None)
    with pytest.raises(InstanceFallbackError, match="role_invalid"):
        write_fallback(
            canonical_domain="example.sales-snap.ru", instance_uid=None, instance_code=None,
            application_root=str(app), install_type="composer", local_host="local", local_root=str(app),
            active_host="active", active_root=str(app), role="stale",
            migration_receipt_revision="migration-v1", migration_receipt_digest="b" * 64,
        )


def test_migration_artifact_retains_local_and_active_bindings(tmp_path, monkeypatch):
    app, receipt = _write(tmp_path, monkeypatch, role="migration_artifact")
    payload = read_fallback(app)
    assert payload is not None
    assert payload["role"] == "migration_artifact"
    assert receipt["local"] == payload["local"]
    assert receipt["active"] == payload["active"]
