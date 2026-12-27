"""MCC-enrolled outbound HTTPS. Only locally admitted operations can run."""
from __future__ import annotations

from contextlib import closing
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import sqlite3
from threading import Event
from subprocess import TimeoutExpired
import time
from urllib import error, request
from urllib.parse import urlsplit
from uuid import UUID

from mcd_agent import plugin_jobs

from mcd_agent.commercial_portal import _host_fingerprint
from mcd_agent.mcc_transport import mcc_request
from mcd_agent.operation_support import collect_operation_support
from mcd_agent.state_db import connect_state_db

SCHEMA = "mcd-instance-operations-v1"
CONSOLE_COMMANDS = {
    "mautic-console:segment_update": "segments:update",
    "mautic-console:campaign_rebuild": "campaigns:rebuild",
    "mautic-console:campaign_trigger": "campaigns:trigger",
    "mautic-console:import_run": "import",
    "mautic-console:cache_clear": "cache:clear",
    "mautic-console:cache_warmup": "cache:warmup",
}
ALLOWED = {*CONSOLE_COMMANDS, "mautic-cache:hard"}
PLUGIN_OPERATION = "mautic-plugins:enqueue"
PLUGIN_DELIVERY = "mcd-plugin-job-https-v1"
PLUGIN_JOB_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,127}")
SECRET = re.compile(r"[a-zA-Z0-9_-]{43}")


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def open_enrolled_request(req, *, timeout):
    return request.build_opener(NoRedirect()).open(req, timeout=timeout)


def _base_url(cfg):
    value = str(cfg.mcc_url).rstrip("/")
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment:
        raise ValueError("MCC operations require an exact HTTPS origin")
    return value


def enrolled_download_headers(cfg, url):
    enrolled = local_enrollment(cfg)
    if not enrolled:
        return {}
    origin = urlsplit(url)
    if f"{origin.scheme}://{origin.netloc}" != enrolled["origin"]:
        raise ValueError("Enrolled MCD download requires the registered HTTPS origin")
    return {
        "X-MCD-Enrollment-Token": enrolled["token"],
        "X-MCD-Enrolled-Host": enrolled["host_name"],
        "X-MCD-Agent-ID": enrolled["agent_id"],
        "X-MCD-Host-Fingerprint": enrolled["host_fingerprint"],
    }


def _post(cfg, route, payload, token=""):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    req = mcc_request(_base_url(cfg) + "/api/v1/agent/instance-operations/" + route,
                      json.dumps(payload).encode(), headers, method="POST")
    with open_enrolled_request(req, timeout=12) as res:
        payload = res.read(131073)
    if len(payload) > 131072:
        raise ValueError("MCC operation response exceeded its limit")
    return json.loads(payload)


def _credential_path(cfg):
    return Path(cfg.state_db_path).with_name("mcc-instance-operations.json")


