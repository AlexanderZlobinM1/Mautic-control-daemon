from __future__ import annotations

from mcd_agent.maintenance_mode import instance_admission_gate

from mcd_agent.mcc_transport import mcc_request

from contextlib import contextmanager, redirect_stdout
import copy
from dataclasses import dataclass, replace
import hashlib
import io
import json
import ipaddress
import logging
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import shutil
import socket
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

from mcd_agent import __version__, plugin_registration
from mcd_agent.amazon_mailer_dep import ensure_composer_runtime_packages, ensure_mailer_packages_for_bundles
from mcd_agent.cluster_routing import cluster_local_identity_values, cluster_route_targets
from mcd_agent.config import AgentConfig
from mcd_agent.custom_scripts import (
    external_component_operation_input_fields,
    external_component_preflight,
    run_configured_external_operation,
)
from mcd_agent.db import MauticDB
from mcd_agent.discovery import discover_mautic
from mcd_agent.executor import build_mautic_exec_args, execute_mautic_command_template
from mcd_agent.host_identity import resolve_agent_identity
from mcd_agent.install_type import plugin_dir_candidates
from mcd_agent.instance_uid import canonical_instance_uid, instance_uid_matches
from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only
from mcd_agent.plugin_interactions import selection_conflicts_for_rules
from mcd_agent.plugin_update_policy import read_policy as read_plugin_auto_update_policy
from mcd_agent.runtime_overrides import fetch_runtime_overrides
from mcd_agent.runtime_descriptor import descriptor_for_root
from mcd_agent.state_backend import mysql_state_enabled, mysql_state_existing_connection, mysql_state_table_names


_C_RESET = "\033[0m"
_C_GREEN = "\033[32m"
_C_YELLOW = "\033[33m"
_C_RED = "\033[31m"
_C_GRAY = "\033[90m"
_BUNDLE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*Bundle(?:Dev)?$")
_PLUGIN_UID_RE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{2,127}$")
_CMD_SEP = "\x1f"
_CLUSTER_PLUGIN_SYNC_PREFIX = "mcd_plugin_operation:"
_CLUSTER_PLUGIN_SYNC_HOST_PREFIX = "__cluster__:"
_CLUSTER_PLUGIN_ACTIVE_PHASES = {
    "files",
    "files_running",
    "files_done",
    "file_sync",
    "cache_clear",
    "plugin_install",
}
_CLUSTER_PLUGIN_STALE_SEC = 3 * 60 * 60
_MAUTIC7_PLUGIN_RUNTIME_PACKAGES = {"nikic/php-parser:^5.0"}
_PLUGIN_CACHE_RESET_SCHEMA = "mcd-plugin-cache-reset-v1"
_PLUGIN_CONTAINER_BOOTSTRAP_SCHEMA = "mcd-plugin-container-bootstrap-v1"
_PLUGIN_APPLY_RESULT_SCHEMA = "mcd-plugin-apply-result-v1"
_PLUGIN_OPERATION_RESULT_SCHEMA = "mcd-plugin-operation-result-v2"
_PLUGIN_OPERATION_RESULT_PREFIX = "MCD_PLUGIN_OPERATION_RESULT="
_PLUGIN_OPERATION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
_PLUGIN_FILESYSTEM_COMPONENT_IDENTITY = "plugin-filesystem-component"
_PLUGIN_FILESYSTEM_STATUS_SCHEMA = "mcd-plugin-filesystem-status-v1"


@dataclass(frozen=True)
class PreparedPluginPublication:
    manifest: dict[str, Any]
    manifest_url: str
    packages: dict[str, tuple[Path, str] | None]


_GALERA_DANGEROUS_SQL_RE = re.compile(
    r"^\s*(ALTER|CREATE|DROP|RENAME|TRUNCATE|OPTIMIZE|ANALYZE|CHECK|REPAIR|LOCK|UNLOCK)\b",
    re.IGNORECASE,
)
_EXCLUSIVE_BUNDLE_PAIRS: dict[str, str] = {
    "AmazonSesBundle": "AmazonSesBundleDev",
    "AmazonSesBundleDev": "AmazonSesBundle",
    "MauticAmazonSesBundle": "AmazonSnsCallbackBundle",
    "AmazonSnsCallbackBundle": "MauticAmazonSesBundle",
    "SalesSnapBundle": "SalesSnapBundleDev",
    "SalesSnapBundleDev": "SalesSnapBundle",
}

_EXCLUSIVE_BUNDLE_GROUPS: tuple[set[str], ...] = ()


def _is_valid_bundle_name(name: str) -> bool:
    n = name.strip()
    if not n:
        return False
    if n.lower() in {"plugin", "plugins"}:
        return False
    return bool(_BUNDLE_NAME_RE.match(n))


def _normalize_plugin_uid(uid: str) -> str:
    raw = str(uid or "").strip().lower()
    raw = re.sub(r"[^a-z0-9_.:-]+", "-", raw)
    raw = raw.strip("-._:")
    return raw[:128]


def _valid_plugin_uid(uid: str) -> bool:
    return bool(_PLUGIN_UID_RE.match(str(uid or "").strip()))


def _canonical_plugin_uid(item: dict[str, Any], bundle: str) -> str:
    explicit = _normalize_plugin_uid(str(item.get("plugin_uid", "") or ""))
    if _valid_plugin_uid(explicit):
        return explicit

    raw_majors = item.get("mautic_majors")
    if raw_majors is None:
        raw_majors = item.get("mautic_versions")
    if raw_majors is None:
        raw_majors = item.get("mautic_major")
    if isinstance(raw_majors, (str, int)):
        raw_majors = re.findall(r"\d+", str(raw_majors))
    majors = sorted({int(value) for value in (raw_majors or []) if str(value).isdigit()})
    if not majors:
        majors = [5, 6, 7]
    return _normalize_plugin_uid(f"{bundle}:{'-'.join(str(value) for value in majors)}")


def _canonical_package_uid(item: dict[str, Any], bundle: str) -> str:
    """Return the stable identity of one package projection.

    ``plugin_uid`` identifies the logical plugin and may therefore be shared by
    mutually exclusive package variants. ``package_uid`` identifies one such
    variant and must stay stable when its version or archive changes. The
    namespaced fallback keeps legacy manifests usable until their owner
    publishes an explicit projection identity.
    """
    explicit = _normalize_plugin_uid(str(item.get("package_uid", "") or ""))
    if _valid_plugin_uid(explicit):
        return explicit
    fallback = _normalize_plugin_uid(f"legacy.{bundle}")
    return fallback if _valid_plugin_uid(fallback) else ""


def _install_bundle_for_manifest_bundle(bundle: str, item: dict[str, Any] | None = None) -> str:
    """
    Resolve filesystem install directory for a manifest bundle key.
    Manifest may explicitly override the install directory with
    `install_bundle`. Otherwise legacy Dev aliases are installed into the
    canonical bundle directory so runtime bundle paths remain stable.
    """
    b = str(bundle or "").strip()
    if isinstance(item, dict):
        explicit = str(item.get("install_bundle", "")).strip()
        if _is_valid_bundle_name(explicit):
            return explicit
    if b in _EXCLUSIVE_BUNDLE_PAIRS and b.endswith("Dev"):
        return _EXCLUSIVE_BUNDLE_PAIRS[b]
    return b


def _color(status: str, no_color: bool) -> str:
    if no_color:
        return status
    if status == "OK":
        return f"{_C_GREEN}{status}{_C_RESET}"
    if status == "UPDATE":
        return f"{_C_YELLOW}{status}{_C_RESET}"
    if status == "MISSING":
        return f"{_C_GRAY}{status}{_C_RESET}"
    if status == "BROKEN":
        return f"{_C_RED}{status}{_C_RESET}"
    return status


def _status_cell(status: str, no_color: bool, width: int = 7) -> str:
    colored = _color(status, no_color)
    pad = " " * max(0, width - len(status))
    return f"{colored}{pad}"


def _select_install(config: AgentConfig, root: str | None) -> tuple[str, int]:
    installs = discover_mautic(
        config.discovery_roots,
        config.exclude_path_contains,
        config.supported_mautic_majors,
        config.custom_instances,
    )
    if root:
        for inst in installs:
            if inst.root == root:
                return inst.root, inst.mautic_major or 6
        raise RuntimeError(f"Mautic install not found for root: {root}")
    if not installs:
        raise RuntimeError("No Mautic install found")
    if len(installs) > 1:
        roots = ", ".join(x.root for x in installs)
        raise RuntimeError(f"Multiple installs found, pass --root: {roots}")
    inst = installs[0]
    return inst.root, inst.mautic_major or 6


def _select_install_with_db(config: AgentConfig, root: str | None):
    installs = discover_mautic(
        config.discovery_roots,
        config.exclude_path_contains,
        config.supported_mautic_majors,
        config.custom_instances,
    )
    if root:
        try:
            identity = resolve_agent_identity(config)
        except Exception:
            identity = {}
        host_name = str(identity.get("effective_mcc_host_name") or "").strip()
        local_target = root if Path(root).is_absolute() else canonical_instance_uid(root)
        folded_target = local_target.lower().rstrip(".")
        matches = []
        for inst in installs:
            domains = {
                str(value or "").strip().lower().rstrip(".")
                for value in (getattr(inst, "domains", None) or [])
                if str(value or "").strip()
            }
            if (
                inst.root == local_target
                or instance_uid_matches(local_target, inst.instance_uid, host_name)
                or str(getattr(inst, "name", "") or "").strip().lower().rstrip(".") == folded_target
                or str(getattr(inst, "primary_domain", "") or "").strip().lower().rstrip(".") == folded_target
                or folded_target in domains
            ):
                matches.append(inst)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise RuntimeError(f"Mautic install selector is ambiguous: {local_target}")
        raise RuntimeError(f"Mautic install not found for root: {root}")
    if not installs:
        raise RuntimeError("No Mautic install found")
    if len(installs) > 1:
        roots = ", ".join(x.root for x in installs)
        raise RuntimeError(f"Multiple installs found, pass --root: {roots}")
    return installs[0]


def _dedupe_text(values: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        text = str(raw or "").strip()
        if not text:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _cluster_local_host_name(config: AgentConfig) -> str:
    try:
        idx = int(getattr(config, "cluster_node_index", 0) or 0)
    except Exception:
        idx = 0
    if idx > 0:
        hosts = cluster_route_targets(config, "cache")
        if 0 < idx <= len(hosts):
            text = str(hosts[idx - 1] or "").strip()
            if text:
                return text
    try:
        ident = resolve_agent_identity(config)
    except Exception:
        ident = {}
    for key in (
        "effective_mcc_host_name",
        "configured_host_name",
        "local_hostname",
        "effective_hostname",
    ):
        text = str(ident.get(key) or "").strip() if isinstance(ident, dict) else ""
        if text:
            return text
    return "unknown-host"


def _cluster_plugin_expected_hosts(config: AgentConfig) -> list[str]:
    hosts = list(cluster_route_targets(config, "cache"))
    ref = _cluster_plugin_reference_host(config)
    if ref:
        hosts.insert(0, ref)
    local = _cluster_local_host_name(config)
    if local:
        hosts.append(local)
    return _dedupe_text(hosts)


def _cluster_plugin_reference_host(config: AgentConfig) -> str:
    hosts = cluster_route_targets(config, "cache")
    if hosts:
        return str(hosts[0] or "").strip()
    return _cluster_local_host_name(config)


def _cluster_plugin_required(config: AgentConfig) -> bool:
    return bool(getattr(config, "cluster_id", None)) and len(_cluster_plugin_expected_hosts(config)) > 1


def _cluster_plugin_local_is_reference(config: AgentConfig) -> bool:
    ref = _cluster_plugin_reference_host(config).strip().lower()
    if not ref:
        return True
    local = {x.strip().lower() for x in cluster_local_identity_values(config) if str(x or "").strip()}
    local.add(_cluster_local_host_name(config).strip().lower())
    return ref in local


def _cluster_plugin_host_is_local(config: AgentConfig, host: str) -> bool:
    target = str(host or "").strip().lower()
    if not target:
        return False
    local = {x.strip().lower() for x in cluster_local_identity_values(config) if str(x or "").strip()}
    local.add(_cluster_local_host_name(config).strip().lower())
    return target in local


def _cluster_plugin_sync_key(config: AgentConfig, root: str) -> str:
    cluster_id = str(getattr(config, "cluster_id", "") or "default").strip() or "default"
    root_hash = hashlib.sha256(f"{cluster_id}\0{root}".encode("utf-8")).hexdigest()[:24]
    return f"{_CLUSTER_PLUGIN_SYNC_PREFIX}{root_hash}"


def _cluster_plugin_sync_host(config: AgentConfig) -> str:
    cluster_id = str(getattr(config, "cluster_id", "") or "default").strip() or "default"
    return f"{_CLUSTER_PLUGIN_SYNC_HOST_PREFIX}{cluster_id}"


def _cluster_plugin_row_signature(action: str, selected: list[dict[str, Any]], auto_remove_bundles: list[str]) -> str:
    rows: list[dict[str, str]] = []
    for row in selected:
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else {}
        bundle = str(row.get("bundle", "") or "").strip()
        rows.append(
            {
                "bundle": bundle,
                "install_bundle": str(row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item_dict)).strip(),
                "plugin_uid": str(row.get("plugin_uid", "") or "").strip(),
                "package_uid": str(row.get("package_uid", "") or "").strip(),
                "version": str((item_dict or {}).get("version", "") or row.get("server_version", "") or "").strip(),
                "sha256": str((item_dict or {}).get("sha256", "") or "").strip(),
            }
        )
    payload = {
        "action": str(action or "").strip(),
        "rows": sorted(rows, key=lambda x: (x.get("plugin_uid") or "", x.get("package_uid") or "")),
        "auto_remove": sorted(str(x).strip() for x in auto_remove_bundles if str(x).strip()),
    }
    raw = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _split_sql_statements(sql: str) -> list[str]:
    text = str(sql or "")
    parts: list[str] = []
    start = 0
    quote = ""
    escaped = False
    i = 0
    while i < len(text):
        ch = text[i]
        if quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == quote:
                quote = ""
        elif ch in {"'", '"', "`"}:
            quote = ch
        elif ch == ";":
            parts.append(text[start:i])
            start = i + 1
        i += 1
    parts.append(text[start:])
    return [x for x in parts if str(x or "").strip()]


def _strip_sql_leading_comments(statement: str) -> str:
    text = str(statement or "").lstrip()
    while text:
        if text.startswith("--") or text.startswith("#"):
            nl = text.find("\n")
            if nl < 0:
                return ""
            text = text[nl + 1 :].lstrip()
            continue
        if text.startswith("/*!"):
            end = text.find("*/")
            inner = text[3:end if end >= 0 else len(text)]
            inner = re.sub(r"^\d+\s*", "", inner).lstrip()
            suffix = text[end + 2 :] if end >= 0 else ""
            return f"{inner} {suffix}".lstrip()
        if text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return ""
            text = text[end + 2 :].lstrip()
            continue
        break
    return text


def _cluster_pre_sql_is_dangerous(sql: str) -> bool:
    for statement in _split_sql_statements(sql):
        head = _strip_sql_leading_comments(statement)
        if head and _GALERA_DANGEROUS_SQL_RE.search(head):
            return True
    return False


