# Local operation support

MCC asks the selected MCD what it can execute. It does not derive availability
from agent versions, implementation type, or the current central catalog.
The canonical operator rule is PROJECT_TASK_ROUTING_v1.md, section 1264 in
sales-snap-control-contracts.

The read-only command is:

```
mcd-cli operation-support --config CFG --json
mcd-cli operation-support --config CFG --json --instance-uid UID \
  --expected-root ROOT --expected-domain DOMAIN
```

`--operation MODULE:CAPABILITY` optionally selects one declared operation.
Expected root/domain are comparisons, not alternate instance selectors. An
instance query reads only that UID's inventory row and local evidence; it does
not initialize inventory, recover configuration, perform discovery, contact a
catalog, or launch a handler. Missing, ambiguous or mismatched context returns
`status=failed` and an empty operations list. Incompatible handlers are omitted.

The schema is `mcd-operation-support-v1.json`. `scope` is `host` or `instance`;
`instance` contains the selected UID/root/domain/version/install type, or null
for host queries and failed selection. Native declarations reference actual
callables. Scenario declarations come from the same verified local command-rules
loader used by execution, including operator-populated caches. Applicability is
evaluated by MCD with its existing rule evaluator.

Each operation supplies its logical ID, command tokens, typed required/optional
inputs, fixed arguments, metadata arguments and current binding. MCC forwards
these without a version/provider implementation branch. Native instance arguments
such as root are bound to observed inventory by MCD. The shared native registry declares actual console tasks, cache operations,
admin password management and plugin inventory/jobs. The 1.6 registry additionally
declares its built-in fresh install, core upgrade, permissions, backup, artifact
deletion and migration source stages. This is not evidence that an undeclared
CLI operation or external custom bundle has a ready command declaration.
Custom bundles without command declarations do not imply generic operation
support merely because a central catalog mentions them.

`context.input_defaults` is read from the exact local closure's declared,
SHA/size-verified `publication.input_defaults` JSON member. It cannot supply
instance/job/image identity or raw secrets. `context.receipt` is the actual
local rule receipt contract. The scenario binding includes catalog, rule,
executable and bundle-manifest digests. Outer terminal receipt entrypoint and
manifest digests bind to the executable and bundle manifest respectively.
Central publication files are not substituted for this local context.

The ordinary state push includes the host report as `operation_support`. The
instance tile obtains a fresh scoped response from only that host. Provider
metadata is provenance, not a reason to grant a command or choose its recipe.

# Scenario cache update policy (1.7+)

The default is automatic updates from new published revisions. Host runtime
setting `scenario_update_holds = ["scenario-id"]` optionally holds individual
scenario selections. MCC sends operator intent; MCD selects and verifies local
bytes. An absent publication does not delete or disable a local scenario.
Releasing a hold permits the next newer publication to update the cache.
A hold without local bytes does not create support. Reused revision names with
conflicting bytes fail synchronization while preserving the previous selection.

The scenario-sync runtime reports `update_policy` with default `auto` and the
held IDs. `manifest_sha256` identifies the effective local selection.
`publication_manifest_sha256` acknowledges an inspected publication separately;
it is never evidence that its revisions are the executing local selection. This
acknowledgement is omitted when operator hold intent has changed, causing normal
polling to offer the publication again. MCC may use this field to suppress an
identical update offer; availability still comes only from actual MCD support.
These settings govern the existing scenario-sync cache. A separate custom bundle
without scenario metadata is not silently assigned a scenario ID or update rule.
MCD 1.6 remains native and has no scenario dependency or cache-policy setting.
