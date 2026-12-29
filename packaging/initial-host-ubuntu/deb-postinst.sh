#!/bin/sh
set -eu

[ "$1" = configure ] || exit 0
payload=/usr/lib/mcd-initial-host
bridge=/usr/lib/mcd-runtime-updater/mcd_runtime_bootstrap.py
root=/opt/mcd
target='@VERSION@'
archive_sha='@ARCHIVE_SHA@'
manifest_sha='@MANIFEST_SHA@'
owner_file=$root/etc/runtime-update-owner

install -d -m 0700 /run/mcd-initial-host
exec 9>/run/mcd-initial-host/install.lock
flock -n 9
if [ "${MCD_APT_ADOPT_CURRENT:-}" = 1 ]; then
    /usr/bin/python3 -I /usr/lib/mcd-runtime-updater/mcd_runtime_apt.py \
        --verify-adoption "$target" "$archive_sha" "$manifest_sha"
    systemctl is-active --quiet mcd.service
    "$root/venv/bin/mcd-cli" health --config "$root/etc/mcd.toml" --json
    exit 0
fi
if [ ! -e "$root" ] && [ ! -L "$root" ]; then
    /usr/bin/python3 -I "$bridge" --install-dir "$root" \
        --archive "$payload/runtime.tar.gz" --initialize-from-config "$payload/initial-mcd.toml" \
        --expected-target "$target" --expected-archive-sha256 "$archive_sha" \
        --expected-manifest-sha256 "$manifest_sha" --json
else
    # dpkg may retry configure after the runtime was installed but before its
    # units started. Resume only if the active payload matches the package.
    if /usr/bin/python3 -I - "$root" "$target" "$archive_sha" "$manifest_sha" <<'PY'
import hashlib
import json
from pathlib import Path
import sys

root, target, archive_sha, manifest_sha = sys.argv[1:]
base = Path(root)
value = json.loads((base / "var" / "runtime-bootstrap-receipt.json").read_text())
expected = {"status": "success", "target": target,
            "archive_sha256": archive_sha, "manifest_sha256": manifest_sha}
manifest = base / "runtime" / "mcd-runtime-manifest.json"
if (any(value.get(key) != expected_value for key, expected_value in expected.items())
        or hashlib.sha256(manifest.read_bytes()).hexdigest() != manifest_sha):
    raise SystemExit(1)
PY
    then
        :
    elif [ -n "${2:-}" ] && [ -f "$owner_file" ] && [ "$(cat "$owner_file")" = apt ]; then
        /usr/bin/mcd-runtime-updater --recover-pending
        set --
        if [ -n "${MCD_APT_BACKUP_LEASE_OWNER:-}" ]; then
            set -- "--backup-lease-owner" "$MCD_APT_BACKUP_LEASE_OWNER"
        fi
        /usr/bin/python3 -I "$bridge" --install-dir "$root" \
            --archive "$payload/runtime.tar.gz" --expected-target "$target" \
            --expected-archive-sha256 "$archive_sha" --expected-manifest-sha256 "$manifest_sha" \
            --custom-cache-dir "$root/var/custom" --companion-service mcd-api --durable-recovery --json "$@"
    else
        echo 'Installed MCD runtime does not match this package and APT does not own it' >&2
        exit 1
    fi
fi

if [ -e "$owner_file" ] && [ "$(cat "$owner_file")" != apt ]; then
    echo 'MCD runtime already has another update owner' >&2
    exit 1
fi
printf 'apt\n' > "$owner_file"
dropin=/etc/systemd/system/mcd.service.d/99-mcd-runtime-package.conf
if [ -f "$payload/scheduler-core.conf" ] && ! cmp -s "$payload/scheduler-core.conf" "$dropin"; then
    install -d -m 0755 "$(dirname "$dropin")"
    staged_dropin=$(mktemp "$(dirname "$dropin")/.scheduler-core.XXXXXX")
    trap 'rm -f -- "$staged_dropin"' 0
    install -m 0644 "$payload/scheduler-core.conf" "$staged_dropin"
    mv -fT -- "$staged_dropin" "$dropin"
    trap - 0
fi
systemctl daemon-reload
systemctl enable --now mcd.service mcd-updater.timer
systemctl is-active --quiet mcd.service
systemctl is-active --quiet mcd-updater.timer
# A just-started scheduler can briefly contend with the integrity probe.
for attempt in 1 2; do
    if "$root/venv/bin/mcd-cli" health --config "$root/etc/mcd.toml" --json; then
        exit 0
    fi
    sleep 2
done
exec "$root/venv/bin/mcd-cli" health --config "$root/etc/mcd.toml" --json