def _cluster_plugin_mutate(config: AgentConfig, key: str, mutator: Any, *, host_name: str | None = None) -> Any:
    names = mysql_state_table_names(config)
    table = names["runtime_sync"]
    runtime_host = str(host_name or _cluster_plugin_sync_host(config)).strip()
    now_s = int(time.time())
    conn = mysql_state_existing_connection(config)
    try:
        conn.begin()
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO `{table}`(host_name, `key`, payload_json, updated_at)
                VALUES(%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE updated_at=updated_at
                """,
                (runtime_host, key, "{}", now_s),
            )
            cur.execute(
                f"""
                SELECT payload_json
                FROM `{table}`
                WHERE host_name=%s AND `key`=%s
                FOR UPDATE
                """,
                (runtime_host, key),
            )
            row = cur.fetchone() or {}
            try:
                payload = json.loads(str(row.get("payload_json") or "{}")) if isinstance(row, dict) else {}
            except Exception:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            result = mutator(payload)
            payload["updated_at"] = now_s
            cur.execute(
                f"""
                UPDATE `{table}`
                SET payload_json=%s, updated_at=%s
                WHERE host_name=%s AND `key`=%s
                """,
                (json.dumps(payload, ensure_ascii=True, separators=(",", ":")), now_s, runtime_host, key),
            )
        conn.commit()
        return result
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _cluster_plugin_read_payload(config: AgentConfig, key: str, *, host_name: str | None = None) -> dict[str, Any]:
    names = mysql_state_table_names(config)
    table = names["runtime_sync"]
    runtime_host = str(host_name or _cluster_plugin_sync_host(config)).strip()
    conn = mysql_state_existing_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT payload_json FROM `{table}` WHERE host_name=%s AND `key`=%s LIMIT 1",
                (runtime_host, key),
            )
            row = cur.fetchone()
        if not isinstance(row, dict):
            return {}
        try:
            payload = json.loads(str(row.get("payload_json") or "{}"))
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _cluster_plugin_set_phase(
    config: AgentConfig,
    key: str,
    *,
    phase: str,
    local_host: str,
    request_hash: str,
    message: str = "",
    node_status: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    now_s = int(time.time())

    def mutator(payload: dict[str, Any]) -> None:
        payload["phase"] = str(phase)
        payload["request_hash"] = str(request_hash)
        payload["message"] = str(message)[:500]
        if extra:
            payload.update(dict(extra))
        nodes = payload.setdefault("nodes", {})
        if not isinstance(nodes, dict):
            nodes = {}
            payload["nodes"] = nodes
        node = nodes.setdefault(local_host, {})
        if isinstance(node, dict):
            node["last_seen"] = now_s
            if node_status:
                node["status"] = node_status
            if message:
                node["message"] = str(message)[:500]

    _cluster_plugin_mutate(config, key, mutator)


def _cluster_plugin_begin_reference(
    config: AgentConfig,
    key: str,
    *,
    invocation_id: str,
    request_hash: str,
    root: str,
    action: str,
    expected_hosts: list[str],
    reference_host: str,
    local_host: str,
) -> dict[str, Any]:
    now_s = int(time.time())

    def mutator(payload: dict[str, Any]) -> dict[str, Any]:
        phase = str(payload.get("phase", "") or "").strip()
        updated = int(payload.get("updated_at") or 0)
        active = phase in _CLUSTER_PLUGIN_ACTIVE_PHASES and (now_s - updated) <= _CLUSTER_PLUGIN_STALE_SEC
        existing_hash = str(payload.get("request_hash", "") or "")
        if active:
            if existing_hash == request_hash:
                return {
                    "action": "wait",
                    "message": f"cluster plugin operation already active phase={phase}",
                }
            return {
                "action": "busy",
                "message": f"another cluster plugin operation is active phase={phase}",
            }
        payload.clear()
        payload.update(
            {
                "cluster_id": str(getattr(config, "cluster_id", "") or ""),
                "phase": "files",
                "request_hash": request_hash,
                "invocation_id": invocation_id,
                "root": root,
                "action_name": action,
                "reference_host": reference_host,
                "expected_hosts": expected_hosts,
                "created_at": now_s,
                "nodes": {
                    local_host: {
                        "status": "reference_started",
                        "last_seen": now_s,
                    }
                },
            }
        )
        return {"action": "execute", "message": "reference operation started"}

    return _cluster_plugin_mutate(config, key, mutator)


def _repo_base_url(config: AgentConfig) -> str:
    if config.plugins_repo_base_url:
        return config.plugins_repo_base_url.rstrip("/")
    if config.mcc_url:
        return config.mcc_url.rstrip("/")
    raise RuntimeError("plugins.repo_base_url or mcc.url must be configured")


_DNS_OVERRIDE_LOCK = threading.Lock()


def _is_ip_literal(host: str | None) -> bool:
    if not host:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def _url_host(url: str) -> str | None:
    try:
        parsed = urllib.parse.urlparse(url)
    except Exception:
        return None
    return parsed.hostname


def _plugins_fallback_ip(config: AgentConfig) -> str | None:
    local = str(config.plugins_repo_fallback_ip or "").strip()
    if local:
        return local
    if not (config.mcc_url and config.mcc_token):
        return None
    try:
        fetched = fetch_runtime_overrides(config)
        if str(fetched.get("status", "")).strip().lower() != "ok":
            return None
        runtime = fetched.get("runtime_overrides")
        if not isinstance(runtime, dict):
            return None
        remote = str(runtime.get("plugins_repo_fallback_ip", "")).strip()
        return remote or None
    except Exception:
        return None


def _urlopen_with_dns_override(
    req: urllib.request.Request,
    *,
    timeout_sec: int,
    resolve_host: str,
    resolve_ip: str,
):
    orig_getaddrinfo = socket.getaddrinfo
    resolve_host_l = resolve_host.lower()

    def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):  # type: ignore[no-untyped-def]
        h = str(host or "")
        if h.lower() == resolve_host_l:
            h = resolve_ip
        return orig_getaddrinfo(h, port, family, type, proto, flags)

    with _DNS_OVERRIDE_LOCK:
        socket.getaddrinfo = _patched_getaddrinfo
        try:
            return urllib.request.urlopen(req, timeout=timeout_sec)
        finally:
            socket.getaddrinfo = orig_getaddrinfo


def _fetch_json(
    url: str,
    token: str | None,
    *,
    timeout_sec: int = 12,
    fallback_ip: str | None = None,
) -> dict[str, Any]:
    headers = {"Accept": "application/json", "User-Agent": f"mcd-agent/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = mcc_request(url, headers=headers)
    primary_err: Exception | None = None
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = resp.read().decode("utf-8")
        return json.loads(data)
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        primary_err = e

    host = _url_host(url)
    fallback_ip_clean = str(fallback_ip or "").strip()
    if not fallback_ip_clean or not host or _is_ip_literal(host):
        assert primary_err is not None
        raise primary_err

    logging.warning("plugins manifest primary fetch failed (%s), fallback via %s -> %s", primary_err, host, fallback_ip_clean)
    try:
        with _urlopen_with_dns_override(
            req,
            timeout_sec=timeout_sec,
            resolve_host=host,
            resolve_ip=fallback_ip_clean,
        ) as resp:
            data = resp.read().decode("utf-8")
        return json.loads(data)
    except (urllib.error.HTTPError, urllib.error.URLError):
        assert primary_err is not None
        raise primary_err


def _fetch_file(url: str, token: str | None, dst: Path, *, fallback_ip: str | None = None) -> None:
    headers: dict[str, str] = {"User-Agent": f"mcd-agent/{__version__}"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = mcc_request(url, headers=headers)
    primary_err: Exception | None = None
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, dst.open("wb") as f:
            shutil.copyfileobj(resp, f)
        return
    except (urllib.error.HTTPError, urllib.error.URLError) as e:
        primary_err = e

    host = _url_host(url)
    fallback_ip_clean = str(fallback_ip or "").strip()
    if not fallback_ip_clean or not host or _is_ip_literal(host):
        assert primary_err is not None
        raise primary_err

    logging.warning("plugins package primary fetch failed (%s), fallback via %s -> %s", primary_err, host, fallback_ip_clean)
    try:
        with _urlopen_with_dns_override(
            req,
            timeout_sec=120,
            resolve_host=host,
            resolve_ip=fallback_ip_clean,
        ) as resp, dst.open("wb") as f:
            shutil.copyfileobj(resp, f)
    except (urllib.error.HTTPError, urllib.error.URLError):
        assert primary_err is not None
        raise primary_err


def _parse_selection(expr: str, max_index: int) -> list[int]:
    out: set[int] = set()
    parts = [x.strip() for x in expr.split() if x.strip()]
    for part in parts:
        if "-" in part:
            a, b = part.split("-", 1)
            try:
                start = int(a)
                end = int(b)
            except ValueError:
                continue
            if start > end:
                start, end = end, start
            for idx in range(start, end + 1):
                if 1 <= idx <= max_index:
                    out.add(idx)
            continue
        try:
            idx = int(part)
        except ValueError:
            continue
        if 1 <= idx <= max_index:
            out.add(idx)
    return sorted(out)


def _ask(prompt: str) -> str:
    try:
        return input(prompt)
    except EOFError:
        return ""


def _normalize_action(raw: str) -> str | None:
    v = raw.strip().lower()
    if not v:
        return "auto"
    mapping = {
        "a": "auto",
        "auto": "auto",
        "i": "install",
        "install": "install",
        "u": "update",
        "update": "update",
        "r": "reinstall",
        "reinstall": "reinstall",
        "d": "remove",
        "remove": "remove",
        "p": "purge",
        "purge": "purge",
        "x": "exit",
        "q": "exit",
        "exit": "exit",
    }
    return mapping.get(v)


def _installed_plugins_from_dir(
    plugins_dir: Path,
    *,
    config: AgentConfig | None = None,
    state_filename: str = "",
    bundle_names: list[str] | None = None,
) -> dict[str, str]:
    if config is None or bundle_names is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    out: dict[str, str] = {}
    observed = _plugin_status_bundle_rows(_plugin_filesystem_status_external(
        config, plugins_dir=plugins_dir, bundle="", state_filename=state_filename,
    ))
    for name in bundle_names:
        row = observed.get(str(name).strip())
        if row and str(row.get("plugin_status") or row.get("status") or "").strip().lower() not in {"missing", "broken"}:
            out[str(name).strip()] = _plugin_status_version(row)
    return out


def _plugin_interaction_context(
    install_root: str,
    plugins_dir: Path,
    *,
    config: AgentConfig | None = None,
    bundle_names: list[str] | None = None,
    registered_plugins: set[str] | None = None,
) -> dict[str, Any]:
    installed_plugins = _installed_plugins_from_dir(
        plugins_dir,
        config=config,
        state_filename=getattr(config, "plugins_state_filename", "") if config is not None else "",
        bundle_names=bundle_names,
    )
    sender_type = ""
    try:
        from mcd_agent.state_push import _detect_sender_profile

        sender = _detect_sender_profile(
            install_root,
            [{"bundle": bundle, "version": version} for bundle, version in installed_plugins.items()],
        )
        sender_type = str((sender or {}).get("sender_type", "") or "").strip().lower()
    except Exception:
        sender_type = ""
    return {
        "sender_type": sender_type,
        "installed_plugins": installed_plugins,
        "registered_plugins": {
            str(bundle).strip()
            for bundle in (registered_plugins or set())
            if str(bundle).strip()
        },
    }


def _exclusive_counterparts(
    bundle: str,
    item: dict[str, Any] | None = None,
    *,
    context: dict[str, Any] | None = None,
) -> set[str]:
    """
    Returns bundles that are mutually exclusive with `bundle`.
    Supports generic repo metadata plus optional dependency-matrix rules.
    """
    out: set[str] = set()
    bundle_name = str(bundle or "").strip()
    if not bundle_name:
        return out

    direct = _EXCLUSIVE_BUNDLE_PAIRS.get(bundle_name)
    if direct:
        out.add(direct)
    for left, right in _EXCLUSIVE_BUNDLE_PAIRS.items():
        if right == bundle_name:
            out.add(left)
    for group in _EXCLUSIVE_BUNDLE_GROUPS:
        if bundle_name in group:
            out.update(group)

    if isinstance(item, dict):
        if "replaces" in item:
            repl = item.get("replaces")
            if not isinstance(repl, list) or any(
                not isinstance(value, str)
                or not _is_valid_bundle_name(value.strip())
                for value in repl
            ):
                raise RuntimeError("plugin_replaces_contract_invalid")
            normalized_replaces = [value.strip() for value in repl]
            if len(set(normalized_replaces)) != len(normalized_replaces):
                raise RuntimeError("plugin_replaces_contract_duplicate")
            out.update(normalized_replaces)
        rules = item.get("dependency_matrix")
        if rules:
            ctx = context or {}
            out.update(
                selection_conflicts_for_rules(
                    list(rules or []),
                    sender_type=str(ctx.get("sender_type", "") or "").strip(),
                    installed_plugins=dict(ctx.get("installed_plugins") or {}),
                )
            )

    out.discard(bundle_name)
    return out


def _validate_selected_exclusive_conflicts(selected: list[dict[str, Any]], *, context: dict[str, Any] | None = None) -> None:
    selected_set = {str(row.get("bundle", "")).strip() for row in selected if str(row.get("bundle", "")).strip()}
    for row in selected:
        bundle = str(row.get("bundle", "")).strip()
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else None
        conflicts = sorted(selected_set.intersection(_exclusive_counterparts(bundle, item_dict, context=context)))
        if conflicts:
            raise RuntimeError(
                f"exclusive plugins selected together: {bundle} and {', '.join(conflicts)}"
            )


def _auto_remove_conflicting_installed_bundles(
    selected: list[dict[str, Any]],
    plugins_dir: Path,
    *,
    context: dict[str, Any] | None = None,
) -> list[str]:
    """
    Return conflicting bundle keys that must be removed before applying `selected`.
    The selected package's `replaces` list is matched against the factual local
    plugin inventory, not against the current catalog. This is what allows a
    successor to remove an orphaned bundle whose catalog entry was retired,
    while avoiding cleanup calls for a competitor that is not installed.

    The standard MCD remove path is the migration contract: registration rows
    are journaled with settings retained, then the managed bundle is removed.
    A failed cleanup aborts the transaction before the successor download or
    install is attempted and the outer machine contract emits the terminal
    failure receipt.
    """
    selected_set = {str(row.get("bundle", "")).strip() for row in selected if str(row.get("bundle", "")).strip()}
    remove: set[str] = set()
    for row in selected:
        bundle = str(row.get("bundle", "")).strip()
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else None
        installed = set((context or {}).get("installed_plugins", {}) or {})
        registered = set((context or {}).get("registered_plugins", {}) or {})
        for conflict in _exclusive_counterparts(bundle, item_dict, context=context):
            if conflict in selected_set:
                continue
            # In the extracted 1.7 path the external inventory is the only
            # authoritative filesystem observation. Do not reconstruct it from
            # local paths, which would bypass the managed-root boundary.
            if conflict not in installed and conflict not in registered:
                continue
            remove.add(conflict)
    return sorted(remove, key=lambda x: x.lower())


def _protected_plugin_path_names(selected: list[dict[str, Any]]) -> set[str]:
    """
    Bundle variants may share the same runtime `install_bundle`.
    Auto-removal can delete conflicting manifest aliases, but must never delete
    the selected runtime path itself.
    """
    protected: set[str] = set()
    for row in selected:
        selected_bundle = str(row.get("bundle", "")).strip()
        item = row.get("item")
        selected_install_bundle = str(
            row.get("install_bundle")
            or _install_bundle_for_manifest_bundle(
                selected_bundle,
                item if isinstance(item, dict) else None,
            )
        ).strip()
        if selected_bundle:
            protected.add(selected_bundle)
        if selected_install_bundle:
            protected.add(selected_install_bundle)
    return protected


def _configured_plugin_filesystem_operation(
    config: AgentConfig,
    *,
    operation: str,
    runtime: dict[str, Any],
) -> dict[str, Any]:
    """Dispatch one MCC-owned plugin filesystem recipe.

    Every required operation is fail-closed when its MCC binding is absent.
    """
    operation_runtime = dict(runtime)
    try:
        declared_fields = set(external_component_operation_input_fields(
            config,
            identity=_PLUGIN_FILESYSTEM_COMPONENT_IDENTITY,
            operation=operation,
        ))
        if "managed_root" in declared_fields:
            operation_runtime["managed_root"] = _plugin_managed_root_from_config(config)
        if declared_fields.intersection({"owner", "group", "mode"}):
            operation_runtime.update(_plugin_filesystem_attributes_from_config(config))
    except RuntimeError as exc:
        return {"status": "error", "reason": str(exc)}
    code, output = run_configured_external_operation(
        config,
        component="plugin",
        operation=operation,
        profile={},
        operation_input=operation_runtime,
    )
    if code == 2 and output == "custom_operation_binding_not_configured":
        return {"status": "error", "reason": "plugin_filesystem_binding_not_configured"}
    try:
        result = json.loads(output)
    except (TypeError, ValueError):
        return {"status": "error", "reason": output or "plugin_filesystem_receipt_invalid"}
    if not isinstance(result, dict):
        return {"status": "error", "reason": "plugin_filesystem_receipt_invalid"}
    if code != 0:
        # Preserve the typed public result from the generic terminal envelope.
        if (
            result.get("schema") == "mcd-self-hosted-executable-output-v1"
            and result.get("frame_type") == "result"
            and result.get("status") == "failed"
            and isinstance(result.get("result"), dict)
        ):
            nested = dict(result["result"])
            nested["status"] = "error"
            nested.setdefault("reason", result.get("error_code") or "plugin_filesystem_failed")
            return nested
        return {
            "status": "error",
            "reason": str(result.get("reason") or result.get("error_code") or "plugin_filesystem_failed"),
        }
    return result


def _plugin_filesystem_binding_present(config: AgentConfig, operation: str) -> bool:
    """Project a binding only while the complete component is locally valid."""

    status = plugin_filesystem_component_preflight(config, refresh=False)
    return status.get("status") == "ready" and operation in {
        str(row.get("operation") or "").strip()
        for row in status.get("operations", [])
        if isinstance(row, dict)
    }


def plugin_filesystem_component_preflight(
    config: AgentConfig,
    *,
    refresh: bool = True,
    registered_catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return external_component_preflight(
        config,
        identity=_PLUGIN_FILESYSTEM_COMPONENT_IDENTITY,
        refresh=refresh,
        registered_catalog=registered_catalog,
    )


def _require_plugin_filesystem_bindings(
    config: AgentConfig,
) -> None:
    status = plugin_filesystem_component_preflight(config, refresh=True)
    if status.get("status") != "ready":
        reason = str(status.get("reason") or "plugin_filesystem_component_unavailable")
        logging.error(
            "plugin filesystem component unavailable reason=%s",
            reason,
        )
        raise RuntimeError(reason)


def _plugin_managed_root_from_config(config: AgentConfig) -> str:
    """Return the externally supplied managed root without local path resolution."""
    value = getattr(config, "plugins_managed_root", None)
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError("plugin_filesystem_managed_root_invalid")
    candidate = Path(value.strip())
    if not candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise RuntimeError("plugin_filesystem_managed_root_invalid")
    return value.strip()


def _plugin_config_for_install_root(config: AgentConfig, install_root: str) -> AgentConfig:
    """Bind plugin filesystem operations to the selected Mautic project root.

    The interactive and machine entry points select one discovered instance
    before any filesystem observation. A Composer instance may keep the
    application under ``docroot/`` while the stable instance identity and
    root remain the project wrapper. Use that wrapper as the operation's
    containment boundary when no external override was configured.
    """
    configured = getattr(config, "plugins_managed_root", None)
    if isinstance(configured, str) and configured.strip():
        _plugin_managed_root_from_config(config)
        return config
    candidate = Path(str(install_root or "").strip())
    if not candidate.is_absolute() or any(part in {"", ".", ".."} for part in candidate.parts):
        raise RuntimeError("plugin_filesystem_managed_root_invalid")
    try:
        return replace(config, plugins_managed_root=str(candidate))
    except TypeError:
        scoped = copy.copy(config)
        setattr(scoped, "plugins_managed_root", str(candidate))
        return scoped


def _plugin_filesystem_attributes_from_config(config: AgentConfig) -> dict[str, str]:
    """Return externally declared ownership/mode values without local defaults."""
    values = {
        "owner": getattr(config, "plugins_filesystem_owner", None),
        "group": getattr(config, "plugins_filesystem_group", None),
        "mode": getattr(config, "plugins_filesystem_mode", None),
    }
    if any(not isinstance(value, str) or not value.strip() for value in values.values()):
        raise RuntimeError("plugin_filesystem_attributes_invalid")
    if any("\x00" in value or any(char.isspace() for char in value) for value in values.values()):
        raise RuntimeError("plugin_filesystem_attributes_invalid")
    if not re.fullmatch(r"[0-7]{3,4}", values["mode"]):
        raise RuntimeError("plugin_filesystem_attributes_invalid")
    return {key: value.strip() for key, value in values.items()}


def _plugin_cache_paths_from_config(config: AgentConfig) -> list[str]:
    """Return the operator-declared cache paths required by plugin mutations."""
    value = getattr(config, "plugins_cache_relative_paths", None)
    if not isinstance(value, list) or not value:
        raise RuntimeError("plugin_cache_paths_not_configured")
    result: list[str] = []
    for path in value:
        if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
            raise RuntimeError("plugin_cache_paths_not_configured")
        posix = PurePosixPath(path)
        windows = PureWindowsPath(path)
        if (
            posix.is_absolute()
            or windows.is_absolute()
            or bool(windows.drive)
            or posix.as_posix() != path
            or any(part.strip() != part or part in {"", ".", ".."} for part in posix.parts)
        ):
            raise RuntimeError("plugin_cache_paths_not_configured")
        result.append(path)
    return result


def _plugin_filesystem_runtime(
    *,
    plugins_dir: Path,
    bundle: str,
    archive_path: Path | str = "",
    state_filename: str = "",
    state_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the exact non-secret map declared by MCC's plugin binding."""
    return {
        "archive_path": str(archive_path),
        "plugins_root": str(plugins_dir),
        "bundle": str(bundle),
        "state_filename": str(state_filename),
        "state_payload": dict(state_payload or {}),
    }


def _plugin_filesystem_status_external(
    config: AgentConfig,
    *,
    plugins_dir: Path,
    bundle: str,
    state_filename: str,
) -> dict[str, Any]:
    """Read plugin filesystem state through the MCC-owned status binding.

    A configured binding is authoritative: malformed or failed output is a
    terminal error and never falls back to local path walks.
    """
    result = _configured_plugin_filesystem_operation(
        config,
        operation="plugin_filesystem_status",
        runtime={
            "plugins_root": str(plugins_dir),
            "bundle": str(bundle),
            "state_filename": str(state_filename),
        },
    )
    if str(result.get("status") or "").strip().lower() == "error":
        raise RuntimeError(str(result.get("error") or result.get("reason") or "plugin_filesystem_status_failed"))
    if result.get("schema") != _PLUGIN_FILESYSTEM_STATUS_SCHEMA:
        raise RuntimeError("plugin_filesystem_status_schema_invalid")
    status = str(result.get("plugin_status") or result.get("status") or "").strip().lower()
    if status not in {"ok", "missing", "broken", "noop", "observed", "success"}:
        raise RuntimeError("plugin_filesystem_status_result_invalid")
    inventory = not str(bundle).strip()
    required = {"digest", "installed_version", "state"}
    if inventory:
        required.add("bundles")
    else:
        required.update({"has_doctrine_entity_metadata", "has_native_migrations"})
    missing = sorted(name for name in required if name not in result)
    if missing:
        raise RuntimeError("plugin_filesystem_status_fields_missing:" + ",".join(missing))
    digest = result.get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest.lower()):
        raise RuntimeError("plugin_filesystem_status_digest_invalid")
    installed_version = result.get("installed_version", result.get("version", "-"))
    if not isinstance(installed_version, str):
        raise RuntimeError("plugin_filesystem_status_version_invalid")
    normalized = dict(result)
    normalized["schema"] = str(result.get("schema") or _PLUGIN_FILESYSTEM_STATUS_SCHEMA)
    normalized["plugin_status"] = status
    normalized["installed_version"] = installed_version.strip() or "-"
    state = result.get("state", result.get("state_payload"))
    if state is not None and not isinstance(state, dict):
        raise RuntimeError("plugin_filesystem_status_state_invalid")
    if state is not None:
        normalized["state"] = dict(state)
    for field in ("has_doctrine_entity_metadata", "has_native_migrations"):
        if field in result and not isinstance(result[field], bool):
            raise RuntimeError(f"plugin_filesystem_status_{field}_invalid")
    if inventory:
        raw_rows = result.get("bundles")
        if isinstance(raw_rows, dict):
            rows: dict[str, dict[str, Any]] = {}
            for raw_name, raw_row in raw_rows.items():
                name = str(raw_name or "").strip()
                if not _is_valid_bundle_name(name) or not isinstance(raw_row, dict):
                    raise RuntimeError("plugin_filesystem_status_bundle_rows_invalid")
                declared_name = raw_row.get("bundle", name)
                if not isinstance(declared_name, str) or declared_name.strip() != name:
                    raise RuntimeError("plugin_filesystem_status_bundle_name_invalid")
                rows[name] = dict(raw_row)
        elif isinstance(raw_rows, list):
            rows = {}
            seen_names: set[str] = set()
            for raw_row in raw_rows:
                if not isinstance(raw_row, dict):
                    raise RuntimeError("plugin_filesystem_status_bundle_rows_invalid")
                name = raw_row.get("bundle")
                if not isinstance(name, str) or not _is_valid_bundle_name(name):
                    raise RuntimeError("plugin_filesystem_status_bundle_name_invalid")
                normalized_name = name.strip()
                duplicate_key = normalized_name.casefold()
                if duplicate_key in seen_names:
                    raise RuntimeError("plugin_filesystem_status_bundle_duplicate")
                seen_names.add(duplicate_key)
                rows[normalized_name] = dict(raw_row)
        else:
            raise RuntimeError("plugin_filesystem_status_bundle_rows_invalid")
        if any(
            not {"digest", "installed_version", "state", "has_doctrine_entity_metadata", "has_native_migrations"}.issubset(row)
            for row in rows.values()
        ):
            raise RuntimeError("plugin_filesystem_status_bundle_rows_invalid")
        for row in rows.values():
            if not isinstance(row["digest"], str) or not re.fullmatch(r"[0-9a-f]{64}", row["digest"].lower()):
                raise RuntimeError("plugin_filesystem_status_bundle_digest_invalid")
            if not isinstance(row["installed_version"], str) or not isinstance(row["state"], (dict, type(None))):
                raise RuntimeError("plugin_filesystem_status_bundle_fields_invalid")
            for field in ("has_doctrine_entity_metadata", "has_native_migrations"):
                if not isinstance(row[field], bool):
                    raise RuntimeError(f"plugin_filesystem_status_bundle_{field}_invalid")
    return normalized


