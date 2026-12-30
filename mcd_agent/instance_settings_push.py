"""Read private instance settings and wake the registered state publisher."""

from __future__ import annotations

import ctypes
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
import pwd
import select
from sqlite3 import Error as SQLiteError
import stat
import struct
import sys
from time import monotonic
from uuid import uuid4

from mcd_agent.mautic_root_mapping import discover_root_mapping
from mcd_agent.plugin_console_protocol import client as plugin_console_client


ROOT = Path("/var/lib/mcd/instance-settings")
KIND = "advanced-permissions"
BUNDLE = "AdvancedPermissionsBundle"
SCHEMA = "mcd-instance-settings-snapshot-v1"
FILENAME = f"{KIND}.json"
ACK_KEY = "registered_instance_settings_acks"
BINDINGS_KEY = "instance_settings_spool_bindings"
MAX_SNAPSHOT_BYTES = 131072
MAX_FILE_BYTES = MAX_SNAPSHOT_BYTES * 6 + 512
MAX_PER_REPORT = 8
_LOCAL_SCHEMA = "advanced-permissions-local-sync-v1"
_RECEIVER_MARKER = {"schema": SCHEMA, "mode": "receiver", "sha256": None, "snapshot": None}
_DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
_EVENT = struct.Struct("iIII")
_MOVED_TO = 0x80
_QUEUE_OVERFLOW = 0x4000
_IGNORED = 0x8000
_ONLYDIR = 0x01000000
_DONT_FOLLOW = 0x02000000


def _read_snapshot(directory: Path, owner_uid: int) -> tuple[dict | None, bool]:
    """Distinguish a missing producer file from a file we must not trust."""
    try:
        directory_fd = os.open(directory, _DIRECTORY_FLAGS)
        try:
            flags = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDONLY
            try:
                file_fd = os.open(FILENAME, flags, dir_fd=directory_fd)
            except FileNotFoundError:
                return None, True
            with os.fdopen(file_fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner_uid
                        or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
                        or info.st_size > MAX_FILE_BYTES):
                    return None, False
                raw = stream.read(MAX_FILE_BYTES + 1)
        finally:
            os.close(directory_fd)
        if len(raw) > MAX_FILE_BYTES:
            return None, False
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or set(data) != {"schema", "mode", "sha256", "snapshot"}:
            return None, False
        if data["schema"] != SCHEMA:
            return None, False
        snapshot, digest = data["snapshot"], data["sha256"]
        if data["mode"] == "receiver" and snapshot is None and digest is None:
            return data, False
        if data["mode"] == "master" and isinstance(snapshot, str):
            encoded = snapshot.encode("utf-8")
            if 0 < len(encoded) <= MAX_SNAPSHOT_BYTES and sha256(encoded).hexdigest() == digest:
                return data, False
    except (OSError, ValueError, RecursionError):
        pass
    return None, False


def _describe_receiver(cfg, instance_uid: str, root: str) -> bool:
    try:
        describe = plugin_console_client(cfg, instance_uid, root, command="advanced-permissions:central-sync",
                                         max_request_bytes=256, timeout_sec=5)
        result = describe({"schema": _LOCAL_SCHEMA, "action": "describe"})
    except (OSError, SQLiteError, ValueError):
        return False
    return result.get("status") == "ok" and result.get("mode") == "receiver"


def _open_container(path: Path) -> int:
    path.mkdir(exist_ok=True, mode=0o711)
    fd = os.open(path, _DIRECTORY_FLAGS)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        os.close(fd)
        raise PermissionError("instance_settings_directory_untrusted")
    try:
        # Under mcd-api's umask, the daemon must grant traversal explicitly.
        # Only the MCD-owned container directories need to be traversable.
        mode = stat.S_IMODE(info.st_mode)
        if mode & 0o011 != 0o011:
            os.fchmod(fd, mode | 0o011)
    except OSError:
        os.close(fd)
        raise
    return fd


