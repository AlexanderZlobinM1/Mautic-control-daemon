# MCC initial installation on Ubuntu

The kit targets one Ubuntu release and architecture. The initial matrix is
Ubuntu 24.04 with Python 3.12 and Ubuntu 22.04 with Python 3.10. Build separate
immutable kits for each selected release and architecture so the offline
runtime wheelhouse matches the system interpreter.

`tools/build-ubuntu-initial-kit.py` requires the exact runtime archive,
internal manifest and registration provider digests. The install archive
contains `initial-host-install.sh`, an exact set covered by `SHA256SUMS`,
`deployment.json`, the runtime and registration provider, the runtime
installer, the initial TOML and the `mcd.service` unit.

MCC verifies the outer SHA-256 before extraction and invokes
`/bin/bash <absolute-extracted-path>/initial-host-install.sh` as root. The
installer validates the OS, interpreter and complete local payload before
APT installs anything. It stages the Ubuntu dependencies, verifies the
runtime, initializes `/opt/mcd/etc/mcd.toml` and the managed venv, then
starts `mcd.service` and reads strict runtime health. It refuses to replace
an existing MCD runtime or unit. First enrollment remains a separate step
through the packaged registration provider with the one-time proof on a
private stdin pipe.

After enrollment, MCC provisions and verifies the dedicated A record. The
provider uses the existing Nginx with its own vhost and certificate. The
existing Mautic directories, site definitions and certificates are outside
the initial install payload. Existing Nginx traffic shares port 443, and
the provider claims only the assigned hostname after config validation.

Use the public pilot to establish that its published IPv4 is present on a
local interface, HTTPS from MCC reaches the assigned endpoint, and the same
host can make outbound HTTPS calls to MCC. Verify both the existing site's
HTTPS and agent readbacks after activation, plus the renewal timer and the
served certificate's new identity after an actual renewal. Body-level
registration readiness requires MCC's authenticated `health`, `identity`
and `capabilities` calls through the public name.

An initial kit inherits the runtime version and build status in
`deployment.json`. Pilot and compatibility fixtures remain outside the MCC
production release manifest. Production `1.8.0` additionally requires the
core-only package boundary and its provider parity evidence.
