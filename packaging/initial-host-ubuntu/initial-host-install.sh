#!/bin/bash
set -euo pipefail

if [[ $# != 0 || $EUID != 0 ]]; then
    echo 'initial-host-install.sh requires root and accepts no arguments' >&2
    exit 2
fi

bundle=$(cd -- "$(dirname -- "$0")" && pwd -P)
cd -- "$bundle"
members=(initial-host-install.sh deployment.json runtime.tar.gz mcd-runtime-manifest.json
    mcd_runtime_bootstrap.py mcd_runtime_updater.py mcd-registration-nginx-debian.deb initial-mcd.toml mcd.service
    mcd-updater.service mcd-updater.timer mcd-updater-recover.service)
for artifact in SHA256SUMS "${members[@]}"; do
    if [[ ! -f $artifact || -L $artifact ]]; then
        echo "invalid bundle member: $artifact" >&2
        exit 2
    fi
done
if ! diff -q <(printf '%s\n' "${members[@]}" | sort) \
    <(sed -nE 's/^[0-9a-f]{64}  ([A-Za-z0-9._-]+)$/\1/p' SHA256SUMS | sort) >/dev/null \
    || [[ $(wc -l < SHA256SUMS) -ne ${#members[@]} ]]; then
    echo 'initial install checksum manifest has an unexpected payload set' >&2
    exit 2
fi
sha256sum --strict --check --status SHA256SUMS

. /etc/os-release
if [[ $ID != ubuntu || ( $VERSION_ID != 24.04 && $VERSION_ID != 22.04 ) ]]; then
    echo 'initial install supports Ubuntu 24.04 and 22.04' >&2
    exit 2
fi

target=$(/usr/bin/python3 -I - "$VERSION_ID" "$(dpkg --print-architecture)" <<'PY'
import json
import sys

with open("deployment.json", encoding="utf-8") as handle:
    release = json.load(handle)
if release.get("schema") != "mcd-initial-ubuntu-deployment-v1":
    raise SystemExit("unsupported deployment manifest")
if (release.get("ubuntu_version"), release.get("architecture")) != tuple(sys.argv[1:]):
    raise SystemExit("deployment manifest does not match the host OS and architecture")
if release.get("python_minor") != ".".join(map(str, sys.version_info[:2])):
    raise SystemExit("deployment manifest does not match the host Python minor")
with open("mcd-runtime-manifest.json", encoding="utf-8") as handle:
    manifest = json.load(handle)
if manifest.get("version") != release.get("runtime_version"):
    raise SystemExit("deployment runtime version does not match the manifest")
print(release["runtime_version"])
PY
)

exec 9>/run/lock/mcd-initial-install.lock
flock -n 9
if [[ -e /opt/mcd || -L /opt/mcd || -e /etc/systemd/system/mcd.service || -L /etc/systemd/system/mcd.service ]]; then
    echo 'MCD is already present; initial installation requires a fresh host' >&2
    exit 2
fi
if [[ $(dpkg-deb -f mcd-registration-nginx-debian.deb Package) != mcd-registration-nginx-debian ]]; then
    echo 'unexpected registration provider package' >&2
    exit 2
fi

archive_identity=$(sha256sum runtime.tar.gz)
manifest_identity=$(sha256sum mcd-runtime-manifest.json)
runtime_install=(/usr/bin/python3 -I mcd_runtime_bootstrap.py --install-dir /opt/mcd
    --archive "$bundle/runtime.tar.gz" --initialize-from-config "$bundle/initial-mcd.toml"
    --expected-target "$target" --expected-archive-sha256 "${archive_identity%% *}"
    --expected-manifest-sha256 "${manifest_identity%% *}" --json)
"${runtime_install[@]}" --check-initial >&2

export DEBIAN_FRONTEND=noninteractive
apt_inputs=(python3-venv "$bundle/mcd-registration-nginx-debian.deb")
if ! apt-get -y --no-install-recommends --download-only install "${apt_inputs[@]}" >&2; then
    apt-get update >&2
    apt-get -y --no-install-recommends --download-only install "${apt_inputs[@]}" >&2
fi
apt-get -y --no-install-recommends install "${apt_inputs[@]}" >&2

"${runtime_install[@]}" >&2

install -D -m 0755 mcd_runtime_bootstrap.py /opt/mcd/libexec/mcd_runtime_bootstrap.py
install -m 0755 mcd_runtime_updater.py /opt/mcd/libexec/mcd_runtime_updater.py
install -m 0644 mcd.service /etc/systemd/system/mcd.service
install -m 0644 mcd-updater.service mcd-updater.timer mcd-updater-recover.service /etc/systemd/system/
systemctl daemon-reload >&2
systemctl enable --now mcd.service >&2
systemctl is-active --quiet mcd.service
systemctl enable --now mcd-updater.timer >&2
/opt/mcd/venv/bin/mcd-cli health --config /opt/mcd/etc/mcd.toml --json