def _provision(root: Path, owners: dict[str, tuple[str, int, int]], store) -> set[str]:
    provisioned = set()
    recorded = store.get_runtime_sync(BINDINGS_KEY)
    bound = dict(recorded) if isinstance(recorded, dict) else {}
    # Validate the dedicated parent before creating or reopening its child.
    parent = _open_container(root.parent)
    try:
        fd = _open_container(root)
        try:
            for name, (instance_uid, uid, gid) in owners.items():
                try:
                    # A project path can be reused by a different inventory UID.
                    # Keep the older spool private and bind a fresh producer directory.
                    if bound.get(name) != instance_uid:
                        try:
                            os.rename(name, f".retired-{name}-{uuid4().hex}", src_dir_fd=fd, dst_dir_fd=fd)
                        except FileNotFoundError:
                            pass
                        bound[name] = instance_uid
                        store.put_runtime_sync(BINDINGS_KEY, bound)
                    try:
                        os.mkdir(name, mode=0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                    child = os.open(name, _DIRECTORY_FLAGS, dir_fd=fd)
                    try:
                        info = os.fstat(child)
                        if (info.st_uid, info.st_gid) != (uid, gid):
                            os.fchown(child, uid, gid)
                        if stat.S_IMODE(info.st_mode) != 0o700:
                            os.fchmod(child, 0o700)
                        provisioned.add(name)
                    finally:
                        os.close(child)
                except OSError:
                    logging.warning("MCD instance settings directory is unavailable")
        finally:
            os.close(fd)
    finally:
        os.close(parent)
    return provisioned


class SnapshotWatch:
    """Use Linux rename events to wake the existing send loop immediately."""

    def __init__(self) -> None:
        self.fd = -1
        self._watched: dict[Path, tuple[int, tuple[int, int]]] = {}
        self._libc = None
        if sys.platform == "linux":
            try:
                libc = ctypes.CDLL(None, use_errno=True)
                libc.inotify_add_watch.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
                self.fd = libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK)
            except (OSError, AttributeError):
                pass
            if self.fd >= 0:
                self._libc = libc
            else:
                logging.warning("MCD instance settings filesystem notifications unavailable")

    def update(self, directories: set[Path]) -> None:
        if self._libc is None:
            return
        desired = {}
        for directory in directories:
            try:
                info = directory.stat(follow_symlinks=False)
                desired[directory] = (info.st_dev, info.st_ino)
            except OSError:
                continue
        for directory, (watch, identity) in list(self._watched.items()):
            if desired.get(directory) != identity:
                self._libc.inotify_rm_watch(self.fd, watch)
                del self._watched[directory]
        for directory in desired.keys() - self._watched.keys():
            mask = _MOVED_TO | _ONLYDIR | _DONT_FOLLOW
            watch = self._libc.inotify_add_watch(self.fd, os.fsencode(directory), mask)
            if watch >= 0:
                self._watched[directory] = (watch, desired[directory])

    def wait(self, stop, timeout: float) -> None:
        if not self._watched:
            stop.wait(timeout)
            return
        deadline = monotonic() + timeout
        while not stop.is_set():
            remaining = deadline - monotonic()
            if remaining <= 0:
                return
            try:
                readable, _, _ = select.select([self.fd], [], [], min(1.0, remaining))
                if not readable:
                    continue
                events = os.read(self.fd, 65536)
            except OSError:
                logging.warning("MCD instance settings filesystem notifications failed")
                self.close()
                stop.wait(remaining)
                return
            position = 0
            changed = False
            while position < len(events):
                watch, mask, _, size = _EVENT.unpack_from(events, position)
                position += _EVENT.size
                name = events[position:position + size].split(b"\0", 1)[0]
                position += size
                if mask & _QUEUE_OVERFLOW or (mask & _MOVED_TO and name == FILENAME.encode()):
                    changed = True
                if mask & _IGNORED:
                    self._watched = {path: record for path, record in self._watched.items() if record[0] != watch}
            if changed:
                return

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
        self._libc = None
        self._watched.clear()