def local_enrollment(cfg):
    if not getattr(cfg, "state_db_path", None):
        return None
    path = _credential_path(cfg)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as file:
        metadata = os.fstat(file.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_uid != os.geteuid():
            raise ValueError("Insecure MCD enrollment file")
        saved = json.loads(file.read(4096))
    if (saved["origin"] != _base_url(cfg) or saved["agent_id"] != cfg.agent_id
            or saved["host_fingerprint"] != _host_fingerprint()):
        return None
    if not SECRET.fullmatch(saved["token"]):
        raise ValueError("Invalid local MCC enrollment token")
    return saved


def registered_or_none(cfg):
    try:
        return local_enrollment(cfg)
    except (OSError, ValueError, KeyError, TypeError):
        logging.warning("Invalid local MCC enrollment file")
        return None


def register(cfg, host_name: str, code: str, *, via_push: bool = False):
    """The MCC creates the one-time registration; the agent supplies its own token."""
    if (not via_push and not SECRET.fullmatch(code)) or not cfg.agent_id:
        raise ValueError("Invalid MCC registration code or missing local agent identity")
    if not via_push and getattr(cfg, "mcc_token", None):
        raise ValueError("Remove the legacy shared MCC token before enrollment")
    path = _credential_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    identity = {"host_name": host_name, "agent_id": cfg.agent_id, "host_fingerprint": _host_fingerprint()}
    pending = path.with_suffix(".push-pending" if via_push else ".pending")
    try:
        fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    except FileExistsError:
        fd = os.open(pending, os.O_RDONLY | os.O_NOFOLLOW)
        with os.fdopen(fd) as file:
            metadata = os.fstat(file.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_uid != os.geteuid():
                raise ValueError("Insecure pending MCD enrollment file")
            state = json.loads(file.read(4096))
        if (state["origin"] != _base_url(cfg)
                or any(state[key] != value for key, value in identity.items())):
            raise ValueError("Pending MCC enrollment belongs to another identity")
    else:
        state = {**identity, "origin": _base_url(cfg), "token": secrets.token_urlsafe(32)}
        with os.fdopen(fd, "w") as file:
            json.dump(state, file)
            file.flush()
            os.fsync(file.fileno())
    body = {**identity, "agent_token": state["token"]}
    if via_push:
        result = _post(cfg, "register-push", body, cfg.mcc_token)
    else:
        result = _post(cfg, "register", {**body, "registration_code": code})
    if result != {"status": "registered"}:
        raise ValueError("MCC did not acknowledge registration")
    os.replace(pending, path)


def retry_push_registration(cfg):
    pending = _credential_path(cfg).with_suffix(".push-pending")
    if not pending.exists() or local_enrollment(cfg):
        return
    with os.fdopen(os.open(pending, os.O_RDONLY | os.O_NOFOLLOW)) as file:
        metadata = os.fstat(file.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & 0o077 or metadata.st_uid != os.geteuid():
            return
        host_name = json.loads(file.read(4096))["host_name"]
    register(cfg, host_name, "", via_push=True)


def reported_support(cfg, install, *, scenarios):
    from mcd_agent.cluster_routing import cluster_route_for_command, cluster_route_targets

    report = collect_operation_support(
        cfg, instance_uid=install.instance_uid, expected_root=install.root,
        expected_domain=install.primary_domain, scenarios=scenarios,
    )
    unsupported = {operation for operation, command in CONSOLE_COMMANDS.items()
                   if cluster_route_targets(cfg, cluster_route_for_command(command))}
    if cluster_route_targets(cfg, "cache"):
        unsupported.add("mautic-cache:hard")
    report["operations"] = [operation for operation in report["operations"]
                            if operation["operation_id"] not in unsupported]
    if any(operation["operation_id"] == PLUGIN_OPERATION for operation in report["operations"]):
        from mcd_agent.plugins import plugin_filesystem_component_preflight

        ready = plugin_filesystem_component_preflight(cfg, refresh=False).get("status") == "ready"
        if ready:
            for operation in report["operations"]:
                if operation["operation_id"] == PLUGIN_OPERATION:
                    operation["context"]["receipt"]["delivery"] = PLUGIN_DELIVERY
    return report


def _operation_digest(operation):
    value = json.dumps(operation, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def _local_support_matches(cfg, job):
    operation_id = job["operation_id"]
    target = job["instance"]
    observed = collect_operation_support(
        cfg, operation=operation_id, instance_uid=target["instance_uid"],
        expected_root=target["application_root"], expected_domain=target["primary_domain"],
    )
    if observed["status"] != "ok" or observed["instance"] != target or len(observed["operations"]) != 1:
        return False
    operation = observed["operations"][0]
    if operation_id == PLUGIN_OPERATION:
        operation["context"]["receipt"]["delivery"] = PLUGIN_DELIVERY
    if operation["provider"] != "native" or _operation_digest(operation) != job["operation_digest"]:
        return False
    return True


def execute_job(cfg, job):
    if job["expires_at"] < time.time():
        return 2, "expired"
    operation_id = job["operation_id"]
    if operation_id not in ALLOWED:
        return 2, "unsupported"
    if not _local_support_matches(cfg, job):
        return 2, "unsupported"
    target = job["instance"]
    entity_id = job["entity_id"]
    if entity_id is not None and (type(entity_id) is not int or not 1 <= entity_id <= 2147483647):
        return 2, "unsupported"
    from mcd_agent import cli
    root, php, run_as = cli._resolve_registered_command_runtime(cfg, target["instance_uid"])
    local_root = Path(root)
    if root != target["application_root"] or not local_root.is_absolute() or local_root == Path("/"):
        return 2, "unsupported"
    if operation_id == "mautic-cache:hard":
        if cli.cluster_route_targets(cfg, cli.cluster_route_for_command("cache:clear")):
            return 2, "unsupported"
        cache_root = local_root / "var" / "cache"
        if cache_root.resolve() != cache_root:
            return 2, "unsupported"
        code, _output = cli._run_cache_hard_clear(cfg, root, run_as_user=run_as)
        return code, "completed"
    # Network-originated actions stay on the selected instance. The CLI
    # handler normally can fan out a cluster route, which would violate this
    # transport's scope. A host must explicitly expose a local route here.
    command = CONSOLE_COMMANDS[operation_id]
    if cli.cluster_route_targets(cfg, cli.cluster_route_for_command(command)):
        return 2, "unsupported"
    code, _output = cli._run_manual_command_with_scheduler(
        cfg=cfg, root=root, php_bin=php, run_as_user=run_as,
        command=command, instance_id=entity_id,
        timeout_sec=min(3600, max(1, int(cfg.command_timeout_sec or 1800))),
    )
    return code, "completed"


def _job_allowed(job, identity):
    try:
        keys = {"schema", "job_id", "agent_id", "host_fingerprint", "expires_at",
                "instance", "operation_id", "operation_digest", "entity_id"}
        plugin = job["operation_id"] == PLUGIN_OPERATION
        if plugin:
            keys.add("plugin_request")
        return (isinstance(job, dict) and set(job) == keys and job["schema"] == SCHEMA
                and (PLUGIN_JOB_ID.fullmatch(job["job_id"]) is not None if plugin
                     else str(UUID(job["job_id"])) == job["job_id"])
                and type(job["expires_at"]) is int
                and all(job[key] == identity[key] for key in ("agent_id", "host_fingerprint")))
    except (ValueError, TypeError, KeyError, AttributeError):
        return False


def _plugin_request(job):
    request = job["plugin_request"]
    selections = request["selections"]
    if not isinstance(selections, list) or not 1 <= len(selections) <= 100:
        raise plugin_jobs.PluginJobError("plugin_selections_invalid")
    canonical = plugin_jobs.canonical_request(
        instance_uid=job["instance"]["instance_uid"],
        operation_id=job["job_id"],
        plugin_uids=[row["plugin_uid"] for row in selections],
        package_uids=[row["package_uid"] for row in selections],
        action=request["action"],
    )
    for selection, incoming in zip(canonical["selections"], selections):
        sha256 = incoming["sha256"]
        if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise plugin_jobs.PluginJobError("plugin_package_digest_invalid")
        selection["sha256"] = sha256
    if (request != canonical or job["entity_id"] is not None
            or len({selection["package_uid"] for selection in selections}) != len(selections)):
        raise plugin_jobs.PluginJobError("plugin_request_invalid")
    return canonical


def _poll_plugin_job(cfg, job):
    from mcd_agent.cli import _enqueue_plugin_job
    from mcd_agent.daemon import TaskStore

    request = _plugin_request(job)
    expected = plugin_jobs.request_sha256(request)
    key = plugin_jobs.runtime_key(job["job_id"])
    with closing(TaskStore(cfg.state_db_path, cfg)) as store:
        record = store.get_runtime_sync(key)
        if record is None:
            if job["expires_at"] < time.time():
                return {"outcome": "expired", "return_code": 2}, True
            if not _local_support_matches(cfg, job):
                return {"outcome": "unsupported", "return_code": 2}, True
            _enqueue_plugin_job(cfg, store, request, expected_root=job["instance"]["application_root"])
            record = store.get_runtime_sync(key)
        if not record or record.get("request_sha256") != expected:
            raise plugin_jobs.PluginJobError("plugin_operation_id_conflict")
        status = plugin_jobs.status_result(store, record, mcc_enabled=True)
    remote = status["status"]
    return {
        "outcome": "plugin_status", "return_code": 1 if remote in {"failed", "cancelled"} else 0,
        "plugin_status": status,
    }, remote not in {"queued", "running"}


def poll_once(cfg, *, executor=execute_job):
    enrolled = local_enrollment(cfg)
    if not enrolled:
        return "not_enrolled"
    identity = {key: enrolled[key] for key in ("host_name", "agent_id", "host_fingerprint")}
    token = enrolled["token"]
    # Hold the single-worker lock across execution. A process killed mid-job
    # leaves a durable running marker, which is reconciled without a rerun.
    lock_path = Path(cfg.state_db_path).with_name("mcc-instance-operations.lock")
    fd = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        return _poll_owned(cfg, identity, token, executor)


def _poll_owned(cfg, identity, token, executor):
    job = _post(cfg, "poll", identity, token)["job"]
    if job is None:
        return "idle"
    if not _job_allowed(job, identity):
        return "invalid_delivery"
    job_id = job["job_id"]
    request_sha = _operation_digest(job)
    with closing(connect_state_db(cfg.state_db_path)) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS mcc_instance_operations (
                   job_id TEXT PRIMARY KEY, request_sha TEXT NOT NULL, result TEXT)""")
        previous = db.execute("SELECT request_sha, result FROM mcc_instance_operations WHERE job_id = ?",
                              (job_id,)).fetchone()
        if previous is not None and previous[0] != request_sha:
            return "conflicting_delivery"
        if previous is not None and previous[1] is not None:
            receipt = json.loads(previous[1])
            _post(cfg, "result", {**identity, **receipt}, token)
            return "replayed_receipt"
        if previous is None:
            db.execute("INSERT INTO mcc_instance_operations VALUES (?, ?, NULL)", (job_id, request_sha))
            db.commit()
    if job["operation_id"] == PLUGIN_OPERATION:
        try:
            fields, terminal = _poll_plugin_job(cfg, job)
        except (KeyError, TypeError, plugin_jobs.PluginJobError) as exc:
            logging.warning("MCD plugin intent %s refused: %s", job_id, str(exc))
            fields, terminal = {"outcome": "unsupported", "return_code": 2}, True
        receipt = {"job_id": job_id, **fields}
    elif previous is None:
        try:
            code, outcome = executor(cfg, job)
        except TimeoutExpired:
            code, outcome = 124, "timed_out"
        except Exception as exc:
            logging.warning("MCD instance operation %s failed: %s", job_id, type(exc).__name__)
            code, outcome = 1, "executor_error"
    else:
        code, outcome = 1, "interrupted"
    if job["operation_id"] != PLUGIN_OPERATION:
        receipt = {"job_id": job_id, "return_code": min(255, max(0, int(code))), "outcome": outcome}
        terminal = True
    if terminal:
        with closing(connect_state_db(cfg.state_db_path)) as db:
            db.execute("UPDATE mcc_instance_operations SET result = ? WHERE job_id = ?", (json.dumps(receipt), job_id))
            db.commit()
    _post(cfg, "result", {**identity, **receipt}, token)
    return receipt["outcome"]


def run_poller(current_config, stop: Event):
    delay = 5
    while not stop.wait(delay):
        try:
            status = poll_once(current_config())
            delay = 30 if status == "not_enrolled" else 5
        except (OSError, ValueError, KeyError, TypeError, error.URLError, sqlite3.Error):
            logging.warning("MCC instance operation poll unavailable")
            delay = min(60, delay * 2)
