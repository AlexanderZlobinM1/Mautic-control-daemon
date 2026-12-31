from hashlib import sha256
from uuid import uuid4

import pytest

from mcd_agent import migration_relay as relay


def test_resume_verifies_cached_block_and_reuses_completed_archive(tmp_path, monkeypatch):
    stage = tmp_path / "private"
    stage.mkdir(mode=0o700)
    archive = stage / "files.tar.gz"
    parts = (b"verified prefix", b"second block")
    migration = str(uuid4())
    manifest = {
        "schema": relay.MANIFEST_SCHEMA, "migration_id": migration, "stream": "files",
        "total_bytes": sum(map(len, parts)), "sha256": sha256(b"".join(parts)).hexdigest(),
        "blocks": [{"number": number, "size_bytes": len(part), "sha256": sha256(part).hexdigest()}
                   for number, part in enumerate(parts)],
    }
    pin = relay.manifest_sha256(manifest)
    partial = archive.with_name(f".{archive.name}.{pin}.partial")
    partial.write_bytes(parts[0] + b"!" * len(parts[1]))
    partial.chmod(0o600)
    client = relay.MigrationRelay({"mcc_origin": "https://mcc.fixture.test", "catalog_credential": "fixture"},
                                  migration, "files")
    calls = []

    def metadata(resource, payload=None, **_):
        if resource == "blocks":
            return {"schema": relay.BLOCKS_SCHEMA, "migration_id": migration, "stream": "files",
                    "manifest": manifest, "manifest_sha256": pin, "wanted": [], "complete": False}
        assert resource == "complete" and archive.read_bytes() == b"".join(parts)
        assert payload["confirmed_blocks"] == 2 and payload["manifest_sha256"] == pin
        return {"schema": relay.COMPLETE_RECEIPT_SCHEMA, "status": "complete",
                "manifest_sha256": pin, "sha256": manifest["sha256"]}

    def download(block):
        calls.append(block["number"])
        return parts[block["number"]]

    monkeypatch.setattr(client, "_metadata", metadata)
    monkeypatch.setattr(client, "_receive_block", download)
    assert client.receive(archive)["sha256"] == manifest["sha256"]
    assert client.receive(archive)["sha256"] == manifest["sha256"]
    assert calls == [1]
    assert not partial.exists()


def test_source_rejects_archive_larger_than_relay_limit_before_network(tmp_path, monkeypatch):
    archive = tmp_path / "database.tar"
    archive.write_bytes(b"0123456789")
    archive.chmod(0o600)
    client = relay.MigrationRelay({"mcc_origin": "https://mcc.fixture.test", "catalog_credential": "fixture"},
                                  str(uuid4()), "database")
    monkeypatch.setattr(relay, "BLOCK_BYTES", 4)
    monkeypatch.setattr(relay, "MAX_BLOCKS", 2)
    monkeypatch.setattr(client, "_metadata", lambda *_args, **_kw: pytest.fail("unexpected network request"))
    with pytest.raises(relay.MigrationRelayError, match="migration_stream_manifest_too_large"):
        client.publish(archive)