def _plugin_status_version(result: dict[str, Any] | None) -> str:
    if not isinstance(result, dict):
        return "-"
    return str(result.get("installed_version") or result.get("version") or "-").strip() or "-"


def _plugin_status_bundle_rows(result: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    if not isinstance(result, dict):
        return {}
    raw = result.get("bundles")
    if isinstance(raw, dict):
        return {
            str(name).strip(): dict(value)
            for name, value in raw.items()
            if str(name).strip() and isinstance(value, dict)
        }
    if isinstance(raw, list):
        return {
            str(value.get("bundle") or "").strip(): dict(value)
            for value in raw
            if isinstance(value, dict) and str(value.get("bundle") or "").strip()
        }
    return {}


def _remove_plugin_bundle_path(
    *,
    config: AgentConfig,
    plugins_dir: Path,
    bundle: str,
) -> bool:
    """Remove one bundle through MCC when the external binding is present."""
    result = _configured_plugin_filesystem_operation(
        config,
        operation="plugin_filesystem_cleanup",
        runtime={"plugins_root": str(plugins_dir), "bundle": str(bundle)},
    )
    status = str(result.get("status") or "").strip().lower()
    if status not in {"cleaned", "noop"}:
        raise RuntimeError(str(result.get("error") or result.get("reason") or "plugin_filesystem_cleanup_failed"))
    return status == "cleaned" or bool(result.get("changed_paths"))


def _plugin_alias_relative_path(*, install_root: str, plugins_dir: Path, bundle: str) -> str:
    root = Path(install_root).absolute()
    base = Path(plugins_dir).absolute()
    try:
        relative_root = base.relative_to(root)
    except ValueError as exc:
        raise RuntimeError("plugin_alias_root_outside_instance") from exc
    if not relative_root.parts or any(part in {"", ".", ".."} for part in relative_root.parts):
        raise RuntimeError("plugin_alias_root_invalid")
    name = str(bundle or "").strip()
    if not _is_valid_bundle_name(name):
        raise RuntimeError("plugin_alias_bundle_invalid")
    return PurePosixPath(*relative_root.parts, name).as_posix()


def _remove_plugin_alias_path(
    *,
    config: AgentConfig,
    install_root: str,
    plugins_dir: Path,
    bundle: str,
) -> bool:
    """Remove a manifest alias through the external managed-path binding."""
    result = _configured_plugin_filesystem_operation(
        config,
        operation="plugin_alias_cleanup",
        # Keep the lexical managed path. Resolving a symlink here could turn a
        # harmless alias cleanup request into an out-of-tree deletion request;
        # the MCC recipe must validate the managed root and reject symlinks.
        runtime={"paths": [_plugin_alias_relative_path(
            install_root=install_root,
            plugins_dir=plugins_dir,
            bundle=bundle,
        )]},
    )
    status = str(result.get("status") or "").strip().lower()
    if status not in {"cleaned", "noop"}:
        raise RuntimeError(str(result.get("error") or result.get("reason") or "plugin_alias_cleanup_failed"))
    return status == "cleaned" or bool(result.get("changed_paths"))


def _plugin_cache_reset_external(
    config: AgentConfig,
    *,
    relative_paths: list[str],
) -> dict[str, Any]:
    """Reset only the declared managed cache paths through MCC."""
    result = _configured_plugin_filesystem_operation(
        config,
        operation="plugin_cache_reset",
        runtime={"paths": list(relative_paths)},
    )
    status = str(result.get("status") or "").strip().lower()
    if status not in {"applied", "cleaned", "noop"}:
        raise RuntimeError(str(result.get("error") or result.get("reason") or "plugin_cache_reset_failed"))
    return result


def _plugin_selection_digest(
    root: str,
    bundle_names: list[str],
    *,
    config: AgentConfig | None = None,
) -> dict[str, Any]:
    if config is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    plugins_dir = _resolve_plugins_dir(root, create=False)
    bundles = _dedupe_text([str(x).strip() for x in bundle_names if str(x).strip()])
    h = hashlib.sha256()
    details: dict[str, Any] = {}
    errors: list[str] = []
    for bundle in sorted(bundles, key=lambda x: x.lower()):
        observed = _plugin_filesystem_status_external(
            config, plugins_dir=plugins_dir, bundle=bundle,
            state_filename=getattr(config, "plugins_state_filename", ""),
        )
        digest = str(observed.get("digest") or "").strip().lower()
        if not digest:
            raise RuntimeError("plugin_filesystem_status_digest_missing")
        h.update(f"E\\0{bundle}\\0{digest}\\n".encode("utf-8"))
        details[bundle] = dict(observed.get("details") or {
            "exists": observed.get("plugin_status") not in {"missing", "broken"},
            "files": int(observed.get("files") or 0),
            "dirs": int(observed.get("dirs") or 0),
            "bytes": int(observed.get("bytes") or 0),
        })
        if str(observed.get("plugin_status") or "").strip().lower() == "broken":
            errors.append(f"{bundle}:external_status_broken")
    return {"digest": h.hexdigest(), "bundles": bundles, "details": details,
            "errors": errors[:20], "status": "error" if errors else "ok"}


def _version_key(value: str | None) -> tuple[int | str, ...]:
    text = str(value or "").strip().lstrip("vV")
    if not text or text == "-":
        return ()
    parts: list[int | str] = []
    for token in re.findall(r"\d+|[A-Za-z]+", text.replace("-", ".")):
        parts.append(int(token) if token.isdigit() else token.lower())
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _version_cmp(left: str | None, right: str | None) -> int | None:
    lkey = _version_key(left)
    rkey = _version_key(right)
    if not lkey or not rkey:
        return None
    size = max(len(lkey), len(rkey))
    for idx in range(size):
        lval = lkey[idx] if idx < len(lkey) else 0
        rval = rkey[idx] if idx < len(rkey) else 0
        if type(lval) is not type(rval):
            lval = str(lval)
            rval = str(rval)
        if lval < rval:
            return -1
        if lval > rval:
            return 1
    return 0


def _resolve_plugins_dir(root: str, create: bool = False) -> Path:
    descriptor = descriptor_for_root(root)
    if descriptor is not None:
        required = "plugin-write" if create else "plugin-read"
        if not descriptor.has_capability(required):
            raise RuntimeError(f"runtime descriptor does not allow {required}")
    candidates = plugin_dir_candidates(root)
    if not candidates:
        raise RuntimeError(
            "plugin files are not writable for this runtime; declare a trusted plugin-write path"
        )
    for p in candidates:
        if p.exists() and p.is_dir():
            return p
    if create:
        candidates[0].mkdir(parents=True, exist_ok=True)
    return candidates[0]


def _registered_plugin_bundles(install) -> set[str] | None:
    if not getattr(install, "db", None):
        return None
    try:
        rows = MauticDB(install.db).fetch_rows(
            "SELECT bundle FROM {prefix}plugins WHERE is_missing = 0",
            limit=5000,
        )
    except Exception as exc:
        logging.warning("[%s] plugin registration lookup failed: %s", install.root, exc)
        return None
    return {
        str(row.get("bundle") or "").strip()
        for row in rows
        if str(row.get("bundle") or "").strip()
    }


def _registration_aware_status(
    status: str,
    reason: str,
    install_bundle: str,
    registered_bundles: set[str] | None,
) -> tuple[str, str]:
    if status == "OK" and registered_bundles is not None and install_bundle not in registered_bundles:
        return "BROKEN", "files installed but Mautic registration is missing"
    return status, reason


def _assert_plugin_bundles_registered(install, bundles: set[str]) -> None:
    expected = {str(bundle or "").strip() for bundle in bundles if str(bundle or "").strip()}
    if not expected or not getattr(install, "db", None):
        return
    registered = _registered_plugin_bundles(install)
    if registered is None:
        raise RuntimeError("unable to verify Mautic plugin registration")
    missing = sorted(expected - registered)
    if missing:
        raise RuntimeError(
            "Mautic plugin registration incomplete after plugin install: " + ", ".join(missing)
        )


def _ensure_plugin_reload_runtime_packages(config: AgentConfig, install) -> bool:
    if int(getattr(install, "mautic_major", 0) or 0) != 7:
        return False
    return ensure_composer_runtime_packages(
        config=config,
        root=install.root,
        console_path=install.console_path,
        packages=_MAUTIC7_PLUGIN_RUNTIME_PACKAGES,
        reason="mautic7-plugin-registration",
        no_scripts=True,
    )


def _build_plugin_rows(
    *,
    config: AgentConfig,
    install,
    publication: PreparedPluginPublication | None = None,
) -> tuple[str, str | None, str, list[dict[str, Any]]]:
    install_root = install.root
    major = install.mautic_major or 6
    if publication is None:
        base = _repo_base_url(config)
        manifest_url = base + config.plugins_manifest_path_template.format(major=major)
        fallback_ip = _plugins_fallback_ip(config)
        logging.info("plugins manifest: %s", manifest_url)
        if fallback_ip:
            logging.info("plugins manifest fallback_ip: %s", fallback_ip)
        manifest = _fetch_json(
            manifest_url,
            config.mcc_token,
            timeout_sec=12,
            fallback_ip=fallback_ip,
        )
    else:
        manifest_url, manifest, fallback_ip = publication.manifest_url, publication.manifest, None
    manifest_sha256 = hashlib.sha256(
        json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    version_evidence = read_mautic_version_evidence_read_only(install_root)
    exact_mautic_version = (
        str(version_evidence.get("version") or "").strip() or None
        if version_evidence.get("source") == "static_metadata"
        else None
    )

    plugins = manifest.get("plugins", [])
    if not isinstance(plugins, list) or not plugins:
        return manifest_url, fallback_ip, install_root, []

    plugins_dir = _resolve_plugins_dir(install_root, create=False)
    external_inventory = _plugin_filesystem_status_external(
        config,
        plugins_dir=plugins_dir,
        bundle="",
        state_filename=config.plugins_state_filename,
    )
    external_bundle_rows = _plugin_status_bundle_rows(external_inventory)

    manifest_by_bundle: dict[str, dict[str, Any]] = {}
    for item in plugins:
        if not isinstance(item, dict):
            continue
        bundle = str(item.get("bundle", "")).strip()
        if bundle and _is_valid_bundle_name(bundle):
            manifest_by_bundle[bundle] = item

    local_bundles = (
        {name for name, row in external_bundle_rows.items()
         if str(row.get("plugin_status") or row.get("status") or "").strip().lower() not in {"missing", "broken"}}
        if external_inventory is not None
        else set()
    )
    all_bundles = sorted(set(local_bundles) | set(manifest_by_bundle.keys()), key=lambda x: x.lower())
    registered_bundles = _registered_plugin_bundles(install)
    interaction_context = _plugin_interaction_context(
        install_root,
        plugins_dir,
        config=config,
        bundle_names=all_bundles,
        registered_plugins=registered_bundles,
    )

    rows: list[dict[str, Any]] = []
    selectable_idx = 1
    for bundle in all_bundles:
        item = manifest_by_bundle.get(bundle)
        pdir = plugins_dir / bundle
        installed_version = (
            _plugin_status_version(external_bundle_rows.get(bundle))
            if external_inventory is not None
            else "-"
        )
        if item is None:
            rows.append(
                {
                    "idx": selectable_idx,
                    "plugin_uid": "",
                    "package_uid": "",
                    "bundle": bundle,
                    "display_name": bundle,
                    "install_bundle": bundle,
                    "status": "-",
                    "reason": "local only (not in server manifest)",
                    "installed_version": installed_version,
                    "server_version": "-",
                    "package": "-",
                    "item": None,
                    "selectable": False,
                    "exclusive_with": [],
                    "catalog_sha256": manifest_sha256,
                }
            )
            selectable_idx += 1
            continue

        install_bundle = _install_bundle_for_manifest_bundle(bundle, item)
        status, reason, installed_version = _plugin_status(
            plugins_dir,
            item,
            config.plugins_state_filename,
            install_bundle=install_bundle,
            config=config,
        )
        status, reason = _registration_aware_status(
            status,
            reason,
            install_bundle,
            registered_bundles,
        )
        exclusive_with = sorted(_exclusive_counterparts(bundle, item, context=interaction_context))
        rows.append(
            {
                "idx": selectable_idx,
                "plugin_uid": _canonical_plugin_uid(item, bundle),
                "package_uid": _canonical_package_uid(item, bundle),
                "bundle": bundle,
                "display_name": str(item.get("display_name", "")).strip() or bundle,
                "install_bundle": install_bundle,
                "status": status,
                "reason": reason,
                "installed_version": installed_version,
                "server_version": str(item.get("version", "")).strip() or "-",
                "package": str(item.get("package", "")).strip(),
                "item": item,
                "selectable": True,
                "mautic_compatible": True,
                "mautic_compatibility_reason": "mcc_manifest_filtered",
                "mautic_version": exact_mautic_version or f"{major}.x",
                "exclusive_with": exclusive_with,
                "catalog_sha256": manifest_sha256,
            }
        )
        selectable_idx += 1

    return manifest_url, fallback_ip, install_root, rows


def _has_php_file_fast(root: Path, limit_files: int = 50000) -> bool:
    seen = 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        # Skip hidden dirs to avoid accidental deep scans.
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        for fn in filenames:
            seen += 1
            if fn.endswith(".php"):
                return True
            if seen >= limit_files:
                return True
    return False


def _plugin_status(
    plugins_dir: Path,
    plugin: dict[str, Any],
    state_filename: str,
    *,
    install_bundle: str | None = None,
    config: AgentConfig | None = None,
) -> tuple[str, str, str]:
    bundle = str(plugin.get("bundle", "")).strip()
    install_name = str(install_bundle or "").strip() or bundle
    if config is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    external = _plugin_filesystem_status_external(
        config, plugins_dir=plugins_dir, bundle=install_name, state_filename=state_filename,
    )
    if external is not None:
        installed_version = _plugin_status_version(external)
        external_status = str(external.get("plugin_status") or "").strip().lower()
        if external_status == "missing":
            return "MISSING", str(external.get("reason") or "not installed"), installed_version
        if external_status == "broken":
            return "BROKEN", str(external.get("reason") or "external filesystem status is broken"), installed_version
        if external_status not in {"ok", "noop", "observed", "success"}:
            raise RuntimeError("plugin_filesystem_status_result_invalid")
        expected_version = str(plugin.get("version", "")).strip() or "-"
        expected_sha = str(plugin.get("sha256", "")).strip()
        state = external.get("state")
        # Several catalog projections may intentionally share one runtime
        # install directory (for example managed/upstream or dev/stable).  The
        # external filesystem observer therefore sees the same path for every
        # projection.  Bind that path back to the projection recorded by the
        # successful MCD apply so catalog/status consumers do not report every
        # competing projection as installed.
        if isinstance(state, dict):
            recorded_bundle = str(state.get("bundle", "") or "").strip()
            if recorded_bundle and recorded_bundle != bundle:
                if recorded_bundle in _exclusive_counterparts(bundle, plugin):
                    return "MISSING", f"counterpart installed={recorded_bundle}", "-"
        if installed_version == expected_version:
            if state is None or not expected_sha or str(state.get("sha256", "")).strip() == expected_sha:
                return "OK", str(external.get("reason") or "version match"), installed_version
            return "OK", "version match", installed_version
        cmp_val = _version_cmp(installed_version, expected_version)
        if cmp_val is not None and cmp_val > 0:
            return "OK", f"installed newer than server={expected_version}", installed_version
        return "UPDATE", f"installed={installed_version}", installed_version
    raise RuntimeError("plugin_filesystem_status_external_result_required")



def _install_or_replace_plugin(
    *,
    config: AgentConfig,
    root: str,
    bundle: str,
    package_url: str,
    token: str | None,
    fallback_ip: str | None,
    state_filename: str,
    state_payload: dict[str, Any],
    prepared_archive: Path | None = None,
) -> None:
    with tempfile.TemporaryDirectory(prefix=f"mcd-plugin-{bundle}-") as td:
        if prepared_archive is None:
            archive_path = Path(td) / package_url.rsplit("/", 1)[-1]
            _fetch_file(package_url, token, archive_path, fallback_ip=fallback_ip)
        else:
            archive_path = prepared_archive
        expected = str(state_payload.get("sha256") or "")
        if expected:
            with archive_path.open("rb") as archive:
                actual = hashlib.sha256()
                for chunk in iter(lambda: archive.read(1024 * 1024), b""):
                    actual.update(chunk)
            if actual.hexdigest() != expected:
                raise RuntimeError("plugin_archive_digest_mismatch")

        plugins_dir = _resolve_plugins_dir(root, create=False)
        external = _configured_plugin_filesystem_operation(
            config,
            operation="plugin_filesystem_apply",
            runtime=_plugin_filesystem_runtime(
                plugins_dir=plugins_dir,
                bundle=bundle,
                archive_path=archive_path,
                state_filename=state_filename,
                state_payload=state_payload,
            ),
        )
        status = str(external.get("status") or "").strip().lower()
        if status not in {"applied", "noop"}:
            raise RuntimeError(str(external.get("error") or external.get("reason") or "plugin_filesystem_apply_failed"))


def _run_plugin_template(config: AgentConfig, install, template: str) -> tuple[int, str]:
    command_env: dict[str, str] | None = None
    if str(template).strip().split(" ", 1)[0] in {"mautic:plugin:install", "mautic:plugins:install", "mautic:plugins:reload"}:
        db_config = getattr(install, "db", None)
        if isinstance(db_config, dict):
            table_prefix = str(db_config.get("table_prefix", "") or "")
        else:
            table_prefix = str(getattr(db_config, "table_prefix", "") or "")
        command_env = {"MAUTIC_TABLE_PREFIX": table_prefix}
    return execute_mautic_command_template(
        php_bin=config.php_bin,
        run_as_user=config.mautic_run_as_user,
        root=install.root,
        template=template,
        timeout_sec=config.command_timeout_sec,
        command_env=command_env,
    )


def _reset_plugin_prod_cache(install, config: AgentConfig | None = None) -> dict[str, Any]:
    root = Path(install.root).resolve()
    resolved_config = config or getattr(install, "config", None) or getattr(install, "agent_config", None)
    cache_relative = _plugin_cache_paths_from_config(resolved_config)
    external = _plugin_cache_reset_external(resolved_config, relative_paths=list(cache_relative))
    if external is not None:
        if str(external.get("status") or "").strip().lower() == "error":
            raise RuntimeError(str(external.get("reason") or "plugin_cache_reset_failed"))
        evidence = {
            "schema": _PLUGIN_CACHE_RESET_SCHEMA,
            "operation": "plugin_cache_reset",
            "root": str(root),
            "status": "success",
            "reset_paths": list(external.get("reset_paths") or external.get("changed_paths") or []),
            "cleanup_pending_paths": list(external.get("cleanup_pending_paths") or []),
            "mode": external.get("mode"),
            "external": True,
        }
        print("MCD_PLUGIN_CACHE_RESET_EVIDENCE=" + json.dumps(evidence, ensure_ascii=True, sort_keys=True, separators=(",", ":")))
        return evidence
    raise RuntimeError("plugin_cache_reset_binding_not_configured")


def _plugin_apply_selection(selected: list[dict[str, Any]]) -> list[dict[str, str]]:
    result: list[dict[str, str]] = []
    for row in selected:
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else {}
        bundle = str(row.get("bundle", "") or "").strip()
        result.append(
            {
                "plugin_uid": str(row.get("plugin_uid", "") or "").strip(),
                "package_uid": str(row.get("package_uid", "") or "").strip(),
                "bundle": bundle,
                "install_bundle": str(
                    row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item_dict)
                ).strip(),
                "expected_version": str(item_dict.get("version", "") or "").strip(),
            }
        )
    return result


def _emit_plugin_apply_result(
    *,
    operation_id: str,
    install_root: str,
    action: str,
    selected: list[dict[str, Any]],
    event: str,
    files_applied: bool,
    post_step_status: str,
    cache_inventory_confirmed: bool,
    overall_status: str,
    rc: int | None,
    container_bootstrap_verified: bool = False,
    inventory: list[dict[str, Any]] | None = None,
    inventory_sync: dict[str, Any] | None = None,
    error: str = "",
    catalog_sha256: str = "",
) -> dict[str, Any]:
    payload = {
        "schema": _PLUGIN_APPLY_RESULT_SCHEMA,
        "operation": "plugin_apply",
        "operation_id": operation_id,
        "root": str(Path(install_root).resolve()),
        "action": action,
        "event": event,
        "terminal": event == "completed",
        "selected": _plugin_apply_selection(selected),
        "files_applied": files_applied,
        "post_step_status": post_step_status,
        "cache_inventory_confirmed": cache_inventory_confirmed,
        "container_bootstrap_verified": bool(container_bootstrap_verified),
        "overall_status": overall_status,
        "rc": rc,
        "inventory": list(inventory or []),
        "error": error,
    }
    catalog_digests = {
        str(row.get("catalog_sha256") or "").strip().lower()
        for row in selected
        if str(row.get("catalog_sha256") or "").strip()
    }
    explicit_catalog_sha256 = str(catalog_sha256 or "").strip().lower()
    if explicit_catalog_sha256:
        payload["catalog_sha256"] = explicit_catalog_sha256
    elif len(catalog_digests) == 1:
        payload["catalog_sha256"] = next(iter(catalog_digests))
    if isinstance(inventory_sync, dict):
        payload["inventory_sync_status"] = str(inventory_sync.get("inventory_sync_status") or inventory_sync.get("status") or "error")
        payload["inventory_sync"] = dict(inventory_sync)
    print(
        "MCD_PLUGIN_APPLY_RESULT="
        + json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
        flush=True,
    )
    return payload


def _sync_plugin_inventory_before_terminal(
    config: AgentConfig,
    install,
    *,
    operation_id: str,
    action: str,
) -> dict[str, Any]:
    from mcd_agent.state_push import sync_plugin_inventory_after_operation

    return sync_plugin_inventory_after_operation(
        config,
        install,
        operation_id=operation_id,
        action=action,
    )


def _plugin_files_applied_observed(
    install_root: str,
    action: str,
    selected: list[dict[str, Any]],
    *,
    config: AgentConfig | None = None,
) -> bool:
    if config is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    plugins_dir = _resolve_plugins_dir(install_root, create=False)
    for row in selected:
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else {}
        bundle = str(row.get("bundle", "") or "").strip()
        install_bundle = str(
            row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item_dict)
        ).strip()
        observed = _plugin_filesystem_status_external(
            config, plugins_dir=plugins_dir, bundle=install_bundle,
            state_filename=getattr(config, "plugins_state_filename", ""),
        )
        if action in {"remove", "purge"}:
            if observed is not None:
                if str(observed.get("plugin_status") or "").strip().lower() == "missing":
                    return True
                continue
            continue
        expected_version = str(item_dict.get("version", "") or "").strip()
        if observed is not None:
            if expected_version and _plugin_status_version(observed) == expected_version:
                return True
            continue
        if expected_version and _plugin_status_version(observed) == expected_version:
            return True
    return False


