"""Transfer pinned migration blocks through an active, registered MCC relay."""

from __future__ import annotations

from hashlib import sha256
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import stat
import tempfile
from time import monotonic, sleep
from urllib import error, request
from urllib.parse import urlsplit
from uuid import UUID

from mcd_agent.enrollment import _NoRedirect
from mcd_agent.mcc_transport import mcc_request

BLOCK_BYTES = 8 * 1024 * 1024
MAX_BLOCKS = 8192
MAX_METADATA_BYTES = 2 * 1024 * 1024
STREAMS = {"files", "database"}
MANIFEST_SCHEMA = "mcd-migration-stream-manifest-v1"
MANIFEST_RECEIPT_SCHEMA = "mcc-mcd-migration-manifest-receipt-v1"
BLOCKS_SCHEMA = "mcc-mcd-migration-blocks-v1"
COMPLETE_SCHEMA = "mcd-migration-stream-complete-v1"
COMPLETE_RECEIPT_SCHEMA = "mcc-mcd-migration-stream-receipt-v1"
_SHA = re.compile(r"[0-9a-f]{64}")


class MigrationRelayError(RuntimeError):
    """A redacted, terminal stream-admission or integrity failure."""


class _RetryRelay(Exception):
    """Both participants may resume the same immutable block."""


def _canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode()


def manifest_sha256(manifest: dict) -> str:
    return sha256(_canonical(manifest)).hexdigest()


def _is_sha(value) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _validate_manifest(value, migration_id: str, stream: str) -> dict:
    if (not isinstance(value, dict) or set(value) != {"schema", "migration_id", "stream", "total_bytes", "sha256", "blocks"}
            or value["schema"] != MANIFEST_SCHEMA or value["migration_id"] != migration_id
            or value["stream"] != stream or not _is_sha(value["sha256"])
            or type(value["total_bytes"]) is not int or value["total_bytes"] < 0
            or not isinstance(value["blocks"], list) or len(value["blocks"]) > MAX_BLOCKS):
        raise MigrationRelayError("migration_stream_manifest_invalid")
    total = 0
    for number, row in enumerate(value["blocks"]):
        if (not isinstance(row, dict) or set(row) != {"number", "size_bytes", "sha256"}
                or type(row["number"]) is not int or row["number"] != number
                or type(row["size_bytes"]) is not int or not 0 < row["size_bytes"] <= BLOCK_BYTES
                or not _is_sha(row["sha256"])):
            raise MigrationRelayError("migration_stream_block_pin_invalid")
        total += row["size_bytes"]
    if total != value["total_bytes"] or not total and value["sha256"] != sha256(b"").hexdigest():
        raise MigrationRelayError("migration_stream_manifest_size_invalid")
    if len(_canonical(value)) > MAX_METADATA_BYTES:
        raise MigrationRelayError("migration_stream_manifest_too_large")
    return value


def _private_file(path: Path, flags: int, mode: str):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise MigrationRelayError("migration_stream_staging_untrusted")
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


def _check_private_staging(directory: Path) -> None:
    entry = directory.lstat()
    if (not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid()
            or stat.S_IMODE(entry.st_mode) != 0o700):
        raise MigrationRelayError("migration_stream_staging_untrusted")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _whole_hash(file) -> str:
    file.seek(0)
    digest = sha256()
    for chunk in iter(lambda: file.read(BLOCK_BYTES), b""):
        digest.update(chunk)
    return digest.hexdigest()


