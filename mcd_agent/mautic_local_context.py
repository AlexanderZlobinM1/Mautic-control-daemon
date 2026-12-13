"""Read-only local identity and independently resolved Composer layout."""
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
import copy
import re

from mcd_agent.discovery import discover_mautic
from mcd_agent.mautic_patch_fact_binding import _select_instance, discover_execution_context
from mcd_agent.mautic_root_mapping import discover_root_mapping
from mcd_agent.mautic_version_cache import read_mautic_version_evidence_read_only


def observed_health_url(install):
    """Keep the observed app scheme, port and base path in its normal cache."""
    site_url = getattr(install, "site_url", None)
    if site_url is None:
        return (getattr(install, "mautic_context", None) or {}).get("health_url")
    try:
        parsed = urlsplit(site_url)
        domain = str(install.primary_domain or "").lower().rstrip(".")
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or domain and parsed.hostname.lower().rstrip(".") != domain
                or ".." in parsed.path.split("/")):
            return None
        parsed.port  # Reject a malformed observed port.
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/") + "/s/login", "", ""))
    except (ValueError, TypeError):
        return None


def observe_inventory_context(install):
    """Record selected facts during ordinary inventory observation, without a scan.

    Discovery already supplied the identity and DB layout. Reuse its selected
    record and the existing bounded layout/version readers; never rediscover the
    host merely to construct the cache entry.
    """
    if str(install.runtime or "host") != "host":
        return None
    try:
        mapping = discover_root_mapping(install.root)
        evidence = read_mautic_version_evidence_read_only(mapping["project_root"])
        prefix = install.db.table_prefix if install.db is not None else None
        if (evidence.get("source") != "static_metadata" or not evidence.get("version")
                or not isinstance(prefix, str) or prefix and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", prefix)):
            return None
        value = dict(schema="mcd-mautic-local-context-v2",
            context=dict(local_instance_uid=install.instance_uid,
                application_root=str(Path(mapping["project_root"]) / mapping["application_root_relative"]),
                table_prefix=prefix),
            layout={key: mapping[key] for key in ("project_root", "application_root_relative", "console_relative_path")},
            source_version=evidence["version"], version_evidence_source="static_metadata")
        health_url = observed_health_url(install)
        if health_url:
            value["health_url"] = health_url
        from mcd_agent.install_readiness import observed_executable_path
        composer_bin = observed_executable_path("composer")
        if composer_bin:
            value["composer_bin"] = composer_bin
        return value
    except (OSError, ValueError, RuntimeError):
        return None


def cached_local_context(install):
    """Read and validate the existing inventory snapshot; perform no discovery."""
    value = getattr(install, "mautic_context", None)
    if not isinstance(value, dict) or value.get("schema") != "mcd-mautic-local-context-v2":
        raise ValueError("cached_instance_context_unavailable")
    context, layout = value.get("context"), value.get("layout")
    if not isinstance(context, dict) or not isinstance(layout, dict):
        raise ValueError("cached_instance_context_invalid")
    project = layout.get("project_root")
    relative, console = layout.get("application_root_relative"), layout.get("console_relative_path")
    if (not isinstance(project, str) or not Path(project).is_absolute()
            or str(Path(project)) != project or ".." in Path(project).parts
            or str(Path(project).resolve()) != project
            or relative not in {".", "docroot", "public"}
            or console not in {"bin/console", "docroot/bin/console", "public/bin/console"}):
        raise ValueError("cached_instance_context_invalid")
    application = str(Path(project) / relative)
    prefix = context.get("table_prefix")
    if (context.get("local_instance_uid") != install.instance_uid
            or context.get("application_root") != application
            or install.root not in {project, application}
            or str(Path(project) / console) != install.console_path
            or not isinstance(prefix, str) or prefix and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", prefix)
            or install.db is not None and install.db.table_prefix != prefix):
        raise ValueError("cached_instance_context_binding_mismatch")
    from mcd_agent.mautic_version_cache import read_cached_mautic_version
    result = copy.deepcopy(value)
    result["source_version"] = read_cached_mautic_version(install.root) or value.get("source_version")
    if not isinstance(result["source_version"], str) or not re.fullmatch(r"\d+\.\d+\.\d+", result["source_version"]):
        raise ValueError("cached_instance_version_unavailable")
    return result


def load_cached_install(config, *, instance_uid=None, root=None):
    """Select one active inventory entry. A missing cache never triggers a scan."""
    from mcd_agent.inventory import InstanceInventory
    from mcd_agent.instance_uid import canonical_instance_uid
    with InstanceInventory(config.state_db_path, read_only=True) as inventory:
        installs = inventory.list_instances()
    matches = []
    for install in installs:
        if instance_uid is not None and canonical_instance_uid(install.instance_uid) != canonical_instance_uid(instance_uid):
            continue
        if root is not None and install.root != root:
            try:
                context = cached_local_context(install)
            except ValueError:
                continue
            if root not in {context["context"]["application_root"], context["layout"]["project_root"]}:
                continue
        matches.append(install)
    if len(matches) != 1:
        raise ValueError("cached_instance_not_current_or_ambiguous")
    return matches[0]


def read_local_context(config, *, root):
    path = Path(root)
    if not path.is_absolute() or path.is_symlink() or str(path.resolve()) != root:
        raise ValueError("scenario_context_canonical_root_required")
    mapping = discover_root_mapping(root)
    application_root = str(Path(mapping["project_root"]) / mapping["application_root_relative"])
    installs = discover_mautic(config.discovery_roots, config.exclude_path_contains,
        config.supported_mautic_majors, config.custom_instances)
    inst, application = _select_instance(installs, root)
    if str(getattr(inst, "runtime", "host") or "host") != "host" or str(application) != application_root:
        raise ValueError("scenario_context_selected_root_mismatch")
    context = discover_execution_context(config, inst)
    if not isinstance(context, dict) or context.get("application_root") != application_root:
        raise ValueError("scenario_context_discovery_mismatch")
    uid, prefix = context.get("instance_uid"), context.get("table_prefix")
    if type(uid) is not str or not uid or type(prefix) is not str:
        raise ValueError("scenario_context_identity_missing")
    evidence = read_mautic_version_evidence_read_only(mapping["project_root"])
    if evidence.get("source") != "static_metadata":
        raise ValueError("scenario_context_static_version_required")
    return dict(schema="mcd-mautic-local-context-v2",
        context=dict(local_instance_uid=uid, application_root=application_root, table_prefix=prefix),
        layout={key: mapping[key] for key in ("project_root", "application_root_relative", "console_relative_path")},
        source_version=evidence["version"], version_evidence_source="static_metadata")
