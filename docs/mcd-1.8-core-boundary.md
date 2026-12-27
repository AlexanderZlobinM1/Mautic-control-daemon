# MCD 1.8 core and component boundary

MCD 1.8 changes the package boundary, not merely its distribution format. The
main `mcd-agent` package contains only the distro-neutral task scheduler core.
It does not contain implementations of Mautic, host, backup, plugin, reporting,
commercial or infrastructure operations.

## Services and update ownership

The scheduler core and the communications daemon run as separate services.
The daemon serves authenticated HTTPS, receives events and delivers config
changes, facts, progress and receipts to MCC. Both the daemon and local CLI
submit typed requests through the same permission-checked Unix socket.
The core has one durable task store and continues local scheduling while the
daemon or MCC is unavailable. Installed providers plan domain-specific
work locally and use the core's task lifecycle. Providers need no individual
always-running services.

The core discovers installed plugins and invokes their typed operations
through the same task executor. The updater installs and updates each plugin
from an independently versioned artifact. Wazuh integration is optional and
has its own external plugin source and package. Backup work uses a separate
provider and execution lane, with one scheduler and task store for scheduled
and manual runs.

For the external-component catalog, `descriptor_schema: mcd-external-plugin-v1`
opts a published component into typed plugin dispatch. The management command
`mcd-cli external-component sync --identity <id>` activates the selected
component. API `external-plugin` and CLI `external-component invoke
--installed-only` use the active local revision. The dispatcher neither
downloads nor activates a revision during these calls. Each declared operation
is described in capabilities only while its installed component is valid.

The updater is a separate application. Its package owns the system-Python
entrypoint, the timer and the boot recovery service. It submits no scheduler
tasks. Activation uses the local source and admission leases. Backup work
holds provider leases that prevent a switch while the backup is active.
Ordinary Mautic workers keep their existing process ownership during the switch.
It stages and checks component versions independently of either service.
Compatible components can change individually. A dependency change activates
the required compatible set together. The updater journals the switch before
activation and can roll back from locally retained packages even when both
services and the network are unavailable. A stable launcher also keeps the
previous updater runnable if self-update fails. Config and task state live
outside the replaceable package set.

## What remains in the main package

The core accepts typed tasks and owns only their lifecycle:

1. durable task storage, queues, lanes and claims;
2. generic priority and budget policy expressed by task metadata;
3. deduplication, idempotency, retry and terminal state;
4. process launch, supervision, restart reconciliation and re-adoption;
5. structured progress, real-activity liveness and watchdog decisions;
6. receipts, evidence and task status readback;
7. discovery and validation of installed task-provider contracts.

Component names, operation names and payloads are opaque identifiers/data to
the core. The core must not branch on `campaign`, `segment`, `backup`, `nginx`,
`plugin`, `Mautic`, Debian, Red Hat or another product/OS concept.

Priority, superpriority, dedicated lanes and budget exemption remain available
as generic scheduler mechanics. Which campaign, segment or other domain object
is converted into such a task is decided by an external component. Therefore
the 1.8 core preserves proven scheduling guarantees without retaining domain
algorithms in the main package.

## What moves outside the main package

Every domain implementation is an independently versioned component or plugin,
including:

- Mautic command planning and execution;
- campaign, segment, import and periodic-job discovery/planning;
- installation, upgrade, migration, backup and restore;
- Mautic plugin inventory and plugin operations;
- Nginx, PHP, database, mail, security and other host-service operations;
- reports, diagnostics and commercial/control-plane adapters;
- MCC and Portal transports beyond the neutral task-ingress/status interfaces;
- native package-manager integration and MCD update orchestration.

An external provider receives one versioned task envelope, reports structured
progress and returns one terminal receipt. It does not create another scheduler,
task store, retry engine or receipt authority. The main package remains the sole
task-lifecycle engine.

## Distro-specific providers

Executable providers are built and accepted separately for each supported
distro family. Debian-family hosts install DEB providers from the APT repository
on `repo.sales-snap.com`; Red Hat-family hosts install RPM providers from the
corresponding repository on the same host. Other distributions follow the same
model through their native repository format.

There is no implicit fallback from Debian to Red Hat, from Red Hat to Debian, or
from an unknown distro to a generic executable provider. A provider declares its
task-contract version, component identity, implementation version and exact
distro family. Missing, duplicate or incompatible providers fail before task
mutation. Common source code may be shared internally, but installable artifacts,
dependencies and acceptance evidence remain family-specific.

Hardware/workload profile values may remain universal data. Their OS-specific
application belongs to the selected family provider; the scheduler core neither
calculates provider formulas nor knows paths, owners, service names or config
layouts.

## Compatibility and cutover

This contract does not authorize deleting behavior from the maintained 1.7
line. Extraction is performed operation by operation behind the existing task
lifecycle, with result/receipt parity and restart-recovery regression coverage.
The old in-package implementation is removed only after its external provider
passes direct and MCD-driven execution for every supported family.

MCD 1.8 may be declared only when a built main-package artifact audit proves
that it contains the scheduler core and contracts only, and contains no domain
or distro implementation. The machine-readable source of this boundary is
`etc/mcd-1.8-package-boundary.toml`.

## Current extraction and release gate

The scheduler component built as `1.8.0a6` owns SQLite connection policy,
task rows and bound requests, local process launch, running-row
reconciliation and its receipt, round-robin ordering, slot arithmetic and
the manual queue's FIFO and durable dispatch outcome. It also owns running
attempt registration, priority-lane reservations and cooldowns, process ownership
and signalling, the final check-and-spawn under the update admission lease,
and the shared watchdog progress lease and confirmation window. The Mautic
component owns campaign and segment ranking, campaign progress queries, import
monitor classification, retry cadence, provider lane membership, logical worker
identities and workload limits. It also owns the existing MySQL-hybrid task-store
adapter and retains compatibility reports and archive retention for that adapter.
The compatibility `TaskStore` delegates its SQLite path to this component.
The native Mautic API queue adapter opens the same durable store directly.
The wheel build audits the core's import boundary. Queue binding,
re-adoption and receipt compatibility are exercised through the existing
dispatcher regression tests.

The `scheduler-core-v1` runtime layout builds `mcd-agent` from the core package
and installs the management commands and Mautic dispatcher in a separate
`mcd-runtime-provider` wheel. The core drives provider cycles through the
installed `mcd.task_providers.v1` entry point. Missing or duplicate providers
fail startup. The provider plans operations against existing managed instances.
Installing MCD does not deploy a Mautic instance.

APT installs the compatible base service and selects the scheduler-core
`ExecStart` in the activation drop-in after the new package is present. The
activation journal restores the previous drop-in, installed wheels and console
wrappers on rollback. The registered API and updater remain separate services.
The runtime-integrity check verifies the active scheduler process and the
installed core hash against the selected layout and manifest.

Release qualification requires native installation, in-place upgrade, bridge
replay and rollback with the exact pins. It also checks the existing CLI and
provider paths, including ordinary and super-priority traffic, durable state
and the hybrid backend. The canonical source and its immutable artifacts are
verified before the public pilot.
