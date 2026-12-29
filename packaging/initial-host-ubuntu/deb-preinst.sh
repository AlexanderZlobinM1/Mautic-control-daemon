#!/bin/sh
set -eu

. /etc/os-release
if [ "$ID" != ubuntu ] || [ "$VERSION_ID" != '@UBUNTU@' ] || [ "$(dpkg --print-architecture)" != '@ARCH@' ]; then
    echo 'MCD package does not match this Ubuntu release and architecture' >&2
    exit 1
fi
if [ "$1" = upgrade ]; then
    if [ ! -f /opt/mcd/etc/runtime-update-owner ] || [ "$(cat /opt/mcd/etc/runtime-update-owner)" != apt ]; then
        echo 'MCD does not have an existing APT-owned runtime' >&2
        exit 1
    fi
fi
if [ "${MCD_APT_ADOPT_CURRENT:-}" = 1 ]; then
    [ "$1" = install ] || { echo 'MCD adoption requires an existing standalone runtime' >&2; exit 1; }
    exec /usr/bin/python3 -I /usr/lib/mcd-runtime-updater/mcd_runtime_apt.py \
        --verify-adoption '@VERSION@' '@ARCHIVE_SHA@' '@MANIFEST_SHA@'
fi
if [ "$1" = install ] && { [ -e /opt/mcd ] || [ -L /opt/mcd ] || [ -e /etc/systemd/system/mcd.service ]; }; then
    echo 'MCD first installation requires a fresh managed root and unit' >&2
    exit 1
fi