def _confirm_plugin_apply_inventory(
    *,
    config: AgentConfig,
    install_root: str,
    action: str,
    selected: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    plugins_dir = _resolve_plugins_dir(install_root, create=False)
    inventory: list[dict[str, Any]] = []
    failures: list[str] = []
    for row in selected:
        item = row.get("item")
        if not isinstance(item, dict):
            bundle = str(row.get("bundle", "") or "").strip()
            inventory.append(
                {
                    "bundle": bundle,
                    "install_bundle": str(row.get("install_bundle") or bundle).strip(),
                    "expected_version": "",
                    "installed_version": "-",
                    "status": "INVALID",
                    "confirmed": False,
                    "reason": "selected manifest item missing",
                }
            )
            failures.append(f"{bundle}:INVALID:selected manifest item missing")
            continue
        bundle = str(row.get("bundle", "") or "").strip()
        install_bundle = str(
            row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item)
        ).strip()
        if action in {"remove", "purge"}:
            observed = _plugin_filesystem_status_external(
                config,
                plugins_dir=plugins_dir,
                bundle=install_bundle,
                    state_filename=getattr(config, "plugins_state_filename", ""),
            )
            if observed is not None:
                confirmed = str(observed.get("plugin_status") or "").strip().lower() == "missing"
                status = "MISSING" if confirmed else "PRESENT"
                installed_version = _plugin_status_version(observed)
                reason = str(observed.get("reason") or ("removed" if confirmed else "plugin path remains"))
            else:
                raise RuntimeError("plugin_filesystem_status_external_result_required")
        else:
            status, reason, installed_version = _plugin_status(
                plugins_dir,
                item,
                config.plugins_state_filename,
                install_bundle=install_bundle,
                config=config,
            )
            expected_version = str(item.get("version", "") or "").strip()
            confirmed = bool(expected_version) and installed_version == expected_version
            if not confirmed:
                reason = f"target version mismatch expected={expected_version or '-'} installed={installed_version}"
        inventory.append(
            {
                "bundle": bundle,
                "install_bundle": install_bundle,
                "expected_version": str(item.get("version", "") or "").strip(),
                "installed_version": installed_version,
                "status": status,
                "confirmed": confirmed,
                "reason": reason,
            }
        )
        if not confirmed:
            failures.append(f"{bundle}:{status}:{reason}")
    if failures:
        raise RuntimeError("plugin cache inventory confirmation failed: " + ", ".join(failures))
    return inventory


def _run_plugin_cache_clear(config: AgentConfig, install) -> None:
    _reset_plugin_prod_cache(install, config)
    rc, out = _run_plugin_template(config, install, "cache:clear")
    if rc != 0:
        raise RuntimeError(f"cache:clear failed: {out}")


def _run_plugin_cache_warmup(config: AgentConfig, install) -> dict[str, Any]:
    rc, out = _run_plugin_template(config, install, "cache:warmup")
    if rc != 0:
        raise RuntimeError(f"plugin container bootstrap verification failed: {out}")
    return {
        "schema": _PLUGIN_CONTAINER_BOOTSTRAP_SCHEMA,
        "status": "verified",
        "command": "cache:warmup",
        "output_sha256": hashlib.sha256(str(out or "").encode("utf-8")).hexdigest(),
    }


def _run_plugin_install_reload(config: AgentConfig, install, expected_bundles: set[str] | None = None) -> None:
    from mcd_agent.mautic_patch_runtime import run as run_catalog
    preflight = run_catalog(config, install, phase="before_plugin_reload", trigger="daemon_reconcile")
    if preflight.get("status") == "error":
        reason = str(preflight.get("reason") or "catalog_preflight_failed")
        raise RuntimeError("Catalog plugin reload preflight failed: " + reason)
    rc, out = _run_plugin_template(config, install, "mautic:plugin:install")
    if rc == 0:
        return
    if int(getattr(install, "mautic_major", 0) or 0) == 6 and "there is no active transaction" in str(out).lower():
        rc, out = _run_plugin_template(config, install, "mautic:plugin:install")
        if rc == 0:
            return
        raise RuntimeError("mautic:plugin:install failed after Mautic 6 transaction retry: " + str(out))
    signature = str(out).lower()
    if "pluginupdateevent" in signature and "metadata" in signature and "must be of type array" in signature and "null given" in signature:
        if int(getattr(install, "mautic_major", 0) or 0) == 6 and getattr(config, "mautic6_core_patch_policy", "required") != "required":
            raise RuntimeError("Catalog runtime repair is disabled by local policy")
        repair = run_catalog(config, install, phase="legacy_runtime_plugin_repair", trigger="plugin_reload_failure")
        if repair.get("status") == "success" and repair.get("selected"):
            rc, out = _run_plugin_template(config, install, "mautic:plugin:install")
            if rc == 0:
                return
    raise RuntimeError("mautic:plugin:install failed: " + str(out))


