# Published scenario command runtime (MCD 1.7.96+)

The scenario consists of its executable files, a standalone closure manifest,
outer catalog manifest and `mcd-command-rules-v1` sidecar. MCD contains no
scenario operation implementation. Command tokens, typed inputs, bindings and
argv come from verified published rules. Without the rules the command is absent.
No customer host, resource name or test scope is part of the runtime contract.

Existing target-based commands retain their selector and application-root cwd.
Only bindings using `target_resolver` invoke that provider. Other commands do
not require targets, patch catalogs or health URLs. They run from their staged
closure. Selected-instance/runtime providers expose current UID, root, version,
install type, runtime user/PHP, primary_domain, instance_name, host_name and
local_hostname as available. An unavailable field is fatal only if required.
Caller inputs map only through the published typed bindings; no shell is used.
Ownership, shared-resource rules and operation ordering belong to the executable.

The ordinary authenticated MCC scenario row may add
`scenario_catalog_integrity: {sha256, size}` for its existing HTTPS
`scenario_catalog` URL. The pin participates in the runtime manifest digest.
MCD retrieves that exact standalone manifest and its bounded SHA/size file list
through `/api/v1/agent/scenarios/<family>/<id>/<version>/catalog/<file>`.
The closure includes the outer `manifest.json` and `rules.json`; the outer
manifest references the standalone manifest by relative path, avoiding a hash
cycle. Every required file and the rules/executable binding is verified before
atomic activation or execution. No new endpoint, credential or signature layer
is introduced; the existing MCC authenticated catalog trust boundary remains.

Verified matching bytes, including manually populated cache, are reused without
GET/HEAD. The same local registry loads online, preinstalled and manual bundles.
Missing/corrupt required bytes fail concretely offline and are fetched only when
transport exists. Failed delivery preserves the previous active runtime.

Rules may opt into `execution: {replay_policy: "never", operation_id:
"command.inputs.<declared-input-name>"}`. The operation ID is an existing caller
request ID, not a credential. Distinct operations require distinct IDs. Native
`runtime_sync` persists intent atomically before execution, binding module ID,
inputs and publication hashes. A repeated terminal operation returns the saved
result, even after the selected root disappears. Changed bindings fail closed.
A started record without a terminal result returns
`scenario_operation_outcome_unknown` and never starts a second process. A new
operator decision must use a new request ID; there is no automatic retry.

The existing bounded supervisor requires one stdout JSON line with the schema
identifier from `rules.receipt.schema`, status `succeeded` and exit 0. Existing
rules keep `mcd-self-hosted-terminal-receipt-v2`. Failure,
timeout and invalid output are terminal failures. Generic execution preserves
the bounded secret-filtered terminal object, including structured preflight and
scope evidence, while old error consumers keep their narrow diagnostic fields.
`mutation_started=false` does not trigger the post-operation patch-inventory
refresh. MCD neither invents successful receipts nor implements fallback work.

Synthetic regression exercises the same fixture executable directly and through
MCD, exact argv, publication tamper, cached/online delivery, concurrent duplicate
requests, timeout, interrupted intent and terminal replay after root replacement.
This proves transport/supervision only. Actual scenario semantics and any
customer-host acceptance require the published scenario's own evidence.

Optional generic applicability is supplied as
`{minimum_agent_version: "<semver>", conditions: [...]}`. Each condition reads a
selected-instance/runtime field via `from` and has either `type: "semver"` with
`minimum`/`maximum_exclusive`, or `type: "string"` with `one_of`. The evaluator
has no release-generation list or operation policy. Unsupported predicates,
missing observations and failed comparisons block before materialization/exec.
The terminal schema identifier also comes from `rules.receipt.schema`; existing
rules retain their existing identifier and result behavior.
