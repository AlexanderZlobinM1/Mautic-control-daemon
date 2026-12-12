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
    return fresh, upgrade