def _run_post_steps(config: AgentConfig, install, expected_bundles: set[str] | None = None) -> dict[str, Any]:
    if config.plugins_post_cache_clear:
        _run_plugin_cache_clear(config, install)
    else:
        _reset_plugin_prod_cache(install, config)
    if config.plugins_post_install:
        _run_plugin_install_reload(config, install, expected_bundles=expected_bundles)
        _assert_plugin_bundles_registered(install, set(expected_bundles or set()))
        if install.db and plugin_registration.restore(MauticDB(install.db), set(expected_bundles or set()), allow_schema_creation=not bool(getattr(config, "cluster_id", None))):
            logging.info("[%s] restored plugin registration rows after native reload", install.root)
        # The bundle and its constructor graph changed.  Rebuild the generated
        # Symfony container after native registration even when registration
        # rows were already present; otherwise a stale AppKernel container can
        # still call an updated plugin constructor with the old argument list.
        _run_plugin_cache_clear(config, install)
    bootstrap = _run_plugin_cache_warmup(config, install)
    return {"container_bootstrap_verified": bool(bootstrap.get("status") == "verified"), "bootstrap": bootstrap}


def _run_manifest_sql_fixes(config: AgentConfig, install, selected_rows: list[dict[str, Any]]) -> None:
    if not install.db:
        return
    db: MauticDB | None = None
    cluster_mode = bool(getattr(config, "cluster_id", None))
    for row in selected_rows:
        item = row.get("item")
        if not isinstance(item, dict):
            continue
        pre_sql = item.get("pre_sql")
        if not isinstance(pre_sql, list):
            continue
        bundle = str(row.get("bundle", "")).strip() or "plugin"
        for raw in pre_sql:
            sql = str(raw).strip()
            if not sql:
                continue
            if cluster_mode and _cluster_pre_sql_is_dangerous(sql):
                raise RuntimeError(f"pre_sql blocked in cluster mode for {bundle}: dangerous statement")
            try:
                if db is None:
                    db = MauticDB(install.db)
                affected = db.execute_sql_template(sql)
                logging.info("[%s] pre_sql %s affected=%s", install.root, bundle, affected)
            except Exception as e:
                raise RuntimeError(f"pre_sql failed for {bundle}: {e}") from e


def _cleanup_conflicting_plugin_rows(
    install,
    selected_rows: list[dict[str, Any]],
    *,
    context: dict[str, Any] | None = None,
    extra_conflicts: list[str] | None = None,
    allow_schema_creation: bool = True,
) -> None:
    if not install.db:
        return
    selected_set = set(_selected_install_bundles(selected_rows))
    conflicts: set[str] = set()
    for row in selected_rows:
        bundle = str(row.get("bundle", "")).strip()
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else None
        for other in _exclusive_counterparts(bundle, item_dict, context=context):
            if other and other not in selected_set:
                conflicts.add(other)
    for other in extra_conflicts or []:
        name = str(other or "").strip()
        if name and name not in selected_set:
            conflicts.add(name)
    if not conflicts:
        return
    affected = plugin_registration.unregister(MauticDB(install.db), sorted(conflicts), allow_schema_creation=allow_schema_creation)
    logging.info("[%s] plugin registrations removed=%s; settings retained; bundles=%s", install.root, affected, ",".join(sorted(conflicts)))


def _apply_hostnet_mautic4_tx_patch(install, selected_rows: list[dict[str, Any]]) -> bool:
    """Disabled: compatibility payloads must be declared by the owner catalog."""
    return False


def _apply_plugin_config_metadata_patch(install, selected_rows: list[dict[str, Any]]) -> bool:
    """Disabled: compatibility payloads must be declared by the owner catalog."""
    return False


def _selected_metadataless_native_migration_bundles(
    install,
    selected_rows: list[dict[str, Any]],
    *,
    config: AgentConfig | None = None,
) -> set[str]:
    if int(getattr(install, "mautic_major", 0) or 0) != 6:
        return set()
    if config is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    plugins_dir = _resolve_plugins_dir(install.root, create=False)
    out: set[str] = set()
    for bundle in _selected_install_bundles(selected_rows):
        observed = _plugin_filesystem_status_external(config, plugins_dir=plugins_dir, bundle=bundle, state_filename=getattr(config, "plugins_state_filename", ""))
        if (str(observed.get("plugin_status") or "").strip().lower() not in {"missing", "broken"}
                and not bool(observed.get("has_doctrine_entity_metadata"))
                and bool(observed.get("has_native_migrations"))):
            out.add(bundle)
    return out


@contextmanager
def _temporary_m6_native_migration_reload_compatibility(install, expected_bundles: set[str]):
    raise RuntimeError("Temporary core mutation is retired; use an immutable catalog plan")
    yield


def _prealign_metadataless_plugin_versions(
    install,
    selected_rows: list[dict[str, Any]],
    *,
    config: AgentConfig | None = None,
) -> bool:
    if config is None:
        raise RuntimeError("plugin_filesystem_status_binding_required")
    if int(getattr(install, "mautic_major", 0) or 0) != 6:
        return False
    if not getattr(install, "db", None):
        return False

    plugins_dir = _resolve_plugins_dir(install.root, create=False)

    preserve_versions = _selected_metadataless_native_migration_bundles(
        install,
        selected_rows,
        config=config,
    )
    changed_any = False
    db: MauticDB | None = None
    bundle_paths = [
        (bundle, plugins_dir / bundle / "Config" / "config.php")
        for bundle in _selected_install_bundles(selected_rows)
    ]
    for bundle, _config_path in bundle_paths:
        if not _is_valid_bundle_name(bundle):
            continue
        plugin_dir = plugins_dir / bundle
        observed = _plugin_filesystem_status_external(
            config, plugins_dir=plugins_dir, bundle=bundle,
            state_filename=getattr(config, "plugins_state_filename", ""),
        )
        if observed is not None:
            if str(observed.get("plugin_status") or "").strip().lower() in {"missing", "broken"}:
                continue
            if bool(observed.get("has_doctrine_entity_metadata")):
                continue
        if bundle in preserve_versions:
            logging.info(
                "[%s] preserving plugin DB version for native migration reload: %s",
                install.root,
                bundle,
            )
            continue
        version = _plugin_status_version(observed)
        if not version or version == "-":
            continue
        try:
            if db is None:
                db = MauticDB(install.db)
            affected = db.align_plugin_version(bundle, version)
        except Exception as e:
            logging.warning("[%s] plugin version prealign failed for %s: %s", install.root, bundle, e)
            continue
        if int(affected or 0) > 0:
            changed_any = True
            logging.info(
                "[%s] plugin version prealigned for metadata-less Mautic 6 reload: %s=%s affected=%s",
                install.root,
                bundle,
                version,
                affected,
            )
    return changed_any


def _selected_install_bundles(selected: list[dict[str, Any]]) -> list[str]:
    out: list[str] = []
    for row in selected:
        bundle = str(row.get("bundle", "") or "").strip()
        item = row.get("item")
        item_dict = item if isinstance(item, dict) else None
        install_bundle = str(row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item_dict)).strip()
        if install_bundle:
            out.append(install_bundle)
        if bundle and bundle != install_bundle:
            out.append(bundle)
    return _dedupe_text(out)


