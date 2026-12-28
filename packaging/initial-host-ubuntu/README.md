# MCC initial installation on Ubuntu

The APT package targets one Ubuntu release and architecture. The initial
acceptance target is Ubuntu 24.04 amd64 with Python 3.12. The runtime
wheelhouse must match the system interpreter and platform.

## First installation through APT

`tools/stage-ubuntu-initial-deb.py` stages `mcd-initial-host` and a separate
`mcd-runtime-updater` at its own version. Build the DEBs with
`dpkg-deb --build --root-owner-group`. Publish both and the matching
`mcd-registration-nginx-debian` provider through the existing signed
`repo.sales-snap.com` APT distribution. Production uses that repository's
existing trust and package selection. After repository setup, MCC calls
`apt-get -y --no-install-recommends install mcd-initial-host=<version>`.
APT resolves the updater, registration provider and system dependencies in that
one transaction. The isolated package rehearsal supplies all three verified
local DEBs in the same `apt-get install` call. The updater is installed under
`/usr/lib/mcd-runtime-updater` and can be updated by APT independently of
the scheduler and registration provider. `/usr/bin/mcd-runtime-updater` is its
system-Python entrypoint for the timer and local `--recover-pending` action.

The Debian package checks the target platform and installs the pinned runtime
and units. Its configure step can resume after the runtime is present if
the local first-install receipt matches the same archive and manifest. It
starts the local scheduler and updater timer. Enrollment and activation still
use the registration provider and the private stdin proof after APT returns.

The 1.8 scheduler-core layout selects the standalone scheduler in a systemd
drop-in after the runtime installation succeeds. The update bridge journals
the previous drop-in with the installed package state. The runtime provider
loads inventory and runs typed work for existing instances. The DEBs contain
MCD and its local providers, with no Mautic installation step.

APT records itself as the runtime update owner in the local
`/opt/mcd/etc/runtime-update-owner` file. With updater 0.2.0 and enabled
automatic updates, the timer sends the registered catalog request with
`transport: "apt"`. MCC returns the exact version allowed by the host
policy. The updater downloads the current rollback package and that version
from the existing signed MCD source for the installed Ubuntu suite. It
requires each package's signed SHA-256 and exact package identity, rejects
a plan touching other packages, and rechecks the MCC admission before
installing that local DEB with APT. The DEB activates the runtime through
the same leased and journaled bridge. After an interrupted activation, the
updater reconciles dpkg with the runtime version recovered by the bridge and
keeps the staged packages until it confirms the result.

Standalone HTTPS-owned runtimes still use the registered archive and
manifest pins with the existing bridge. The initial template in future
core builds enables the updater with Approved policy. Explicit local
false/off remains disabled in either lane. The dynamic MCC catalog continues
to distribute scenarios, patches and operational artifacts independently
of APT.

## Historical compatibility QA kit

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
starts the local scheduler in `mcd.service` and enables `mcd-updater.timer`.
It reads strict runtime health and refuses to replace
an existing MCD runtime or unit. First enrollment remains a separate step
through the packaged registration provider with the one-time proof on a
private stdin pipe.

The API service sends registered telemetry independently of the scheduler.
The catalog updater and boot recovery run with the system Python from
`/opt/mcd/libexec`. The updater accepts only a newer stable target from the
registered MCC origin and passes the exact archive and inner manifest pins
to the runtime bridge. Local recovery uses the bridge's durable journal
and requires no agent virtual environment or MCC access.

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

## Existing agent upgrade acceptance

Use a separately assigned host for the upgrade case. Record the old runtime
and artifact hashes, service and strict health, host registration and instance
identities, and sanitized effective config with its digest before applying the
exact new archive. Capture the active PID plus process start identity, pending
request IDs, ordinary and super-priority lane state, and recent terminal
receipts. Keep secret values outside the acceptance evidence.

Use the existing pinned runtime bridge for the upgrade. After the normal
restart, verify the expected installed and running version and component
hashes. Compare the effective config and instance identities against the
baseline and account for each expected config schema change. Verify active
work re-adoption, request replay and terminal receipts, and exercise the same
permitted operation through both CLI and API. Recheck service health and the
registered HTTPS endpoint from MCC.

For rollback acceptance, demonstrate that the bridge restores the previous
runtime and managed package state after a failed activation. Compare the
restored health, configuration and durable queue with the baseline. Verify
that work from the failed attempt did not start a duplicate worker and that
the old runtime resumes its existing task ownership. A receipt that only
records a version switch leaves these checks pending.