class InstanceSettingsPush:
    """Latest observations stay on disk until an exact state ACK is durable."""

    def __init__(self, root: Path = ROOT) -> None:
        self.root = root
        self.watch = SnapshotWatch()
        self.pending = False
        self._sent: dict[str, dict] = {}
        self._accepted: dict[str, dict] = {}
        self._binding: dict = {}
        self._more = False
        self._probes: dict[tuple[str, str, str], tuple[float, bool]] = {}

    def prepare(self, cfg, payload: dict, registration: dict, runtime_store, runtime_users: dict) -> dict:
        self._sent = {}
        self._more = False
        self.pending = False
        binding = {name: registration.get(name) for name in ("registration_id", "host_uid", "agent_id", "generation")}
        if self._binding != binding:
            self._probes.clear()
        self._binding = binding
        previous = runtime_store.get_runtime_sync(ACK_KEY)
        cached = previous.get("instances") if isinstance(previous, dict) and previous.get("binding") == self._binding else None
        self._accepted = dict(cached) if isinstance(cached, dict) else {}
        installs: list[tuple[dict, str, int, tuple[str, str, str]]] = []
        owners: dict[str, tuple[str, int, int]] = {}
        ambiguous: set[str] = set()
        for row in payload["instances"]:
            inventory = row.get("plugin_inventory") or {}
            if row.get("runtime") != "host" or inventory.get("status") != "ok":
                continue
            plugin = next((plugin for plugin in row.get("plugins", ()) if plugin.get("bundle") == BUNDLE), None)
            if plugin is None:
                continue
            try:
                local = row["root"]
                project = discover_root_mapping(local)["project_root"]
                user = pwd.getpwnam(runtime_users.get(local) or cfg.mautic_run_as_user)
                if user.pw_uid == 0:
                    continue
                name = sha256(project.encode()).hexdigest()
                if not isinstance(row["instance_uid"], str) or not row["instance_uid"]:
                    continue
            except (OSError, KeyError, ValueError):
                continue
            probe_key = (row["instance_uid"], local, str(plugin.get("version") or ""))
            installs.append((row, name, user.pw_uid, probe_key))
            if name in owners:
                ambiguous.add(name)
            owners[name] = (row["instance_uid"], user.pw_uid, user.pw_gid)
        for name in ambiguous:
            del owners[name]
        if not owners:
            self._probes.clear()
            self.watch.update(set())
            return payload
        try:
            provisioned = _provision(self.root, owners, runtime_store)
        except OSError:
            logging.warning("MCD private instance settings root is unavailable")
            return payload
        self.watch.update({self.root / name for name in provisioned})
        active = {probe_key for _, name, _, probe_key in installs if name in provisioned}
        self._probes = {key: value for key, value in self._probes.items() if key in active}
        installs.sort(key=lambda entry: self._probes.get(entry[3], (0.0, False))[0])
        outgoing = []
        probed = False
        for row, name, uid, probe_key in installs:
            if name not in provisioned:
                continue
            instance_uid, root = row["instance_uid"], row["root"]
            snapshot, missing = _read_snapshot(self.root / name, uid)
            if missing and self._accepted.get(instance_uid) != {"root": root, "mode": "receiver", "sha256": None}:
                due, receiver = self._probes.get(probe_key, (0.0, False))
                if monotonic() >= due:
                    # Bound console work and give the rest of the fleet its ordinary state report.
                    if probed:
                        self._more = True
                        continue
                    receiver = _describe_receiver(cfg, instance_uid, root)
                    probed = True
                    # Reuse a positive observation for ACK retries. Retry unavailable plugins
                    # on a later pass without repeatedly booting an unready Mautic install.
                    self._probes[probe_key] = (monotonic() + (30 if receiver else 300), receiver)
                    snapshot, missing = _read_snapshot(self.root / name, uid)
                if missing and receiver:
                    snapshot = _RECEIVER_MARKER
            if snapshot is None:
                continue
            marker = {"root": root, "mode": snapshot["mode"], "sha256": snapshot["sha256"]}
            if self._accepted.get(instance_uid) == marker:
                continue
            if len(self._sent) >= MAX_PER_REPORT:
                self._more = True
                break
            outgoing.append({**row, "settings_snapshots": {KIND: snapshot}})
            self._sent[instance_uid] = marker
        self.pending = self._more or bool(self._sent)
        if not self._sent:
            return payload
        snapshots = {row["instance_uid"]: row for row in outgoing}
        return {**payload, "instances": [snapshots.get(row["instance_uid"], row) for row in payload["instances"]]}

    @property
    def sending(self) -> bool:
        return bool(self._sent)

    def acknowledge(self, sequence: int, reply: dict, runtime_store) -> None:
        if reply.get("sequence") != sequence or not isinstance(reply.get("settings_snapshot_acks"), list):
            return
        for ack in reply["settings_snapshot_acks"]:
            if not isinstance(ack, dict) or ack.get("type") != KIND:
                continue
            uid = ack.get("instance_uid")
            if not isinstance(uid, str) or uid not in self._sent:
                continue
            marker = self._sent[uid]
            if all(key in ack and ack[key] == marker[key] for key in ("mode", "sha256")):
                self._accepted[uid] = marker
        runtime_store.put_runtime_sync(ACK_KEY, {"binding": self._binding, "instances": self._accepted})
        self.pending = self._more or any(self._accepted.get(uid) != marker for uid, marker in self._sent.items())