def _filter_auto_update_policy(
    config: AgentConfig,
    install,
    selected: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    settings = getattr(config, "plugin_auto_update_instance_settings", {})
    instance_uid = canonical_instance_uid(str(getattr(install, "instance_uid", "") or ""))
    allowed: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for row in selected:
        plugin_uid = str(row.get("plugin_uid") or "").strip().lower()
        package_uid = str(row.get("package_uid") or "").strip().lower()
        if plugin_uid and package_uid and read_plugin_auto_update_policy(
            settings,
            instance_uid=instance_uid,
            plugin_uid=plugin_uid,
            package_uid=package_uid,
        ):
            skipped.append(row)
        else:
            allowed.append(row)
    return allowed, skipped


def _cluster_sync_bundle_names(
    selected: list[dict[str, Any]],
    *,
    action: str,
    auto_remove_bundles: list[str],
    rows_by_bundle: dict[str, dict[str, Any]],
) -> list[str]:
    names = list(_selected_install_bundles(selected))
    for conflict_bundle in auto_remove_bundles:
        conflict_row = rows_by_bundle.get(conflict_bundle)
        conflict_item = conflict_row.get("item") if isinstance(conflict_row, dict) else None
        conflict_install = str(
            (conflict_row or {}).get("install_bundle")
            or _install_bundle_for_manifest_bundle(conflict_bundle, conflict_item if isinstance(conflict_item, dict) else None)
        ).strip() or conflict_bundle
        names.extend([conflict_bundle, conflict_install])
    if action in {"remove", "purge"}:
        names.extend(_selected_install_bundles(selected))
    return _dedupe_text(names)


def _apply_plugin_file_changes_impl(
    *,
    config: AgentConfig,
    install,
    install_root: str,
    manifest_dir: str,
    fallback_ip: str | None,
    action: str,
    selected: list[dict[str, Any]],
    auto_remove_bundles: list[str],
    rows_by_bundle: dict[str, dict[str, Any]],
    run_post_steps: bool,
    operation_id: str,
) -> bool:
    plugins_dir = _resolve_plugins_dir(install_root, create=False)
    changed = False
    if action in {"remove", "purge"} and install.db:
        names = sorted(_protected_plugin_path_names(selected))
        changed = bool(plugin_registration.unregister(MauticDB(install.db), names, purge=action == "purge", allow_schema_creation=not bool(getattr(config, "cluster_id", None))))
    elif action not in {"remove", "purge"} and selected:
        _cleanup_conflicting_plugin_rows(
            install, selected, context=_plugin_interaction_context(
                install_root,
                plugins_dir,
                config=config,
                bundle_names=_cluster_sync_bundle_names(
                    selected,
                    action="install",
                    auto_remove_bundles=auto_remove_bundles,
                    rows_by_bundle=rows_by_bundle,
                ),
                registered_plugins=_registered_plugin_bundles(install),
            ),
            extra_conflicts=auto_remove_bundles,
            allow_schema_creation=not bool(getattr(config, "cluster_id", None)),
        )
    protected_install_paths = _protected_plugin_path_names(selected) if action not in {"remove", "purge"} else set()
    if action not in {"remove", "purge"} and auto_remove_bundles:
        for conflict_bundle in auto_remove_bundles:
            conflict_row = rows_by_bundle.get(conflict_bundle)
            conflict_item = conflict_row.get("item") if isinstance(conflict_row, dict) else None
            conflict_install = str(
                (conflict_row or {}).get("install_bundle")
                or _install_bundle_for_manifest_bundle(conflict_bundle, conflict_item if isinstance(conflict_item, dict) else None)
            ).strip() or conflict_bundle
            removed_paths: list[str] = []
            for name in sorted({conflict_bundle, conflict_install}):
                if name in protected_install_paths:
                    logging.info(
                        "[%s] skip auto-removing protected plugin path=%s selected=%s conflict=%s",
                        install_root,
                        name,
                        ",".join(sorted(protected_install_paths)),
                        conflict_bundle,
                    )
                    continue
                if _remove_plugin_bundle_path(
                    config=config,
                    plugins_dir=_resolve_plugins_dir(install_root, create=False),
                    bundle=name,
                ):
                    removed_paths.append(name)
            if removed_paths:
                changed = True
                logging.info(
                    "[%s] plugin %s auto-removed due to mutually exclusive selection (paths=%s)",
                    install_root,
                    conflict_bundle,
                    ",".join(removed_paths),
                )
                print(f"Auto-removed conflicting plugin: {conflict_bundle} ({', '.join(removed_paths)})")

    plugin_runtime_preflight_done = False
    for row in selected:
        item = row["item"]
        bundle = row["bundle"]
        item_dict = item if isinstance(item, dict) else None
        install_bundle = str(row.get("install_bundle") or _install_bundle_for_manifest_bundle(bundle, item_dict))
        if action not in {"remove", "purge"} and not isinstance(item, dict):
            logging.info("[%s] plugin %s not in server manifest, skip for action=%s", install_root, bundle, action)
            continue
        status = row["status"]
        if action in {"remove", "purge"}:
            removed_paths: list[str] = []
            for name in _dedupe_text([install_bundle, bundle]):
                if _remove_plugin_bundle_path(
                    config=config,
                    plugins_dir=_resolve_plugins_dir(install_root, create=False),
                    bundle=name,
                ):
                    removed_paths.append(name)
            if removed_paths:
                changed = True
                logging.info("[%s] plugin %s removed (paths=%s)", install_root, bundle, ",".join(removed_paths))
            else:
                logging.info("[%s] plugin %s already absent (paths=%s)", install_root, bundle, ",".join(_dedupe_text([install_bundle, bundle])))
            continue

        assert isinstance(item, dict)
        package = row["package"]
        prepared_archive = row.get("_prepared_archive")
        package_url = str(row.get("_prepared_archive_url") or item.get("url") or "").strip()
        if not package_url:
            package_url = urllib.parse.urljoin(manifest_dir, package)

        should_apply = False
        if action == "install":
            should_apply = True
        elif action == "update":
            should_apply = status in {"UPDATE", "MISSING", "BROKEN"}
        elif action == "reinstall":
            should_apply = True
        else:
            should_apply = status in {"MISSING", "UPDATE", "BROKEN"}

        if not should_apply:
            logging.info("[%s] plugin %s skip action=%s status=%s", install_root, bundle, action, status)
            continue

        if not plugin_runtime_preflight_done:
            _ensure_plugin_reload_runtime_packages(config, install)
            plugin_runtime_preflight_done = True

        mailer_preflight_names = {
            bundle,
            install_bundle,
            str(item.get("display_name", "")).strip(),
            str(item.get("package", "")).strip(),
            package_url,
        }
        ensure_mailer_packages_for_bundles(
            config=config,
            root=install_root,
            console_path=install.console_path,
            bundles={x for x in mailer_preflight_names if x},
            reason="plugins-apply",
        )

        _install_or_replace_plugin(
            config=config,
            root=install_root,
            bundle=install_bundle,
            package_url=package_url,
            token=config.mcc_token,
            fallback_ip=fallback_ip,
            state_filename=config.plugins_state_filename,
            state_payload={
                "bundle": bundle,
                "version": str(item.get("version", "")).strip(),
                "sha256": str(item.get("sha256", "")).strip(),
                "installed_at": datetime_now_iso(),
                "source": package_url,
            },
            **({"prepared_archive": prepared_archive} if prepared_archive is not None else {}),
        )
        if install_bundle != bundle:
            alias_plugins_dir = _resolve_plugins_dir(install_root, create=False)
            _remove_plugin_alias_path(
                config=config,
                install_root=install_root,
                plugins_dir=alias_plugins_dir,
                bundle=bundle,
            )
            logging.info("[%s] requested alias cleanup path=%s (installed as %s)", install_root, bundle, install_bundle)
        changed = True
        logging.info("[%s] plugin %s applied action=%s path=%s", install_root, bundle, action, install_bundle)

    compatibility_changed = False
    interaction_context = _plugin_interaction_context(
        install_root,
        plugins_dir,
        config=config,
        bundle_names=_cluster_sync_bundle_names(
            selected,
            action=action,
            auto_remove_bundles=auto_remove_bundles,
            rows_by_bundle=rows_by_bundle,
        ),
    )
    if action not in {"remove", "purge"} and selected:
        # Compatibility patches are recovery steps too. A previous run can copy
        # plugin files successfully and then fail during Mautic reload, leaving
        # the plugin version at OK while core reload still needs patching.
        compatibility_changed = _apply_hostnet_mautic4_tx_patch(install, selected) or compatibility_changed
        compatibility_changed = _apply_plugin_config_metadata_patch(install, selected) or compatibility_changed
        prealign_kwargs = {"config": config} if hasattr(config, "plugins_state_filename") else {}
        compatibility_changed = _prealign_metadataless_plugin_versions(
            install,
            selected,
            **prealign_kwargs,
        ) or compatibility_changed

    files_applied = changed or compatibility_changed
    if files_applied and run_post_steps:
        _emit_plugin_apply_result(
            operation_id=operation_id,
            install_root=install_root,
            action=action,
            selected=selected,
            event="files_applied",
            files_applied=True,
            post_step_status="pending",
            cache_inventory_confirmed=False,
            overall_status="pending",
            rc=None,
        )
    try:
        if files_applied:
            if action not in {"remove", "purge"}:
                _run_manifest_sql_fixes(config, install, selected)
            if run_post_steps:
                expected_bundles = (
                    set()
                    if action in {"remove", "purge"}
                    else {
                        str(row.get("install_bundle") or row.get("bundle") or "").strip()
                        for row in selected
                        if isinstance(row.get("item"), dict)
                    }
                )
                post_evidence = _run_post_steps(config, install, expected_bundles=expected_bundles)
                inventory = _confirm_plugin_apply_inventory(
                    config=config,
                    install_root=install_root,
                    action=action,
                    selected=selected,
                )
                inventory_sync = _sync_plugin_inventory_before_terminal(
                    config,
                    install,
                    operation_id=operation_id,
                    action=action,
                )
                _emit_plugin_apply_result(
                    operation_id=operation_id,
                    install_root=install_root,
                    action=action,
                    selected=selected,
                    event="completed",
                    files_applied=True,
                    post_step_status="success",
                    cache_inventory_confirmed=True,
                    container_bootstrap_verified=bool(post_evidence.get("container_bootstrap_verified")),
                    overall_status="success",
                    rc=0,
                    inventory=inventory,
                    inventory_sync=inventory_sync,
                )
        elif run_post_steps:
            expected_bundles = (
                set()
                if action in {"remove", "purge"}
                else {
                    str(row.get("install_bundle") or row.get("bundle") or "").strip()
                    for row in selected
                    if isinstance(row.get("item"), dict)
                }
            )
            post_evidence = _run_post_steps(config, install, expected_bundles=expected_bundles)
            inventory = _confirm_plugin_apply_inventory(
                config=config,
                install_root=install_root,
                action=action,
                selected=selected,
            )
            inventory_sync = _sync_plugin_inventory_before_terminal(
                config,
                install,
                operation_id=operation_id,
                action=action,
            )
            _emit_plugin_apply_result(
                operation_id=operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=False,
                post_step_status="success",
                cache_inventory_confirmed=True,
                container_bootstrap_verified=bool(post_evidence.get("container_bootstrap_verified")),
                overall_status="success",
                rc=0,
                inventory=inventory,
                inventory_sync=inventory_sync,
            )
    except Exception as exc:
        if run_post_steps:
            _emit_plugin_apply_result(
                operation_id=operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=files_applied,
                post_step_status="failed",
                cache_inventory_confirmed=False,
                overall_status="failed",
                rc=1,
                error=str(exc),
            )
            setattr(exc, "_mcd_plugin_apply_result_emitted", True)
        raise
    return files_applied


@instance_admission_gate(root_from="install_root")
def _apply_plugin_file_changes(
    *,
    config: AgentConfig,
    install,
    install_root: str,
    manifest_dir: str,
    fallback_ip: str | None,
    action: str,
    selected: list[dict[str, Any]],
    auto_remove_bundles: list[str],
    rows_by_bundle: dict[str, dict[str, Any]],
    run_post_steps: bool,
    operation_id: str | None = None,
) -> bool:
    resolved_operation_id = str(operation_id or "").strip() or uuid.uuid4().hex
    mutation_preflight_complete = False
    try:
        if run_post_steps:
            # Cache reset is a required post-step. Validate its operator-owned
            # path contract before a bundle, registration row, or dependency
            # can be changed, so a configuration error stays side-effect free.
            _plugin_cache_paths_from_config(config)
        mutation_preflight_complete = True
        return _apply_plugin_file_changes_impl(
            config=config,
            install=install,
            install_root=install_root,
            manifest_dir=manifest_dir,
            fallback_ip=fallback_ip,
            action=action,
            selected=selected,
            auto_remove_bundles=auto_remove_bundles,
            rows_by_bundle=rows_by_bundle,
            run_post_steps=run_post_steps,
            operation_id=resolved_operation_id,
        )
    except Exception as exc:
        if run_post_steps and not bool(getattr(exc, "_mcd_plugin_apply_result_emitted", False)):
            _emit_plugin_apply_result(
                operation_id=resolved_operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=(
                    _plugin_files_applied_observed(
                        install_root,
                        action,
                        selected,
                        config=config,
                    )
                    if mutation_preflight_complete
                    else False
                ),
                post_step_status="failed",
                cache_inventory_confirmed=False,
                overall_status="failed",
                rc=1,
                error=str(exc),
            )
        raise


def _cluster_plugin_cli_args(
    config: AgentConfig,
    *,
    root: str,
    action: str,
    selected: list[dict[str, Any]],
    operation_id: str | None = None,
    force_bundles: list[str] | None = None,
    extra_args: list[str] | None = None,
) -> list[str]:
    exe = shutil.which("mcd-cli") or "mcd-cli"
    args = [
        exe,
        "plugins",
        "--config",
        str(getattr(config, "config_file_path", "") or "/opt/mcd/etc/mcd.toml"),
        "--root",
        str(root),
        "--action",
        str(action),
        "--yes",
        "--no-color",
    ]
    if operation_id:
        args.extend(["--operation-id", str(operation_id)])
    if force_bundles is not None:
        for bundle in force_bundles:
            args.extend(["--bundle", str(bundle)])
        if extra_args:
            args.extend(extra_args)
        return args
    package_uids = [
        str(row.get("package_uid", "") or "").strip()
        for row in selected
        if str(row.get("package_uid", "") or "").strip() and action not in {"remove", "purge"}
    ]
    if package_uids and len(package_uids) == len(selected):
        for package_uid in package_uids:
            args.extend(["--package-uid", package_uid])
        if extra_args:
            args.extend(extra_args)
        return args
    plugin_uids = [
        str(row.get("plugin_uid", "") or "").strip()
        for row in selected
        if str(row.get("plugin_uid", "") or "").strip() and action not in {"remove", "purge"}
    ]
    if plugin_uids and len(plugin_uids) == len(selected):
        for uid in plugin_uids:
            args.extend(["--plugin-uid", uid])
    else:
        for bundle in _selected_install_bundles(selected):
            if _is_valid_bundle_name(bundle):
                args.extend(["--bundle", bundle])
    if extra_args:
        args.extend(extra_args)
    return args


def _cluster_plugin_enqueue_manual_request(
    config: AgentConfig,
    *,
    root: str,
    task_type: str,
    entity_id: int | None,
    command_str: str,
    timeout_sec: int,
    target_host_name: str,
) -> int:
    names = mysql_state_table_names(config)
    table = names["manual_requests"]
    now_s = time.time()
    conn = mysql_state_existing_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                INSERT INTO `{table}`(
                  host_name, root, task_type, entity_id, command_str, timeout_sec, status, requested_at
                ) VALUES(%s,%s,%s,%s,%s,%s,'pending',%s)
                """,
                (
                    str(target_host_name),
                    str(root),
                    str(task_type),
                    entity_id,
                    str(command_str),
                    int(timeout_sec),
                    now_s,
                ),
            )
            req_id = int(cur.lastrowid or 0)
        conn.commit()
        if req_id <= 0:
            raise RuntimeError("manual request insert returned empty id")
        return req_id
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _cluster_plugin_manual_request_status(config: AgentConfig, req_id: int, host_name: str) -> str | None:
    names = mysql_state_table_names(config)
    table = names["manual_requests"]
    conn = mysql_state_existing_connection(config)
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT status FROM `{table}` WHERE id=%s AND host_name=%s LIMIT 1",
                (int(req_id), str(host_name)),
            )
            row = cur.fetchone()
        if not isinstance(row, dict):
            return None
        return str(row.get("status") or "")
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _wait_manual_requests(
    config: AgentConfig,
    reqs: list[tuple[str, int]],
    *,
    timeout_sec: int,
    ok_statuses: set[str] | None = None,
) -> tuple[bool, dict[tuple[str, int], str]]:
    ok = ok_statuses or {"done"}
    terminal = {"done", "failed", "timeout", "lost", "skipped", "cancelled"}
    deadline = time.time() + max(1, int(timeout_sec))
    statuses: dict[tuple[str, int], str] = {}
    while time.time() < deadline:
        all_terminal = True
        for host, req_id in reqs:
            key = (host, req_id)
            st = _cluster_plugin_manual_request_status(config, req_id, host) or "unknown"
            st_l = st.strip().lower()
            statuses[key] = st_l
            if st_l not in terminal:
                all_terminal = False
        if all_terminal:
            return all(st in ok for st in statuses.values()), statuses
        time.sleep(1.0)
    return False, statuses


def _cluster_plugin_note_node(
    config: AgentConfig,
    *,
    key: str,
    host: str,
    status: str,
    message: str,
    digest: str = "",
) -> None:
    now_s = int(time.time())

    def mutator(payload: dict[str, Any]) -> None:
        payload.clear()
        payload.update(
            {
                "kind": "plugin_node_status",
                "cluster_id": str(getattr(config, "cluster_id", "") or ""),
                "operation_key": key,
                "host": str(host),
                "status": status,
                "message": message[:500],
                "digest": digest,
                "updated_at": now_s,
            }
        )

    _cluster_plugin_mutate(config, key, mutator, host_name=host)


def _cluster_plugin_sync_check(
    *,
    config: AgentConfig,
    root: str,
    key: str,
    expected_digest: str,
    bundles: list[str],
) -> int:
    local_host = _cluster_local_host_name(config)
    timeout_sec = max(30, int(getattr(config, "plugins_cluster_file_sync_wait_sec", 900) or 900))
    deadline = time.time() + timeout_sec
    last_digest = ""
    while time.time() < deadline:
        payload = _plugin_selection_digest(root, bundles, config=config)
        last_digest = str(payload.get("digest") or "")
        if last_digest == expected_digest and str(payload.get("status") or "ok") == "ok":
            _cluster_plugin_note_node(
                config,
                key=key,
                host=local_host,
                status="files_synced",
                message="plugin files match reference digest",
                digest=last_digest,
            )
            print(f"cluster plugin sync check ok host={local_host} digest={last_digest}")
            return 0
        time.sleep(5.0)
    _cluster_plugin_note_node(
        config,
        key=key,
        host=local_host,
        status="files_sync_failed",
        message=f"plugin files did not match reference digest before timeout expected={expected_digest} got={last_digest}",
        digest=last_digest,
    )
    print(f"cluster plugin sync check failed host={local_host} expected={expected_digest} got={last_digest}")
    return 1


def _cluster_plugin_wait_local_file_sync(
    *,
    config: AgentConfig,
    root: str,
    key: str,
    host: str,
    expected_digest: str,
    bundles: list[str],
    timeout_sec: int,
) -> None:
    deadline = time.time() + max(1, int(timeout_sec))
    last_digest = ""
    while time.time() < deadline:
        payload = _plugin_selection_digest(root, bundles, config=config)
        last_digest = str(payload.get("digest") or "")
        if last_digest == expected_digest and str(payload.get("status") or "ok") == "ok":
            _cluster_plugin_note_node(
                config,
                key=key,
                host=host,
                status="files_synced",
                message="plugin files match reference digest",
                digest=last_digest,
            )
            return
        time.sleep(5.0)
    _cluster_plugin_note_node(
        config,
        key=key,
        host=host,
        status="files_sync_failed",
        message=f"plugin files did not match reference digest before timeout expected={expected_digest} got={last_digest}",
        digest=last_digest,
    )
    raise RuntimeError(f"cluster plugin local file sync check failed: {host}:expected={expected_digest}:got={last_digest}")


def _cluster_plugin_wait_file_sync(
    *,
    config: AgentConfig,
    install,
    key: str,
    request_hash: str,
    expected_hosts: list[str],
    reference_host: str,
    sync_bundles: list[str],
    expected_digest: str,
) -> None:
    _cluster_plugin_set_phase(
        config,
        key,
        phase="file_sync",
        local_host=reference_host,
        request_hash=request_hash,
        message="waiting for plugin files to sync on cluster nodes",
        extra={"expected_digest": expected_digest, "sync_bundles": sync_bundles},
    )
    reqs: list[tuple[str, int]] = []
    args = _cluster_plugin_cli_args(
        config,
        root=install.root,
        action="auto",
        selected=[],
        force_bundles=sync_bundles,
        extra_args=[
            "--cluster-sync-check-key",
            key,
            "--cluster-sync-check-digest",
            expected_digest,
        ],
    )
    command_payload = _CMD_SEP.join(args)
    timeout_sec = max(30, int(getattr(config, "plugins_cluster_file_sync_wait_sec", 900) or 900))
    for host in expected_hosts:
        if _cluster_plugin_host_is_local(config, host):
            _cluster_plugin_wait_local_file_sync(
                config=config,
                root=install.root,
                key=key,
                host=host,
                expected_digest=expected_digest,
                bundles=sync_bundles,
                timeout_sec=timeout_sec,
            )
            continue
        req_id = _cluster_plugin_enqueue_manual_request(
            config,
            root=install.root,
            task_type="plugins_sync_check",
            entity_id=None,
            command_str=command_payload,
            timeout_sec=timeout_sec + 30,
            target_host_name=host,
        )
        reqs.append((host, req_id))
    statuses: dict[tuple[str, int], str] = {}
    if reqs:
        ok, statuses = _wait_manual_requests(config, reqs, timeout_sec=timeout_sec + 60)
        if not ok:
            parts = [f"{host}:request_id={req_id}:status={statuses.get((host, req_id), 'unknown')}" for host, req_id in reqs]
            raise RuntimeError("cluster plugin file sync check failed: " + " ".join(parts))
    bad_nodes: list[str] = []
    for host in expected_hosts:
        payload = _cluster_plugin_read_payload(config, key, host_name=host)
        status = str(payload.get("status") or "").strip()
        digest = str(payload.get("digest") or "").strip()
        if status != "files_synced" or digest != expected_digest:
            bad_nodes.append(f"{host}:status={status or '-'}:digest={digest or '-'}")
    if bad_nodes:
        raise RuntimeError("cluster plugin file digest status mismatch: " + " ".join(bad_nodes))


def _cluster_plugin_cache_clear_all(
    *,
    config: AgentConfig,
    install,
    key: str,
    request_hash: str,
    expected_hosts: list[str],
    reference_host: str,
) -> None:
    _cluster_plugin_set_phase(
        config,
        key,
        phase="cache_clear",
        local_host=reference_host,
        request_hash=request_hash,
        message="running cache:clear on all cluster nodes",
    )
    args = build_mautic_exec_args(
        php_bin=config.php_bin,
        root=install.root,
        command="cache:clear",
        instance_id=None,
        run_as_user=config.mautic_run_as_user,
    )
    command_payload = _CMD_SEP.join(args)
    timeout_sec = max(60, int(getattr(config, "plugins_cluster_cache_clear_wait_sec", 600) or 600))
    reqs: list[tuple[str, int]] = []
    local_cache_cleared = False
    for host in expected_hosts:
        if _cluster_plugin_host_is_local(config, host):
            if not local_cache_cleared:
                _run_plugin_cache_clear(config, install)
                local_cache_cleared = True
            continue
        req_id = _cluster_plugin_enqueue_manual_request(
            config,
            root=install.root,
            task_type="cache_clear",
            entity_id=None,
            command_str=command_payload,
            timeout_sec=timeout_sec,
            target_host_name=host,
        )
        reqs.append((host, req_id))
    if reqs:
        ok, statuses = _wait_manual_requests(config, reqs, timeout_sec=timeout_sec + 60, ok_statuses={"done", "skipped"})
        if not ok:
            parts = [f"{host}:request_id={req_id}:status={statuses.get((host, req_id), 'unknown')}" for host, req_id in reqs]
            raise RuntimeError("cluster plugin cache clear failed: " + " ".join(parts))


def _cluster_plugin_wait_payload_done(config: AgentConfig, key: str, request_hash: str, *, timeout_sec: int) -> tuple[bool, str]:
    deadline = time.time() + max(1, int(timeout_sec))
    last_msg = ""
    while time.time() < deadline:
        payload = _cluster_plugin_read_payload(config, key)
        phase = str(payload.get("phase", "") or "").strip()
        if str(payload.get("request_hash", "") or "") == request_hash:
            last_msg = str(payload.get("message", "") or "")
            if phase == "done":
                return True, last_msg or "cluster plugin operation completed"
            if phase == "failed":
                return False, last_msg or "cluster plugin operation failed"
        time.sleep(2.0)
    return False, last_msg or "cluster plugin operation wait timed out"


def _cluster_plugin_delegate_to_reference(
    *,
    config: AgentConfig,
    install,
    action: str,
    selected: list[dict[str, Any]],
    key: str,
    request_hash: str,
    reference_host: str,
    operation_id: str,
    expected_packages: dict[str, str] | None = None,
) -> int:
    args = _cluster_plugin_cli_args(
        config,
        root=install.root,
        action=action,
        selected=selected,
        operation_id=operation_id,
        extra_args=["--expected-packages", json.dumps(expected_packages, sort_keys=True)]
        if expected_packages else None,
    )
    req_id = _cluster_plugin_enqueue_manual_request(
        config,
        root=install.root,
        task_type="plugins_apply",
        entity_id=None,
        command_str=_CMD_SEP.join(args),
        timeout_sec=max(60, int(getattr(config, "command_timeout_sec", 1800) or 1800)),
        target_host_name=reference_host,
    )
    print(f"Cluster plugin operation delegated to reference node {reference_host}: request_id={req_id}")
    timeout_sec = max(60, int(getattr(config, "command_timeout_sec", 1800) or 1800))
    ok, statuses = _wait_manual_requests(config, [(reference_host, req_id)], timeout_sec=timeout_sec, ok_statuses={"done", "skipped"})
    if ok:
        done, msg = _cluster_plugin_wait_payload_done(config, key, request_hash, timeout_sec=60)
        if done:
            print(msg)
            return 0
        status = statuses.get((reference_host, req_id), "unknown")
        print(f"Cluster plugin reference request finished status={status}: {msg}")
        return 0 if status == "done" else 1
    status = statuses.get((reference_host, req_id), "unknown")
    print(f"Cluster plugin reference request failed status={status}")
    return 1


def _run_cluster_plugin_operation(
    *,
    config: AgentConfig,
    install,
    install_root: str,
    manifest_dir: str,
    fallback_ip: str | None,
    action: str,
    selected: list[dict[str, Any]],
    auto_remove_bundles: list[str],
    rows_by_bundle: dict[str, dict[str, Any]],
    operation_id: str | None = None,
    expected_packages: dict[str, str] | None = None,
) -> int:
    if not mysql_state_enabled(config):
        raise RuntimeError("cluster plugin operation requires mysql_hybrid state backend")
    reference_host = _cluster_plugin_reference_host(config)
    local_host = _cluster_local_host_name(config)
    expected_hosts = _cluster_plugin_expected_hosts(config)
    key = _cluster_plugin_sync_key(config, install.root)
    request_hash = _cluster_plugin_row_signature(action, selected, auto_remove_bundles)
    resolved_operation_id = str(operation_id or "").strip() or uuid.uuid4().hex
    if not _cluster_plugin_local_is_reference(config):
        try:
            rc = _cluster_plugin_delegate_to_reference(
                config=config,
                install=install,
                action=action,
                selected=selected,
                key=key,
                request_hash=request_hash,
                reference_host=reference_host,
                operation_id=resolved_operation_id,
                expected_packages=expected_packages,
            )
            if rc != 0:
                raise RuntimeError(f"cluster reference operation failed rc={rc}")
            inventory = _confirm_plugin_apply_inventory(
                config=config,
                install_root=install_root,
                action=action,
                selected=selected,
            )
            inventory_sync = _sync_plugin_inventory_before_terminal(
                config,
                install,
                operation_id=resolved_operation_id,
                action=action,
            )
            _emit_plugin_apply_result(
                operation_id=resolved_operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=False,
                post_step_status="success",
                cache_inventory_confirmed=True,
                overall_status="success",
                rc=0,
                inventory=inventory,
                inventory_sync=inventory_sync,
            )
            return 0
        except Exception as exc:
            _emit_plugin_apply_result(
                operation_id=resolved_operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=False,
                post_step_status="failed",
                cache_inventory_confirmed=False,
                overall_status="failed",
                rc=1,
                error=str(exc),
            )
            raise

    invocation_id = uuid.uuid4().hex
    begin = _cluster_plugin_begin_reference(
        config,
        key,
        invocation_id=invocation_id,
        request_hash=request_hash,
        root=install.root,
        action=action,
        expected_hosts=expected_hosts,
        reference_host=reference_host,
        local_host=local_host,
    )
    begin_action = str((begin or {}).get("action") or "")
    if begin_action == "wait":
        ok, msg = _cluster_plugin_wait_payload_done(
            config,
            key,
            request_hash,
            timeout_sec=max(60, int(getattr(config, "command_timeout_sec", 1800) or 1800)),
        )
        print(msg)
        if not ok:
            _emit_plugin_apply_result(
                operation_id=resolved_operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="completed",
                files_applied=False,
                post_step_status="failed",
                cache_inventory_confirmed=False,
                overall_status="failed",
                rc=1,
                error=msg,
            )
            return 1
        inventory = _confirm_plugin_apply_inventory(
            config=config,
            install_root=install_root,
            action=action,
            selected=selected,
        )
        inventory_sync = _sync_plugin_inventory_before_terminal(
            config,
            install,
            operation_id=resolved_operation_id,
            action=action,
        )
        _emit_plugin_apply_result(
            operation_id=resolved_operation_id,
            install_root=install_root,
            action=action,
            selected=selected,
            event="completed",
            files_applied=False,
            post_step_status="success",
            cache_inventory_confirmed=True,
            overall_status="success",
            rc=0,
            inventory=inventory,
            inventory_sync=inventory_sync,
        )
        return 0
    if begin_action == "busy":
        raise RuntimeError(str((begin or {}).get("message") or "another cluster plugin operation is active"))

    print(f"Cluster plugin operation reference={reference_host} local={local_host} nodes={','.join(expected_hosts)}")
    changed = False
    try:
        # The reference node must prove the same cache-reset contract before
        # it starts the cluster file phase. Otherwise a missing operator
        # setting would be discovered only after the shared bundle changed.
        if config.plugins_post_cache_clear or config.plugins_post_install:
            _plugin_cache_paths_from_config(config)
        _cluster_plugin_set_phase(
            config,
            key,
            phase="files_running",
            local_host=local_host,
            request_hash=request_hash,
            message="applying plugin files on reference node",
            node_status="files_running",
        )
        changed = _apply_plugin_file_changes(
            config=config,
            install=install,
            install_root=install_root,
            manifest_dir=manifest_dir,
            fallback_ip=fallback_ip,
            action=action,
            selected=selected,
            auto_remove_bundles=auto_remove_bundles,
            rows_by_bundle=rows_by_bundle,
            run_post_steps=False,
            operation_id=resolved_operation_id,
        )
        if changed:
            _emit_plugin_apply_result(
                operation_id=resolved_operation_id,
                install_root=install_root,
                action=action,
                selected=selected,
                event="files_applied",
                files_applied=True,
                post_step_status="pending",
                cache_inventory_confirmed=False,
                overall_status="pending",
                rc=None,
            )

        sync_bundles = _cluster_sync_bundle_names(
            selected,
            action=action,
            auto_remove_bundles=auto_remove_bundles,
            rows_by_bundle=rows_by_bundle,
        )
        digest_payload = _plugin_selection_digest(install.root, sync_bundles, config=config)
        expected_digest = str(digest_payload.get("digest") or "")
        _cluster_plugin_set_phase(
            config,
            key,
            phase="files_done",
            local_host=local_host,
            request_hash=request_hash,
            message="reference plugin files updated",
            node_status="files_done",
            extra={"expected_digest": expected_digest, "sync_bundles": sync_bundles},
        )
        _cluster_plugin_wait_file_sync(
            config=config,
            install=install,
            key=key,
            request_hash=request_hash,
            expected_hosts=expected_hosts,
            reference_host=reference_host,
            sync_bundles=sync_bundles,
            expected_digest=expected_digest,
        )
        if config.plugins_post_cache_clear:
            _cluster_plugin_cache_clear_all(
                config=config,
                install=install,
                key=key,
                request_hash=request_hash,
                expected_hosts=expected_hosts,
                reference_host=reference_host,
            )
        container_bootstrap_verified = False
        if config.plugins_post_install:
            _cluster_plugin_set_phase(
                config,
                key,
                phase="plugin_install",
                local_host=local_host,
                request_hash=request_hash,
                message="running mautic:plugin:install on reference node",
                node_status="plugin_install",
            )
            expected = set() if action in {"remove", "purge"} else set(_selected_install_bundles(selected))
            _run_plugin_install_reload(config, install, expected_bundles=expected)
            if install.db and plugin_registration.restore(MauticDB(install.db), expected, allow_schema_creation=False):
                logging.info("[%s] restored plugin registration rows after native reload", install.root)
            # Rebuild every cluster node after the bundle/constructor graph has
            # changed.  Registration rows may already have been present, so
            # restore() alone is not a valid signal for cache invalidation.
            _cluster_plugin_cache_clear_all(config=config, install=install, key=key,
                request_hash=request_hash, expected_hosts=expected_hosts, reference_host=reference_host)
        if config.plugins_post_cache_clear or config.plugins_post_install:
            bootstrap = _run_plugin_cache_warmup(config, install)
            container_bootstrap_verified = bool(bootstrap.get("status") == "verified")
        inventory = _confirm_plugin_apply_inventory(
            config=config,
            install_root=install_root,
            action=action,
            selected=selected,
        )
        inventory_sync = _sync_plugin_inventory_before_terminal(
            config,
            install,
            operation_id=resolved_operation_id,
            action=action,
        )
        _emit_plugin_apply_result(
            operation_id=resolved_operation_id,
            install_root=install_root,
            action=action,
            selected=selected,
            event="completed",
            files_applied=changed,
            post_step_status="success",
            cache_inventory_confirmed=True,
            container_bootstrap_verified=container_bootstrap_verified,
            overall_status="success",
            rc=0,
            inventory=inventory,
            inventory_sync=inventory_sync,
        )
        _cluster_plugin_set_phase(
            config,
            key,
            phase="done",
            local_host=local_host,
            request_hash=request_hash,
            message="Cluster plugin operation completed",
            node_status="done",
        )
        print("Cluster plugin operation completed")
        return 0
    except Exception as e:
        _emit_plugin_apply_result(
            operation_id=resolved_operation_id,
            install_root=install_root,
            action=action,
            selected=selected,
            event="completed",
            files_applied=changed,
            post_step_status="failed",
            cache_inventory_confirmed=False,
            overall_status="failed",
            rc=1,
            error=str(e),
        )
        try:
            _cluster_plugin_set_phase(
                config,
                key,
                phase="failed",
                local_host=local_host,
                request_hash=request_hash,
                message=str(e),
                node_status="failed",
            )
        except Exception:
            pass
        raise


def _select_plugin_rows_by_identity(
    rows: list[dict[str, Any]],
    *,
    plugin_uids: list[str] | None,
    package_uids: list[str] | None,
    action: str = "install",
) -> list[dict[str, Any]]:
    requested_plugins = {
        _normalize_plugin_uid(str(value or ""))
        for value in (plugin_uids or [])
        if _normalize_plugin_uid(str(value or ""))
    }
    requested_packages = {
        _normalize_plugin_uid(str(value or ""))
        for value in (package_uids or [])
        if _normalize_plugin_uid(str(value or ""))
    }
    requested_plugins = {value for value in requested_plugins if _valid_plugin_uid(value)}
    requested_packages = {value for value in requested_packages if _valid_plugin_uid(value)}

    removal = action in {"remove", "purge"}
    selectable = [
        row for row in rows
        if bool(row.get("selectable", False)) or (removal and isinstance(row.get("item"), dict))
    ]
    if requested_packages:
        selected: list[dict[str, Any]] = []
        for package_uid in sorted(requested_packages):
            matches = [
                row for row in selectable
                if str(row.get("package_uid", "") or "").strip() == package_uid
            ]
            if not matches:
                raise RuntimeError(
                    f"package uid(s) not found in manifest for this instance: {package_uid}"
                )
            if len(matches) > 1:
                raise RuntimeError(f"package uid is ambiguous for this instance: {package_uid}")
            selected.extend(matches)
        if requested_plugins:
            unrelated = [
                str(row.get("package_uid", "") or "").strip()
                for row in selected
                if str(row.get("plugin_uid", "") or "").strip() not in requested_plugins
            ]
            if unrelated:
                raise RuntimeError(
                    "package uid(s) do not belong to requested plugin uid(s): "
                    + ", ".join(sorted(unrelated))
                )
            found_plugins = {str(row.get("plugin_uid", "") or "").strip() for row in selected}
            missing_plugins = sorted(requested_plugins - found_plugins)
            if missing_plugins:
                raise RuntimeError(
                    "plugin uid(s) have no selected package projection: "
                    + ", ".join(missing_plugins)
                )
            duplicate_plugins = sorted(
                plugin_uid for plugin_uid in requested_plugins
                if sum(
                    str(row.get("plugin_uid", "") or "").strip() == plugin_uid
                    for row in selected
                ) != 1
            )
            if duplicate_plugins:
                raise RuntimeError(
                    "plugin uid(s) must select exactly one package projection: "
                    + ", ".join(duplicate_plugins)
                )
        return selected

    if not requested_plugins:
        return []
    selected: list[dict[str, Any]] = []
    for plugin_uid in sorted(requested_plugins):
        matches = [
            row for row in selectable
            if str(row.get("plugin_uid", "") or "").strip() == plugin_uid
        ]
        if not matches:
            raise RuntimeError(f"plugin uid(s) not found in manifest for this instance: {plugin_uid}")
        if len(matches) > 1:
            projections = sorted(str(row.get("package_uid", "") or "").strip() for row in matches)
            raise RuntimeError(
                f"plugin uid is ambiguous for this instance: {plugin_uid}; "
                f"select one package_uid: {', '.join(projections)}"
            )
        selected.extend(matches)
    return selected


def run_plugins_interactive(
    *,
    config: AgentConfig,
    root: str | None,
    selection: str | None,
    bundles: list[str] | None = None,
    plugin_uids: list[str] | None = None,
    package_uids: list[str] | None = None,
    action: str | None,
    no_color: bool,
    yes: bool,
    list_available: bool = False,
    list_installed: bool = False,
    catalog_json: bool = False,
    cluster_sync_check_key: str | None = None,
    cluster_sync_check_digest: str | None = None,
    operation_id: str | None = None,
    _component_preflight_done: bool = False,
    expected_packages: dict[str, str] | None = None,
    publication: PreparedPluginPublication | None = None,
    expected_root: str | None = None,
) -> int:
    if (list_available or list_installed) and root is None:
        if not _component_preflight_done:
            _require_plugin_filesystem_bindings(config)
        installs = discover_mautic(
            config.discovery_roots,
            config.exclude_path_contains,
            config.supported_mautic_majors,
            config.custom_instances,
        )
        if not installs:
            raise RuntimeError("No Mautic install found")
        rc = 0
        for inst in installs:
            print("")
            print(f"=== Instance: {inst.root} ===")
            try:
                run_plugins_interactive(
                    config=config,
                    root=inst.root,
                    selection=selection,
                    bundles=bundles,
                    plugin_uids=plugin_uids,
                    package_uids=package_uids,
                    action=action,
                    no_color=no_color,
                    yes=yes,
                    list_available=list_available,
                    list_installed=list_installed,
                    catalog_json=catalog_json,
                    cluster_sync_check_key=cluster_sync_check_key,
                    cluster_sync_check_digest=cluster_sync_check_digest,
                    operation_id=operation_id,
                    _component_preflight_done=True,
                )
            except Exception as e:
                rc = 1
                print(f"Plugins list error for {inst.root}: {e}")
        return rc

    install = _select_install_with_db(config, root)
    if expected_root is not None and install.root != expected_root:
        raise ValueError("plugin_instance_binding_changed")
    config = _plugin_config_for_install_root(config, install.root)
    if cluster_sync_check_key or cluster_sync_check_digest:
        key = str(cluster_sync_check_key or "").strip()
        digest = str(cluster_sync_check_digest or "").strip()
        if not key or not digest:
            raise RuntimeError("cluster sync check requires key and expected digest")
        check_bundles = [str(x).strip() for x in (bundles or []) if str(x).strip()]
        if not check_bundles:
            raise RuntimeError("cluster sync check requires at least one --bundle")
        return _cluster_plugin_sync_check(
            config=config,
            root=install.root,
            key=key,
            expected_digest=digest,
            bundles=check_bundles,
        )
    if not _component_preflight_done:
        if publication is None:
            _require_plugin_filesystem_bindings(config)
        elif plugin_filesystem_component_preflight(config, refresh=False)["status"] != "ready":
            raise RuntimeError("plugin_filesystem_component_unavailable")
    major = install.mautic_major or 6
    if not catalog_json:
        print("Loading plugin manifest...")
    try:
        manifest_url, fallback_ip, install_root, rows = _build_plugin_rows(
            config=config, install=install, **({"publication": publication} if publication is not None else {}),
        )
    except urllib.error.URLError as e:
        raise RuntimeError(f"Cannot fetch manifest (network/timeout): {e}") from e

    if expected_packages:
        for package_uid, sha256 in expected_packages.items():
            matches = [row for row in rows if row.get("package_uid") == package_uid]
            if (len(matches) != 1 or not isinstance(matches[0].get("item"), dict)
                    or matches[0]["item"].get("sha256") != sha256):
                raise RuntimeError("plugin_publication_changed")
    if not rows:
        print("No plugin rows")
        return 0

    manifest_dir = manifest_url.rsplit("/", 1)[0] + "/"
    plugins_dir = _resolve_plugins_dir(install_root, create=False)
    interaction_context = _plugin_interaction_context(
        install_root,
        plugins_dir,
        config=config,
        bundle_names=[str(row.get("bundle") or "").strip() for row in rows if str(row.get("bundle") or "").strip()],
        registered_plugins=_registered_plugin_bundles(install),
    )

    idx_map: dict[int, dict[str, Any]] = {}
    for row in rows:
        idx = row["idx"]
        if isinstance(idx, int):
            idx_map[idx] = row

    if list_available:
        print(f"Mautic root: {install_root}")
        print(f"Mautic major: {major}")
        print(f"Manifest: {manifest_url}")
        print("")
        print("Available plugins from server manifest:")
        print("Bundle                      Server       Package")
        print("--------------------------  -----------  ------------------------------")
        for row in rows:
            if row["item"] is None or not bool(row.get("selectable", False)):
                continue
            print(f"{str(row['bundle']):<26}  {str(row['server_version']):<11}  {str(row['package'])}")
        return 0

    if list_installed:
        print(f"Mautic root: {install_root}")
        print(f"Mautic major: {major}")
        print(f"Manifest: {manifest_url}")
        print("")
        print("Installed plugins on host:")
        print("Bundle                      Installed")
        print("--------------------------  -----------")
        shown = 0
        for row in rows:
            if str(row["installed_version"]) == "-":
                continue
            print(f"{str(row['bundle']):<26}  {str(row['installed_version']):<11}")
            shown += 1
        if shown == 0:
            print("(none)")
        return 0

    if catalog_json:
        catalog_sha256 = next(
            (str(row.get("catalog_sha256") or "") for row in rows if row.get("catalog_sha256")),
            "",
        )
        payload_rows: list[dict[str, Any]] = []
        for row in rows:
            payload_rows.append(
                {
                    "idx": row.get("idx"),
                    "plugin_uid": str(row.get("plugin_uid", "")).strip(),
                    "package_uid": str(row.get("package_uid", "")).strip(),
                    "bundle": str(row.get("bundle", "")).strip(),
                    "display_name": str(row.get("display_name", "")).strip(),
                    "install_bundle": str(row.get("install_bundle", "")).strip(),
                    "status": str(row.get("status", "")).strip(),
                    "reason": str(row.get("reason", "")).strip(),
                    "installed_version": str(row.get("installed_version", "")).strip(),
                    "server_version": str(row.get("server_version", "")).strip(),
                    "selectable": bool(row.get("selectable", False)),
                    "mautic_compatible": bool(row.get("mautic_compatible", False)),
                    "mautic_compatibility_reason": str(row.get("mautic_compatibility_reason", "")).strip(),
                    "mautic_version": str(row.get("mautic_version", "")).strip(),
                    "exclusive_with": list(row.get("exclusive_with", []) or []),
                }
            )
        print(
            json.dumps(
                {
                    "status": "ok",
                    "root": install_root,
                    "mautic_major": major,
                    "manifest_url": manifest_url,
                    "fallback_ip": fallback_ip or "",
                    "catalog_sha256": catalog_sha256,
                    "items": payload_rows,
                },
                ensure_ascii=True,
                indent=2,
            )
        )
        return 0

    print(f"Mautic root: {install_root}")
    print(f"Mautic major: {major}")
    print(f"Manifest: {manifest_url}")
    print("")
    print("Idx  Status   Bundle                      Installed    Server")
    print("---  -------  --------------------------  -----------  -----------")
    for row in rows:
        idx = row["idx"]
        idx_cell = f"{idx:>3}" if isinstance(idx, int) else "  -"
        print(
            f"{idx_cell}  {_status_cell(str(row['status']), no_color)}  "
            f"{str(row['bundle']):<26}  {str(row['installed_version']):<11}  {str(row['server_version']):<11}"
        )
    print("")

    selected: list[dict[str, Any]] = []
    auto_remove_bundles: list[str] = []
    while True:
        if action is None:
            print("Action:")
            print("a = auto, i = install, u = update, r = reinstall, d = remove (keep settings), p = purge settings, x = exit")
            action_in = _ask("Choose action [a/i/u/r/d/p/x], default=a: ")
        else:
            action_in = action
        normalized = _normalize_action(action_in)
        action = None
        if normalized is None:
            print("Invalid action, try again")
            continue
        if normalized == "exit":
            print("No changes")
            return 0
        chosen_action = normalized

        if selection is None and not bundles and not plugin_uids and not package_uids:
            selection_in = _ask("Select plugins to apply (e.g. 1-3 6 10), empty=back: ").strip()
        elif bundles or plugin_uids or package_uids:
            selection_in = ""
        else:
            selection_in = selection.strip()
            selection = None

        if not selection_in and not bundles and not plugin_uids and not package_uids:
            if not sys.stdin.isatty():
                print("No selection provided in non-interactive mode, exit")
                return 0
            print("Back to action selection")
            continue

        if plugin_uids or package_uids:
            selected = _select_plugin_rows_by_identity(
                rows,
                plugin_uids=plugin_uids,
                package_uids=package_uids,
                action=chosen_action,
            )
            if not selected:
                print("No valid plugin or package uid values, try again")
                continue
        elif bundles:
            requested = {str(x or "").strip() for x in (bundles or []) if str(x or "").strip()}
            if not requested:
                print("No valid plugin bundle names, try again")
                continue
            selected = [
                row for row in rows
                if (
                    bool(row.get("selectable", False))
                    or (chosen_action in {"remove", "purge"} and isinstance(row.get("item"), dict))
                )
                and str(row.get("bundle", "")).strip() in requested
            ]
            found = {str(row.get("bundle", "")).strip() for row in selected}
            missing = sorted(requested - found)
            if missing:
                raise RuntimeError(f"plugin bundle(s) not found in manifest for this instance: {', '.join(missing)}")
        else:
            indexes = _parse_selection(selection_in, max(idx_map.keys()) if idx_map else 0)
            if not indexes:
                print("No valid plugin indexes, try again")
                continue
            selected = [idx_map[i] for i in indexes if i in idx_map]
        if not selected:
            print("Selected indexes are not actionable, try again")
            continue

        if chosen_action == "auto":
            selected, policy_skipped = _filter_auto_update_policy(config, install, selected)
            for row in policy_skipped:
                print(
                    "Automatic update skipped by policy: "
                    f"{row.get('plugin_uid')} package={row.get('package_uid')}"
                )
            if not selected:
                resolved_operation_id = str(operation_id or "").strip() or uuid.uuid4().hex
                skipped_catalog_digests = {
                    str(row.get("catalog_sha256") or "").strip().lower()
                    for row in policy_skipped
                    if str(row.get("catalog_sha256") or "").strip()
                }
                _emit_plugin_apply_result(
                    operation_id=resolved_operation_id,
                    install_root=install_root,
                    action=chosen_action,
                    selected=[],
                    event="completed",
                    files_applied=False,
                    post_step_status="skipped_by_policy",
                    cache_inventory_confirmed=True,
                    overall_status="success",
                    rc=0,
                    inventory=[],
                    catalog_sha256=(
                        next(iter(skipped_catalog_digests))
                        if len(skipped_catalog_digests) == 1
                        else ""
                    ),
                )
                return 0

        try:
            _validate_selected_exclusive_conflicts(selected, context=interaction_context)
        except RuntimeError as e:
            print(f"Selection error: {e}")
            if not sys.stdin.isatty():
                return 1
            print("Back to action selection")
            continue

        auto_remove_bundles = []
        if chosen_action not in {"remove", "purge"}:
            auto_remove_bundles = _auto_remove_conflicting_installed_bundles(
                selected,
                plugins_dir,
                context=interaction_context,
            )

        print("Selected:")
        for row in selected:
            print(f"- {row['bundle']} [{row['status']}]")
        if auto_remove_bundles:
            print("Will auto-remove conflicting installed bundle(s):")
            for b in auto_remove_bundles:
                print(f"- {b}")
        if not yes:
            confirm = _ask("Apply selected plugins? [y/N]: ").strip().lower()
            if confirm not in {"y", "yes"}:
                print("Cancelled, back to action selection")
                continue
        break

    action = chosen_action

    if publication is not None:
        package_uids = {row.get("package_uid") for row in selected}
        if package_uids != publication.packages.keys() or _cluster_plugin_required(config):
            raise RuntimeError("registered_plugin_selection_mismatch")
        if action != "remove":
            prepared = []
            for row in selected:
                archive = publication.packages[row["package_uid"]]
                if archive is None:
                    raise RuntimeError("registered_plugin_artifact_unavailable")
                archive_path, archive_url = archive
                prepared.append({**row, "_prepared_archive": archive_path, "_prepared_archive_url": archive_url})
            selected = prepared

    rows_by_bundle = {
        str(row.get("bundle", "")).strip(): row
        for row in rows
        if str(row.get("bundle", "")).strip()
    }
    if _cluster_plugin_required(config):
        return _run_cluster_plugin_operation(
            config=config,
            install=install,
            install_root=install_root,
            manifest_dir=manifest_dir,
            fallback_ip=fallback_ip,
            action=action,
            selected=selected,
            auto_remove_bundles=auto_remove_bundles,
            rows_by_bundle=rows_by_bundle,
            operation_id=operation_id,
            expected_packages=expected_packages,
        )

    changed = _apply_plugin_file_changes(
        config=config,
        install=install,
        install_root=install_root,
        manifest_dir=manifest_dir,
        fallback_ip=fallback_ip,
        action=action,
        selected=selected,
        auto_remove_bundles=auto_remove_bundles,
        rows_by_bundle=rows_by_bundle,
        run_post_steps=True,
        operation_id=operation_id,
    )
    if changed:
        print("Plugins applied and post-steps completed")
    else:
        print("No plugin changes required")
    return 0


def _terminal_plugin_apply_result(output: str) -> dict[str, Any] | None:
    prefix = "MCD_PLUGIN_APPLY_RESULT="
    for raw in reversed(str(output or "").splitlines()):
        line = raw.strip()
        if not line.startswith(prefix):
            continue
        try:
            payload = json.loads(line[len(prefix):])
        except (TypeError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and payload.get("schema") == _PLUGIN_APPLY_RESULT_SCHEMA
            and payload.get("operation") == "plugin_apply"
            and payload.get("event") == "completed"
            and payload.get("terminal") is True
        ):
            return payload
    return None


def _plugin_operation_terminal_payload(
    *,
    operation_id: str,
    instance_uid: str,
    plugin_uids: list[str],
    package_uids: list[str],
    action: str,
    status: str,
    rc: int,
    terminal: dict[str, Any] | None = None,
    error_code: str = "",
    error: str = "",
) -> dict[str, Any]:
    terminal_payload = terminal if isinstance(terminal, dict) else {}
    selected = terminal_payload.get("selected")
    inventory = terminal_payload.get("inventory")
    preflight_no_write = not terminal_payload and error_code in {
        "plugin_machine_root_forbidden",
        "plugin_instance_uid_must_be_bare",
        "plugin_instance_uid_invalid",
        "plugin_operation_id_invalid",
        "plugin_uid_invalid",
        "package_uid_invalid",
        "plugin_action_invalid",
        "plugin_instance_uid_not_found",
    }
    files_applied: bool | None
    if "files_applied" in terminal_payload:
        files_applied = bool(terminal_payload.get("files_applied"))
    elif preflight_no_write:
        files_applied = False
    else:
        files_applied = None
    post_step_status = str(
        terminal_payload.get("post_step_status")
        or ("not_started" if preflight_no_write else "unknown")
    )
    cache_inventory_confirmed = (
        bool(terminal_payload.get("cache_inventory_confirmed"))
        if "cache_inventory_confirmed" in terminal_payload
        else (False if preflight_no_write else None)
    )
    container_bootstrap_verified = (
        bool(terminal_payload.get("container_bootstrap_verified"))
        if "container_bootstrap_verified" in terminal_payload
        else (False if preflight_no_write else None)
    )
    terminal_claims_success = (
        str(terminal_payload.get("overall_status") or "") == "success"
        and int(terminal_payload.get("rc") or 0) == 0
    )
    contradictory_failure = status != "success" and terminal_claims_success
    if status == "success":
        execution_state = "confirmed_success"
        partial_state: bool | None = False
        rollback_status = "not_required"
        manual_recovery_required = False
        state_confirmation_required = False
    elif preflight_no_write:
        execution_state = "preflight_no_write"
        partial_state = False
        rollback_status = "not_required"
        manual_recovery_required = False
        state_confirmation_required = False
    elif contradictory_failure or files_applied is None:
        execution_state = "failure_state_unknown"
        partial_state = None
        rollback_status = "unknown"
        manual_recovery_required = True
        state_confirmation_required = True
    elif files_applied and post_step_status != "success":
        execution_state = "partial_failure"
        partial_state = True
        rollback_status = "not_attempted"
        manual_recovery_required = True
        state_confirmation_required = True
    else:
        execution_state = "post_step_failure_without_filesystem_change"
        partial_state = False
        rollback_status = "not_required"
        manual_recovery_required = True
        state_confirmation_required = True
    payload: dict[str, Any] = {
        "schema": _PLUGIN_OPERATION_RESULT_SCHEMA,
        "operation": "plugin_apply",
        "operation_id": operation_id,
        "instance_uid": canonical_instance_uid(instance_uid),
        "plugin_uids": list(plugin_uids),
        "package_uids": list(package_uids),
        "action": action,
        "terminal": True,
        "status": status,
        "rc": int(rc),
        "selected": list(selected) if isinstance(selected, list) else [],
        "inventory": list(inventory) if isinstance(inventory, list) else [],
        "files_applied": files_applied,
        "filesystem_changed": files_applied,
        "post_step_status": post_step_status,
        "cache_inventory_confirmed": cache_inventory_confirmed,
        "container_bootstrap_verified": container_bootstrap_verified,
        "execution_state": execution_state,
        "partial_state": partial_state,
        "rollback_status": rollback_status,
        "manual_recovery_required": manual_recovery_required,
        "state_confirmation_required": state_confirmation_required,
        "automatic_replay_allowed": False,
        "error_code": str(error_code or ""),
        "error": str(error or terminal_payload.get("error") or ""),
        "mcd_version": __version__,
    }
    if terminal_payload.get("catalog_sha256"):
        payload["catalog_sha256"] = str(terminal_payload.get("catalog_sha256"))
    if action == "auto" and package_uids:
        selected_package_uids = {
            str(row.get("package_uid") or "").strip().lower()
            for row in payload["selected"]
            if isinstance(row, dict) and str(row.get("package_uid") or "").strip()
        }
        payload["policy_skipped_package_uids"] = sorted(
            package_uid
            for package_uid in package_uids
            if package_uid not in selected_package_uids
        )
    canonical = json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    payload["receipt_sha256"] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return payload


def run_plugins_machine(
    *,
    config: AgentConfig,
    instance_uid: str,
    plugin_uids: list[str] | None,
    package_uids: list[str] | None = None,
    action: str,
    operation_id: str,
    legacy_root: str | None = None,
    expected_packages: dict[str, str] | None = None,
    expected_root: str | None = None,
    publication: PreparedPluginPublication | None = None,
) -> int:
    """Run the existing local plugin transaction and expose one terminal receipt.

    This is the MCC/automation boundary.  Human output and the legacy v1
    progress callback stay local to the captured execution; callers receive
    exactly one host-independent, bare-UID result after the transaction ends.
    """
    raw_instance_uid = str(instance_uid or "").strip()
    safe_instance_uid = canonical_instance_uid(raw_instance_uid)
    normalized_uids = sorted({
        _normalize_plugin_uid(value)
        for value in (plugin_uids or [])
        if _normalize_plugin_uid(value)
    })
    normalized_package_uids = sorted({
        _normalize_plugin_uid(value)
        for value in (package_uids or [])
        if _normalize_plugin_uid(value)
    })
    normalized_action = _normalize_action(action)
    normalized_operation_id = str(operation_id or "").strip()
    terminal: dict[str, Any] | None = None
    error_code = ""
    error = ""
    rc = 1
    captured = io.StringIO()

    try:
        if str(legacy_root or "").strip():
            raise ValueError("plugin_machine_root_forbidden")
        normalized_selector = canonical_instance_uid(raw_instance_uid)
        if (
            not normalized_selector
            or raw_instance_uid.count("@") > 1
            or ("@" in raw_instance_uid and not raw_instance_uid.split("@", 1)[1])
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", normalized_selector)
        ):
            raise ValueError("plugin_instance_uid_invalid")
        if not _PLUGIN_OPERATION_ID_RE.fullmatch(normalized_operation_id):
            raise ValueError("plugin_operation_id_invalid")
        if not normalized_uids:
            raise ValueError("plugin_uid_invalid")
        if any(not _valid_plugin_uid(value) for value in normalized_uids):
            raise ValueError("plugin_uid_invalid")
        if any(not _valid_plugin_uid(value) for value in normalized_package_uids):
            raise ValueError("package_uid_invalid")
        if normalized_action not in {"auto", "install", "update", "reinstall", "remove", "purge"}:
            raise ValueError("plugin_action_invalid")

        install = _select_install_with_db(config, raw_instance_uid)
        actual_uid = canonical_instance_uid(str(getattr(install, "instance_uid", "") or ""))
        if not actual_uid:
            raise ValueError("plugin_instance_uid_not_found")
        if expected_root is not None and (install.root != expected_root or actual_uid != normalized_selector):
            raise ValueError("plugin_instance_binding_changed")
        safe_instance_uid = actual_uid

        with redirect_stdout(captured):
            rc = run_plugins_interactive(
                config=config,
                root=actual_uid,
                selection=None,
                bundles=None,
                plugin_uids=normalized_uids,
                package_uids=normalized_package_uids,
                action=normalized_action,
                no_color=True,
                yes=True,
                operation_id=normalized_operation_id,
                **({"expected_packages": expected_packages} if expected_packages is not None else {}),
                **({"publication": publication} if publication is not None else {}),
                **({"expected_root": expected_root} if expected_root is not None else {}),
            )
        terminal = _terminal_plugin_apply_result(captured.getvalue())
        if terminal is None:
            error_code = "plugin_terminal_receipt_missing"
            error = "MCD plugin transaction ended without a terminal receipt"
            rc = 1
        elif int(terminal.get("rc") or 0) != 0 or terminal.get("overall_status") != "success":
            error_code = "plugin_operation_failed"
            error = str(terminal.get("error") or "plugin operation failed")
            rc = int(terminal.get("rc") or 1)
    except Exception as exc:
        terminal = terminal or _terminal_plugin_apply_result(captured.getvalue())
        error = str((terminal or {}).get("error") or exc)
        error_code = error if re.fullmatch(r"plugin_[a-z0-9_]+", error) else "plugin_operation_failed"
        rc = int((terminal or {}).get("rc") or 1)

    success = rc == 0 and terminal is not None and terminal.get("overall_status") == "success"
    payload = _plugin_operation_terminal_payload(
        operation_id=normalized_operation_id,
        instance_uid=safe_instance_uid,
        plugin_uids=normalized_uids,
        package_uids=normalized_package_uids,
        action=str(normalized_action or action or ""),
        status="success" if success else "failed",
        rc=0 if success else max(1, int(rc)),
        terminal=terminal,
        error_code="" if success else error_code,
        error="" if success else error,
    )
    print(
        _PLUGIN_OPERATION_RESULT_PREFIX
        + json.dumps(payload, ensure_ascii=True, sort_keys=True, separators=(",", ":")),
        flush=True,
    )
    return 0 if success else 1


def datetime_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()
