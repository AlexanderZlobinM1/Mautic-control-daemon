# MCD execution boundary

Target architecture: 1.7.0. This is a hard prohibition, not a recommendation.

Version boundary: external scenarios apply only to MCD 1.7 and later.
MCD 1.6 retains its native in-code implementation; never introduce a scenario
dependency or port the 1.7 external execution architecture into the 1.6 line.
Shared fixes preserve equivalent behavior and receipts across both lines.

Operation availability and dispatch follow the operator rule in
[PROJECT_TASK_ROUTING_v1.md:1264](/Users/azlobin/Documents/Projects/sales-snap-control-contracts/PROJECT_TASK_ROUTING_v1.md:1264).
Keep that routing contract authoritative; do not duplicate its matrix here.

MCD retains its own agent logic and launches direct Mautic commands/management
itself. Preserve scheduler, task queue, process supervision, progress, receipts
and working CLI/MCC/standalone/commercial behavior. Do not remove these under a
blanket interpretation of installation, upgrade or configuration.

System-dependent concrete actions belong to independently versioned external
wrapping distributed by MCC: OS packages/repositories, service provisioning,
OS-specific paths/owners, system config generators, hardware/profile matrices
and provider formulas. Generic retrieval/cache/integrity/execution remains MCD.
Compatibility entrypoints must preserve working arguments/results.

All Mautic bin/console commands, including doctrine:migrations:migrate, are
executed by MCD itself with its existing task/supervision/receipt semantics.
External compositions may request the existing MCD command operation at the
proper stage; they must not duplicate Mautic CLI implementation or semantics.
Repair of pre-existing broken upgrade/migration flows remains deferred.

The same external scripts and profiles must work directly with parameters and
through MCD. Only the output consumer differs. Manual execution does not require a daemon or Portal. An installed mcd-cli is
a legitimate prerequisite for direct Mautic operations. The script owns its
algorithm, ordering and algorithm-specific downloads; it invokes existing
mcd-cli direct Mautic operations, never bin/console itself and never recursively
dispatches its own composition. Do not duplicate Mautic CLI semantics in scripts.

DNS mutations belong exclusively to MCC. MCD and external scripts must not
perform DNS-01 mutations, call DNS provider APIs or own/receive DNS credentials.
They may report prerequisites and consume existing certificate references.

For the selected task, verify the complete required artifact/profile/component
closure before the first system mutation. Reuse matching cached bytes without
artifact GET/HEAD requests, including manually populated cache files. Offline
execution requires exact selected-task expected digests, not a live catalog,
a global latest version or transport provenance. Missing/corrupt required
objects fail concretely; unselected optional objects are irrelevant. Fetch
only missing/corrupt required objects when transport is available.

MCC remains distribution authority. Commercial transport uses the existing
MCD → Portal → MCC broker/cache; never give an MCC credential to a browser or
commercial agent. Add no separate engine, profile authority or security/key layer.

Do not declare or publish 1.7.0 until all forbidden system-dependent paths/callers are
externalized, external replacements are verified and direct/MCD execution of the
same artifact has passed. Keep remaining legacy paths explicitly pending.
Preserve working instances, immutable published history and unrelated changes.

Hardware profiles and HOST workload profiles are universal external data,
independent of distro/family. Keep their MCC authority and independent meanings;
cache one object by digest and reference it across family tasks. Do not duplicate
or version profile/matrix values under per-family trees. Configuration generators
are external family/distro blocks that consume those universal values. Reuse
identical generators; overrides contain only actual path/owner/layout differences.
Family first sync includes generators/scenarios and referenced universal objects,
not copied profile trees. Do not introduce profile formulas or new behavior while
extracting working mechanics. Pre-existing broken flows remain deferred.

Before registration the external non-Mautic installer may declare actual created
runtime facts through the existing inventory. After registration all Mautic
operations use stable UID only. Registration receipts reuse the existing job or
request operation ID; add no UUID ownership credentials or independent key layer.
Rollback removes only a newly created record matching UID/root/operation ID.
Existing broad name-based removal is not an installer rollback contract.

Installed hosts receive ready runtime artifacts only. Development project trees,
tests, build files and checkouts must never be an installed runtime dependency.
Use venv site-packages for imports/CLI and verified /opt/mcd/runtime artifact cache;
never prefer or recreate /opt/mcd/src for version/import/update logic. Legacy
migration validates all consumers and successor runtime before retiring the old
tree. Preserve working tasks, config and original baseline evidence.

Future 1.8 package boundary is separate from the 1.7 extraction boundary. The
main 1.8 package contains only the distro-neutral scheduler/task lifecycle core;
all domain and system implementations are external components/plugins with
family-specific Debian and Red Hat packages. Follow
`docs/mcd-1.8-core-boundary.md` and
`etc/mcd-1.8-package-boundary.toml`. Do not use that future target as permission
to remove current 1.7 behavior before provider parity and cutover evidence.

Every fix follows the mandatory Definition of Done in
docs/mcd-publication-workflow.md: original-scenario regression, canonical merge
and remote readback, immutable publication, authorized standard rollout, health
and acceptance evidence. A branch-only or live-only patch is not complete.
Keep pending gates explicit; do not manufacture success through manual state
or configuration changes. Preserve the 1.7 publication prohibition above.
