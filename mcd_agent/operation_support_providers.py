"""Native handler declarations; this line has no scenario dependency."""
from mcd_agent.operation_support import NativeOperation


def native_operations():
    from mcd_agent.mautic_image_install import install_from_image
    required = [("image_ref", "--image-ref"), ("domain", "--domain"),
                ("php_version", "--php-version"), ("instance_uid", "--instance-uid"),
                ("instance_code", "--instance-code")]
    optional = [("certbot_dns_credential_ref", "--certbot-dns-credential-ref", "reference"),
                ("no_certbot", "--no-certbot", "boolean"),
                ("own_mail", "--own-mail", "boolean"),
                ("mail_profile_id", "--mail-profile-id", "string")]
    fresh = NativeOperation("mautic-image-install:fresh_install", install_from_image, {
        "tokens": ["mautic-image", "install"],
        "inputs": {"required": [{"name": name, "flag": flag, "type": "string"} for name, flag in required],
                   "optional": [{"name": name, "flag": flag, "type": kind} for name, flag, kind in optional]},
        "fixed_arguments": ["--yes", "--json"], "metadata_arguments": [],
    })
    from mcd_agent.mautic_upgrade import run_upgrade_apply
    upgrade = NativeOperation("mautic-upgrade:apply", run_upgrade_apply, {
        "tokens": ["mautic-upgrade", "apply"],
        "inputs": {"required": [{"name": "root", "flag": "--root", "type": "path"},
                                  {"name": "target", "flag": "--target", "type": "semver"}],
                   "optional": [{"name": name, "flag": flag, "type": kind} for name, flag, kind in (
                       ("backup", "--backup", "boolean"), ("allow_minor", "--allow-minor", "boolean"),
                       ("allow_major", "--allow-major", "boolean"),
                       ("allow_release_transition", "--allow-release-transition", "boolean"),
                       ("mcc_release_authorization_context_file", "--mcc-release-authorization-context-file", "path"),
                       ("mcc_release_authorization_context_sha256", "--mcc-release-authorization-context-sha256", "string"),
                       ("patch_plan_file", "--patch-plan-file", "path"),
                       ("patch_plan_sha256", "--patch-plan-sha256", "string"),
                       ("patch_run_id", "--patch-run-id", "string"),
                       ("prepared_target_file", "--prepared-target-file", "path"),
                       ("prepared_target_sha256", "--prepared-target-sha256", "string"))]},
        "fixed_arguments": ["--yes", "--json"], "metadata_arguments": []},
        scope="instance", runtime_operation="core-upgrade", instance_bindings={"root": "application_root"})
    from mcd_agent.operation_support_native_commands import native_mautic_operations
    return (fresh, upgrade, *native_mautic_operations(console_selector="root"), *_native_system_operations())


def _native_system_operations():
    from mcd_agent.cli import _run_permissions_fix
    from mcd_agent.backup import backup_instance_run
    from mcd_agent.instance_delete import delete_instance_artifacts
    from mcd_agent.instance_migrate import quiesce_migration_source, restore_migration_source, finalize_migration_source
    root = {"name":"root", "flag":"--root", "type":"path"}
    permissions = NativeOperation("mautic-permissions:fix", _run_permissions_fix, {
        "tokens":["permissions:fix"], "inputs":{"required":[root], "optional":[]},
        "fixed_arguments":[], "metadata_arguments":[]}, scope="instance",runtime_operation="filesystem-operations",instance_bindings={"root":"application_root"})
    backup = NativeOperation("mautic-backup:instance_run", backup_instance_run, {
        "tokens":["backup","instance-run"], "inputs":{"required":[root],"optional":[]},
        "fixed_arguments":["--json"],"metadata_arguments":[]},scope="instance",runtime_operation="backup",instance_bindings={"root":"application_root"})
    delete = NativeOperation("mautic-delete:delete", delete_instance_artifacts, {
        "tokens":["instance-delete"], "inputs":{"required":[root,{"name":"instance_uid","flag":"--instance-uid","type":"string"},{"name":"domain","flag":"--domain","type":"string"}], "optional":[{"name":"instance_code","flag":"--instance-code","type":"string"}]+[
            {"name":name,"flag":"--"+name.replace("_","-"),"type":"boolean"}
            for name in ("delete_files","delete_vhost","delete_db","yes","dry_run")]},
        "fixed_arguments":["--json","--instance-state","artifact"],"metadata_arguments":[]},scope="instance",runtime_operation="filesystem-operations",instance_bindings={"root":"application_root","instance_uid":"instance_uid","instance_code":"_instance_code","domain":"primary_domain"},instance_profiles=("artifact",),include_retired=True)
    migration=[]
    for capability, handler in (("source_quiesce",quiesce_migration_source),("source_restore",restore_migration_source),("source_finalize",finalize_migration_source)):
        migration.append(NativeOperation("instance-migration:"+capability,handler,{
            "tokens":["instance-migrate",capability.replace("_","-")],
            "inputs":{"required":[root]+[{"name":name,"flag":"--operation-id" if name=="run_id" else "--"+name.replace("_","-"),"type":"string"} for name in ("instance_uid","instance_code","domains_json","run_id")],"optional":[]},
            "fixed_arguments":["--json"],"metadata_arguments":[]},scope="instance",runtime_operation="migration-source",instance_bindings={"root":"application_root","instance_uid":"instance_uid"}))
    return permissions, backup, delete, *migration