class MigrationRelay:
    def __init__(self, registration: dict, migration_id: str, stream: str, *, timeout_sec: int = 6 * 60 * 60):
        origin = registration.get("mcc_origin", "")
        credential = registration.get("catalog_credential")
        parsed = urlsplit(origin)
        try:
            valid_id = isinstance(migration_id, str) and str(UUID(migration_id)) == migration_id
        except ValueError:
            valid_id = False
        if (not valid_id or stream not in STREAMS
                or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
                or parsed.path or parsed.query or parsed.fragment or not credential or timeout_sec <= 0):
            raise MigrationRelayError("migration_relay_scope_invalid")
        self.base = f"{origin}/api/v1/migrations/{migration_id}/streams/{stream}"
        self.migration_id, self.stream = migration_id, stream
        self.headers = {"Authorization": f"Bearer {credential}"}
        self.opener = request.build_opener(_NoRedirect())
        self.deadline = monotonic() + timeout_sec

    def time_left(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise MigrationRelayError("migration_relay_deadline_exceeded")
        return remaining

    def _open(self, resource: str, *, method: str = "GET", data: bytes | None = None, headers=None, wait_manifest=False):
        req = mcc_request(f"{self.base}/{resource}", method=method, data=data,
                          headers={**self.headers, **(headers or {})})
        try:
            return self.opener.open(req, timeout=min(60, self.time_left()))
        except error.HTTPError as exc:
            code = exc.code
            exc.close()
            if code in {503, 504} or (wait_manifest and code == 404):
                raise _RetryRelay() from None
            if code == 409:
                raise MigrationRelayError("migration_relay_pin_conflict") from None
            raise MigrationRelayError(f"migration_relay_http_{code}") from None
        except OSError:
            raise _RetryRelay() from None

    def _poll(self, operation):
        while True:
            try:
                return operation()
            except _RetryRelay:
                sleep(min(1.0, self.time_left()))

    def _metadata(self, resource: str, payload: dict | None = None, *, wait_manifest=False) -> dict:
        data = _canonical(payload) if payload is not None else None
        with self._open(resource, method="POST" if data is not None else "GET",
                        data=data, headers={"Content-Type": "application/json"} if data is not None else None,
                        wait_manifest=wait_manifest) as response:
            try:
                raw = response.read(MAX_METADATA_BYTES + 1)
            except (OSError, IncompleteRead):
                raise _RetryRelay() from None
        if len(raw) > MAX_METADATA_BYTES:
            raise MigrationRelayError("migration_relay_metadata_too_large")
        try:
            value = json.loads(raw)
        except (ValueError, RecursionError):
            raise MigrationRelayError("migration_relay_metadata_invalid") from None
        if not isinstance(value, dict):
            raise MigrationRelayError("migration_relay_metadata_invalid")
        return value

    def _blocks(self, *, wait_manifest=False) -> tuple[dict, str, dict]:
        status = self._metadata("blocks", wait_manifest=wait_manifest)
        manifest = _validate_manifest(status.get("manifest"), self.migration_id, self.stream)
        pin = manifest_sha256(manifest)
        wanted = status.get("wanted")
        if (status.get("schema") != BLOCKS_SCHEMA or status.get("manifest_sha256") != pin
                or status.get("migration_id") != self.migration_id or status.get("stream") != self.stream
                or type(status.get("complete")) is not bool or not isinstance(wanted, list)
                or len(wanted) > 1 or any(type(n) is not int or not 0 <= n < len(manifest["blocks"]) for n in wanted)):
            raise MigrationRelayError("migration_relay_blocks_invalid")
        return manifest, pin, status

    def publish(self, archive: Path) -> dict:
        """Publish the local manifest and fulfill each pending target GET."""
        with _private_file(archive, os.O_RDONLY, "rb") as source:
            if os.fstat(source.fileno()).st_size > MAX_BLOCKS * BLOCK_BYTES:
                raise MigrationRelayError("migration_stream_manifest_too_large")
            manifest = {
                "schema": MANIFEST_SCHEMA, "migration_id": self.migration_id, "stream": self.stream,
                "total_bytes": 0, "sha256": "", "blocks": [],
            }
            whole = sha256()
            offsets = []
            for block in iter(lambda: source.read(BLOCK_BYTES), b""):
                self.time_left()
                blocks = manifest["blocks"]
                if len(blocks) >= MAX_BLOCKS:
                    raise MigrationRelayError("migration_stream_manifest_too_large")
                offsets.append(manifest["total_bytes"])
                blocks.append({"number": len(blocks), "size_bytes": len(block), "sha256": sha256(block).hexdigest()})
                manifest["total_bytes"] += len(block)
                whole.update(block)
            manifest["sha256"] = whole.hexdigest()
            _validate_manifest(manifest, self.migration_id, self.stream)
            pin = manifest_sha256(manifest)
            accepted = self._poll(lambda: self._metadata("manifest", manifest))
            if (accepted.get("schema") != MANIFEST_RECEIPT_SCHEMA or accepted.get("manifest_sha256") != pin
                    or accepted.get("status") not in {"accepted", "duplicate"}):
                raise MigrationRelayError("migration_relay_manifest_not_accepted")
            while True:
                _, observed_pin, status = self._poll(self._blocks)
                if observed_pin != pin:
                    raise MigrationRelayError("migration_relay_pin_conflict")
                if status["complete"]:
                    return self._result(manifest, pin)
                if not status["wanted"]:
                    sleep(min(1.0, self.time_left()))
                    continue
                number = status["wanted"][0]
                block_pin = manifest["blocks"][number]
                source.seek(offsets[number])
                data = source.read(block_pin["size_bytes"])
                if len(data) != block_pin["size_bytes"] or sha256(data).hexdigest() != block_pin["sha256"]:
                    raise MigrationRelayError("migration_source_archive_changed")
                try:
                    with self._open(f"blocks/{number}", method="PUT", data=data, headers={
                        "Content-Type": "application/octet-stream", "Content-Length": str(len(data)),
                        "X-MCD-Block-SHA256": block_pin["sha256"],
                    }) as response:
                        if response.status != 204:
                            raise MigrationRelayError("migration_relay_block_not_forwarded")
                except _RetryRelay:
                    sleep(min(1.0, self.time_left()))

    def _receive_block(self, row: dict) -> bytes:
        size = row["size_bytes"]
        with self._open(f"blocks/{row['number']}") as response:
            if (response.status != 200 or response.headers.get("Content-Length") != str(size)
                    or response.headers.get_content_type() != "application/octet-stream"):
                raise MigrationRelayError("migration_relay_block_response_invalid")
            try:
                content = response.read(size + 1)
            except (OSError, IncompleteRead):
                raise _RetryRelay() from None
        if len(content) != size:
            raise _RetryRelay()
        if sha256(content).hexdigest() != row["sha256"]:
            raise MigrationRelayError("migration_relay_block_sha256_mismatch")
        return content

    def receive(self, archive: Path) -> dict:
        """Verify and durably assemble only the target's missing or corrupt blocks."""
        manifest, pin, _ = self._poll(lambda: self._blocks(wait_manifest=True))
        total = manifest["total_bytes"]
        parent = archive.parent
        _check_private_staging(parent)
        try:
            with _private_file(archive, os.O_RDONLY, "rb") as ready:
                valid = os.fstat(ready.fileno()).st_size == total and _whole_hash(ready) == manifest["sha256"]
        except FileNotFoundError:
            valid = False
        if not valid:
            partial = archive.with_name(f".{archive.name}.{pin}.partial")
            with _private_file(partial, os.O_RDWR | os.O_CREAT, "r+b") as output:
                offset = 0
                for row in manifest["blocks"]:
                    self.time_left()
                    output.seek(offset)
                    current = output.read(row["size_bytes"])
                    if len(current) != row["size_bytes"] or sha256(current).hexdigest() != row["sha256"]:
                        output.seek(offset)
                        output.write(self._poll(lambda: self._receive_block(row)))
                        output.flush()
                        os.fsync(output.fileno())
                    offset += row["size_bytes"]
                output.truncate(total)
                output.flush()
                if _whole_hash(output) != manifest["sha256"]:
                    raise MigrationRelayError("migration_relay_stream_sha256_mismatch")
                os.fsync(output.fileno())
            os.replace(partial, archive)
            _sync_directory(parent)
        completion = {"schema": COMPLETE_SCHEMA, "migration_id": self.migration_id, "stream": self.stream,
                      "manifest_sha256": pin, "sha256": manifest["sha256"], "total_bytes": total,
                      "confirmed_blocks": len(manifest["blocks"])}
        reply = self._poll(lambda: self._metadata("complete", completion))
        if (reply.get("schema") != COMPLETE_RECEIPT_SCHEMA or reply.get("status") != "complete"
                or reply.get("manifest_sha256") != pin or reply.get("sha256") != manifest["sha256"]):
            raise MigrationRelayError("migration_relay_completion_unconfirmed")
        return self._result(manifest, pin)

    def publish_instance_files(self, config, staging: Path, *, instance_uid: str,
                               expected_root: str, expected_domain: str) -> dict:
        from mcd_agent.instance_migrate import stream_source_files
        from mcd_agent.mautic_local_context import load_cached_install

        install = load_cached_install(config, instance_uid=instance_uid)
        if (self.stream != "files" or install.instance_uid != instance_uid or install.root != expected_root
                or install.primary_domain != expected_domain):
            raise MigrationRelayError("migration_source_binding_changed")
        return self.publish_export(staging, lambda spool: stream_source_files(config, selector=instance_uid, output=spool))

    def publish_export(self, staging: Path, export) -> dict:
        """Spool one native export atomically before declaring its immutable manifest."""
        _check_private_staging(staging)
        archive = staging / f"{self.migration_id}.{self.stream}.source-archive"
        try:
            with _private_file(archive, os.O_RDONLY, "rb"):
                pass
        except FileNotFoundError:
            fd, temporary = tempfile.mkstemp(prefix=".export-", dir=staging)
            try:
                with os.fdopen(fd, "wb") as spool:
                    export(spool)
                    spool.flush()
                    os.fsync(spool.fileno())
                # A replay may publish the sealed spool but never replace it.
                try:
                    os.link(temporary, archive)
                except FileExistsError:
                    pass
                _sync_directory(staging)
            finally:
                Path(temporary).unlink(missing_ok=True)
        return self.publish(archive)

    def receive_instance_files(self, staging: Path, target_binding: dict) -> tuple[dict, dict]:
        from mcd_agent.instance_migrate import receive_target_files

        if self.stream != "files" or target_binding["operation_id"] != self.migration_id:
            raise MigrationRelayError("migration_target_binding_changed")
        archive = staging / f"{self.migration_id}.target-files.tar.gz"
        stream = self.receive(archive)
        with _private_file(archive, os.O_RDONLY, "rb") as staged:
            native = receive_target_files(
                target_root=target_binding["target_root"], input_stream=staged,
                domains_json=json.dumps(target_binding["domains"]), instance_uid=target_binding["instance_uid"],
                instance_code=target_binding["instance_code"], operation_id=self.migration_id,
                target_db_name=target_binding["target_db_name"], target_db_user=target_binding["target_db_user"],
            )
        return stream, native

    @staticmethod
    def _result(manifest: dict, pin: str) -> dict:
        return {"manifest_sha256": pin, "sha256": manifest["sha256"], "total_bytes": manifest["total_bytes"],
                "confirmed_blocks": len(manifest["blocks"])}
