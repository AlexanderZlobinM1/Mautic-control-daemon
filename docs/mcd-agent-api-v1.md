# MCD Agent API v1

This document defines the first MCD-owned API vertical for MCD 1.8. The API
executes locally on the MCD host. MCC sends typed requests and reads typed
status/receipts; MCD does not expose a shell or a caller-selected executable.

## Base URL and transport

The registered API base is:

```text
https://{project}-{mcdid}.mcd-mcc.link/api/v1/agent
```

MCC owns DNS for `mcd-mcc.link`. MCD owns the local listener and TLS
configuration for its registered hostname. A non-loopback listener requires
TLS 1.2 or newer and an explicit certificate/key. The loopback listener is
available for the local web-server proxy and isolated tests.

All ordinary requests use:

```http
Authorization: Bearer <scoped-agent-credential>
```

The credential is bound to one `host_uid`, registration generation and the
advertised capability set. It is never written to an operation payload, URL,
log, receipt or configuration checksum.

## Registration direction

The normal enrollment direction is MCD → MCC. MCC supplies one exact HTTPS
bootstrap URL. The updater posts to that URL without following redirects:

```http
POST /api/v1/mcd-registrations/{registration_id}/enrollment
Authorization: Bearer <one-time-bootstrap-proof>
Content-Type: application/json
```

```json
{
  "schema": "mcc-mcd-enrollment-v1",
  "host_uid": "mcd-agent-example",
  "agent_id": "mcd-agent-example",
  "generation": 1,
  "credential": "<local-MCD-API-bearer>"
}
```

MCC returns HTTP 200 only after validating the one-time proof and binding:

```json
{
  "schema": "mcc-mcd-enrollment-response-v1",
  "registration_id": "00000000-0000-0000-0000-000000000001",
  "host_uid": "mcd-agent-example",
  "agent_id": "mcd-agent-example",
  "generation": 1,
  "project": "team-one",
  "mcdid": "000h0",
  "api_url": "https://team-one-000h0.mcd-mcc.link/api/v1/agent",
  "state_credential": "<scoped-MCC-state-bearer>",
  "catalog_credential": "<scoped-MCC-runtime-catalog-bearer>",
  "status": "enrolled"
}
```

The deployment component runs this command with a private stdin pipe:

```text
mcd-cli api enroll --config <local-config> \
  --bootstrap-url <exact-MCC-HTTPS-registration-URL> \
  --registration-id <uuid> --host-uid <internal-host-uid> \
  --agent-id <internal-agent-id> --generation <positive-integer> \
  --api-hostname <project>-<mcdid>.mcd-mcc.link
```

Write the single ASCII bootstrap proof to stdin, optionally followed by
one newline, then close the pipe. Proofs use 32–256 URL-safe token
characters. stdout is a single secret-free JSON result. The public client
requires the assigned project/code/hostname, strict certificate checking,
exact registration/agent/host/generation and matching response bindings.
Redirects, HTTP and UUID-based API hostnames fail validation. If the
enrollment outcome is unknown, MCC checks the existing registration and
uses the scoped recovery workflow with a fresh proof.

The local API caller bearer is generated during bootstrap and sent to MCC
exactly in the enrollment request as `credential`. MCC uses it to call
this registration's API. MCD stores its verifier as a hash. The separate
`state_credential` is issued by MCC for agent state, receipts and scoped ACME
callbacks. The separate `catalog_credential` authorizes only the runtime
catalog and its artifact route. MCD stores both outbound credentials in its
mode-0600 registration database next to the state DB. The caller credential,
the outbound credentials and the bootstrap proof stay outside configuration
and public output. An enrollment without `catalog_credential` continues to
serve API and state traffic. Its registered updater waits for catalog access.
The installed listener only serves ordinary authenticated routes.

### Public TLS lifecycle

After outbound enrollment, MCC owns publication and verification of the
dedicated DNS-only A record to the admitted direct IPv4. A compatible
family provider claims renewal and initial issuance with local Certbot
and MCC-mediated DNS-01. The certificate and key are local. The existing
host web server terminates HTTPS for the exact hostname and proxies the
agent prefix to the loopback API listener. The provider verifies the
replacement certificate and listener before switching and reloading.
MCC confirms certificate trust, hostname, host/agent identity and
generation on the public URL before marking ready.

The family provider configures these fixed Certbot manual hooks:

```text
mcd-cli api acme-hook --config <local-config> present
mcd-cli api acme-hook --config <local-config> cleanup
```

Certbot supplies `CERTBOT_DOMAIN` and `CERTBOT_VALIDATION` through the child
environment. The hook matches the domain to the local registration and
POSTs only `{operation, validation}` to
`/api/v1/agent/acme/registration-dns-01` at the enrolled MCC origin. The
state bearer authenticates the request. The hook waits for propagation
using `status` for up to 120 seconds and requires provider absence on
cleanup. The standalone listener can load an assigned certificate/key
pair and requires TLS 1.2+ when exposed directly. Production readiness
still requires the family provider for vhost installation, initial Certbot
issuance and renewal, and end-to-end TLS readback.

### State and terminal receipts

Registered mode posts the full existing `mcd-state-v1` projection to
`POST /api/v1/agent/state`. The client adds `host_uid`, `agent_id`,
`generation` and a durable positive `sequence`. Default periodic interval
is 60 seconds. Local changes use the existing immediate state-push path.
Registered state push treats the response as a delivery outcome. It
neither runs stored legacy control commands while building a report nor
accepts new commands from the response.

The typed listener persists the terminal receipt before attempting
`POST /api/v1/agent/receipts/{operation_id}` to MCC, using the registered
outbound credential. The body is the stored `mcd-agent-receipt-v1` object
including `operation_id`, `run_id`, `host_uid`, `generation`,
`idempotency_key`, `operation` and `status`. An identical terminal receipt
can be redelivered on the next state pushes. MCC must scope receipt
acceptance to the assigned host, generation and operation and persist the
receipt before returning 2xx. Direct status and receipt reads use the
original operation ID.

### Registered runtime updater

The system-Python updater sends `POST /api/v1/agent/catalog/runtime` to the
registered MCC HTTPS origin with the catalog bearer. Its request schema is
`mcd-runtime-catalog-request-v1`. It sends `host_uid`, `agent_id`, `generation`
and `current_version`. MCC selects the release from the active registration
and its project and channel. No task lease is issued.

The `mcc-mcd-runtime-catalog-v1` response binds the same identity and current
version. `up_to_date` carries the current version as `target_version`.
`update_available` carries a newer stable `target_version`, policy, and an
`artifact` with `package_url`, `sha256`, `manifest_sha256` and `size_bytes`.
Downloads use the catalog bearer on the exact same-origin HTTPS route
`/api/v1/agent/catalog/runtime/artifacts/{sha256}/{package}`. Redirects fail.
The updater verifies size and archive SHA before passing both SHA pins and
the target to the runtime bridge. The bridge verifies the inner manifest and
the complete local package closure before activation. The QA trust contract
uses authenticated HTTPS and these immutable pins. A separate catalog
signature is outside this revision of the contract.

The code in this checkout is a vertical candidate. The existing 1.7
monolithic archive and bridge require domain modules in `mcd-agent`.
They cannot certify the scheduler-only 1.8 package boundary documented in
[mcd-1.8-core-boundary.md](mcd-1.8-core-boundary.md).

### Queued Mautic commands

`mautic-task` accepts instance scope and typed `input`. The request uses
the existing operation envelope and exact registered `scope.instance_uid`.
The `mautic-task` capability includes the supported task names in its
`tasks` array and the tasks with an all-entities mode in `run_all_tasks`.
The authenticated listener and normal registered reports emit the same
`api_capabilities` object with schema `mcd-agent-operation-capabilities-v1`
and sorted `mautic_tasks` and `run_all_tasks` arrays. Both arrays are empty
for passive hosts.
The queue adapter recognizes these inputs:

| `task` | `arguments` |
|---|---|
| `segments-update` | `{}` or `{"segment_id":17}` |
| `campaigns-update` | `{}` or `{"campaign_id":17}` |
| `campaigns-rebuild` | `{}` or `{"campaign_id":17}` |
| `campaign-trigger` | `{}` or `{"campaign_id":17}` |
| `import` | `{}` or `{"import_id":17}` |
| `cache-clear` | `{}` |
| `cache-warm` | `{}` |
| `cache-hard` | `{}` |
| `cache-twig-clear` | `{}` |
| `permissions-repair` | `{}` |

Omitted IDs and empty arguments select the existing native all-entities mode.
An explicit ID must be a positive JSON integer. Each operation rejects unknown
arguments, including executable names, filesystem paths and console options.

MCD resolves the cached instance and constructs the existing local Mautic
executor's arguments. The ordinary TaskStore manual queue persists the
request using the registration generation and API operation ID. The
scheduler checks that the instance still owns the addressed root before
dispatch. Filesystem tasks also resolve the bound instance and select
its runtime user when the worker starts. A replay returns the same queue item. POST returns HTTP 202
while the operation is accepted, queued or running. Status and terminal
receipt are derived from the scheduler record. Pending receipts reconcile
and send through the ordinary agent report cycle.

Local root can submit the same JSON input to `mcd-cli operations run
--action mautic-task --input-stdin --execute`. It selects the sole instance
or an explicit local `--instance` selector. `--operation-id` provides
repeatable local submission and `operations status --operation-id <id>`
reads the same scheduler receipt. The existing TaskStore owns backend
selection and request replay. It uses the same queue for local CLI and
registered API calls, including when the scheduler runs in MySQL-hybrid
mode. The operations in this section require a native host-installed
Mautic runtime.

`cache-twig-clear` clears the contents of the selected instance's dedicated
Twig directory while preserving the directory and the Symfony application
cache. It requires both `cache-twig-clear` in `api_capabilities.mautic_tasks`
and `mautic-cache:twig` in the instance operation report for UI availability.
The worker resolves `<tmp_path>/twig` from the verified Mautic host layout and
its local settings. Unrecognized layouts, custom Twig overrides, and paths
outside the instance are rejected. `mcd-cli cache:twig --instance-uid <uid>`
submits the same typed task and returns the ordinary operation receipt.

### Registered administrator password reset

Ordinary registered state advertises `registered-admin-password-reset-v1`
in `agent_capabilities`. An active controller for the current registration
may send `admin-password-reset` in the ordinary operation envelope.
`scope` contains both `host_uid` and `instance_uid`. The latter selects an
exact, active inventory record. `input` contains `username`, `email`,
`first_name`, `last_name` and `password_hash`. Pass a Mautic-compatible
bcrypt hash in the HTTPS body. Use an empty `artifact_pins` list.

The existing local administrator reset runs in the request process and
returns HTTP 200 after the database commit. The terminal receipt contains
`result.action` (`inserted` or `updated`) and `result.user_id`. The request
credential stays in memory during execution and the hash is stored only
as the user's authenticator in Mautic. Receipt readback and callback use
the ordinary operation ID. A replay returns the stored receipt, while
different input with the same operation ID is rejected. If username and
email select different users, the operation returns
`admin_reset_identity_collision` before modifying either account.

### Registered upgrade, Composer conversion and deletion

These controller operations use the existing operation envelope with
`scope.host_uid`, `scope.instance_uid` and an empty `artifact_pins` list.
Every `input` includes the inventory values `expected_root` and
`expected_domain`. The current controller registration, selected placement
and executable closure are checked again by the worker before execution.
HTTP 202 means the operation entered the existing durable scheduler.
The terminal API receipt carries the native result at
`result.instance_scenario`. The same operation ID returns its stored receipt.

| Operation | Additional input | Native execution |
|---|---|---|
| `mautic-upgrade` | `target_version`, `scenario_catalog_sha256` | Current pinned `mautic-upgrade apply` rules with the envelope run ID. The native scenario performs its own preflight and resolves patch authorization. |
| `composer-move` | `target_version`, `php_minor`, `skeleton_sha256`, `skeleton_size_bytes`, `confirm: true` | Existing ZIP conversion with an archive verified against the exact published same-version Composer skeleton. |
| `instance-delete-plan` | `scenario_catalog_sha256`, `delete_files`, `delete_vhost`, `delete_db`, `backup_contract_sha256`, `backup_profile_sha256`, `backup_enabled`, `backup_required` | `mautic-delete` preflight returns the native resource plan and `delete_plan_sha256`. At least one resource flag is required. |
| `instance-delete` | Same as plan plus `plan_operation_id`, `delete_plan_sha256`, `confirm: true` | Uses the same catalog, selection, registration, placement and backup policy. The provider checks the confirmed hash against its current native plan before mutating. |

The delete provider owns the plan digest. Version 1.0.15 includes the exact
scope, flags, resource plan and MCC-owned backup policy digest in canonical
`mcc-mautic-delete-plan-v1` JSON. The agent stores the provider's digest
and sends it back as `expected_delete_plan_sha256` for apply. The selected
resources are rendered as comma-separated `files,vhost,db` in that order.
The effective backup profile SHA is produced by the ordinary registered
backup profile report. The native backup checks the same effective profile
immediately before starting. Required backup needs a verified receipt.
Optional backup with an unavailable profile reports `skipped`; it does not
write to an alternate storage destination.

Upgrade release selection and transition checks use the registration
catalog credential on the existing MCC release endpoints. The Composer
worker uses the same scoped credential for the existing exact-version
skeleton manifest and immutable artifact GET. A verified cached archive
can be reused immediately. The worker rechecks the digest and size on
download before it invokes the native converter.

Ordinary state includes the applicable capabilities
`registered-mautic-upgrade-v1`, `registered-composer-move-v1`,
`registered-instance-delete-plan-v1` and `registered-instance-delete-v1`.
The locally installed, verified scenario rules determine which upgrade and
delete capabilities are available.

Registration-scoped scenario delivery uses the ordinary state response.
An agent with the catalog credential advertises
`registered-instance-scenario-sync-v1`. The response to its accepted
sequence may include an exact `mcc-mcd-scenario-sync-v1` offer under
`scenario_sync`. The agent gets required missing bytes from the existing
`/api/v1/agent/scenarios/debian/{id}/{revision}/artifact` and
`/api/v1/agent/scenarios/debian/{id}/{revision}/catalog/{path}` routes on
the registered origin with the catalog credential. The verified offer
digest is reported as `scenario_runtime.publication_manifest_sha256`.
`scenario_runtime.manifest_sha256` hashes the effective local catalog,
including retained selections. The runtime verifies the exact requested
scenario before executing an operation.

### Registered instance migration proposal

`instance-migration` uses the ordinary operation envelope.
`scope.host_uid` selects the participant's registration and
`scope.instance_uid` identifies the same instance throughout the migration.
The source resolves this UID against its active inventory. The target resolves
it against the reservation created by its preflight for the same migration.

The immutable identity of a migration is `input.migration_id`. Each
participant and phase uses its own operation ID. The common input fields are
`migration_id`, `role` (`source` or `target`), `phase`, `expected_root`
and `expected_domain`. The two planned participants are recorded by MCC at
creation. The target preflight adds the requested runtime, install type,
PHP minor and expected database name. The target owns the database user
and credentials. Paths are interpreted locally and matched to the
selected source placement or reserved target.

| Phase | Participant | Result |
|---|---|---|
| `preflight` | source or target | Validate local identity, compatible layout and resources. Record exact scope and return readiness or a typed blocker. |
| `export` | source | Create the immutable manifest for each files/database stream and offer its pinned blocks. |
| `relay-receive` | target | Receive and verify the missing blocks, then confirm durably stored blocks. |
| `prepare-files` | target | Stage verified files under the reserved root. |
| `import-database` | target | Import the verified database stream through the local MCD executor. |
| `activate`, `verify` | target | Activate once after files and database checks, verify the expected UID and return placement evidence. |
| `finalize` | source or target | Finalize the matching participant after MCC accepts verified target identity, DNS and application health. |
| `resume`, `abort` | source or target | Continue from the participant's recorded boundary or stop at that boundary. |

Use the ordinary durable status and callback. Terminal
`result.migration` uses `mcd-instance-migration-phase-receipt-v1` with
`migration_id`, `instance_uid`, `role`, `phase`, `status`, optional
`error_code`, `mutation_state`, `resume_boundary` and per-stream
confirmed bytes/block counts/digest. A replay reads the same receipt.
Source finalization is conditional on the corresponding verified target
receipt. Source certificate material is excluded from the streams.

The agent opens the following HTTPS relay routes on the registered MCC
origin. The registration grants source upload or target download for the
exact migration and stream. MCC stores the manifest and acknowledgement
metadata. A block flows through the relay when requested by the target.

```text
POST /api/v1/migrations/{migration_id}/streams/{stream}/manifest
GET  /api/v1/migrations/{migration_id}/streams/{stream}/blocks
PUT  /api/v1/migrations/{migration_id}/streams/{stream}/blocks/{number}
GET  /api/v1/migrations/{migration_id}/streams/{stream}/blocks/{number}
POST /api/v1/migrations/{migration_id}/streams/{stream}/complete
```

`stream` is `files` or `database`. The `mcd-migration-stream-manifest-v1`
contains the migration ID, stream, total bytes, whole-stream SHA-256 and
ordered blocks `{number, size_bytes, sha256}`. Blocks start at zero and
are capped at 8 MiB, with up to 8192 blocks. An empty stream has zero
blocks and the SHA-256 of empty bytes. The manifest digest is SHA-256 of
sorted compact ASCII-escaped JSON with no trailing newline.

The index GET returns the manifest and at most one wanted block from a
paired target request. It returns 404 before the source publishes its
first manifest. The block PUT includes `X-MCD-Block-SHA256` and
`Content-Length`. A successful PUT returns 204 and the paired GET
returns 200 with the exact bytes as `application/octet-stream`.
The same pin can be retried after temporary 503 or 504. A conflicting
pin returns 409. The target resumes from private local staging by
verifying each already received block and requesting only missing or
corrupt blocks.

The target posts a `mcd-migration-stream-complete-v1` record with
`migration_id`, `stream`, `manifest_sha256`, `sha256`, `total_bytes`
and `confirmed_blocks` after durably verifying the full stream. The
source waits for that completion. The client and relay may be tested
independently of the four-instance-operation rollout. The migration
action requires the full native phase and transport qualification.

### Registered Mautic plugin operations

The instance-scoped operations are `plugin-install`, `plugin-update`,
`plugin-reinstall`, `plugin-remove` and `plugin-status`. Each requires its
own credential scope. The listener and registered state list applicable
scopes in `api_capabilities.plugin_operations`, based on the active
registration. Mutations also require a registration catalog credential. To enable these scopes
on an existing full controller credential, the registered MCC controller
explicitly calls `POST /api/v1/agent/plugin-access` with
`{schema:"mcd-agent-plugin-access-request-v1",host_uid,agent_id,generation}`.
The active binding is required. For a registration without a catalog credential,
MCC may supply a new distinct `catalog_credential` in the authenticated request.
MCD stores it only if the binding has none and returns `200` with
`{schema:"mcd-agent-plugin-access-v1",status:"enabled",host_uid,agent_id,generation,operations,catalog_credential_sha256}`.
MCC records the acknowledged SHA-256 for the same active registration, and the
response contains only the credential hash. Repeating the request keeps the
first credential and returns the same grant even if a different candidate was
supplied. The registration, API bearer, state credential and sequence stay
intact. A limited credential cannot grant these scopes.

For install, update and reinstall, send `input.manifest_sha256` and a
nonempty `input.selections` list. Each selection has `plugin_uid`,
`package_uid`, `plugin_package` and `target_version`. The outer
`artifact_pins` contains one `{id, sha256, size}` per selection, matched by
`package_uid`. Remove selections contain only `plugin_uid` and `package_uid`
and use no pins. Each plugin and each package can occur once per request.
Earlier callers may keep sending the four selection fields directly in
`input` alongside `manifest_sha256` for a single package. For a manual
Install / Update selection, `plugin-update` installs missing plugins,
updates stale plugins and repairs broken plugins using local inventory.

The entire list targets one `scope.instance_uid` and creates one entry in
the existing scheduler queue and one operation receipt. A caller applying
the same list to other instances submits the same operation separately for
each instance with distinct operation and idempotency IDs. For local
`operations run`, include `artifact_pins` alongside the input fields in
stdin JSON. Status reads the instance inventory. When the status request
includes `plugin_uid`, the result reports whether an inventory-to-catalog
binding is required to resolve it.

MCD resolves the authoritative local UID and queues the native plugin
transaction in the ordinary TaskStore. The worker reuses a verified local
`plugin-filesystem-component`. When the component is unavailable locally, it
reads `catalog` and `manifest` under
`GET /api/v1/agent/custom-components/plugin-filesystem-component/` and downloads
the selected `artifacts/{sha256}` when matching bytes are unavailable. These
requests use the registration catalog bearer and the registered HTTPS origin.
The worker checks the selected bindings, artifact size and SHA-256 before
activation. A provider preflight failure returns a terminal error before
any Mautic filesystem change.

Before mutation the worker obtains the exact plugin manifest using the registration catalog bearer on
`POST /api/v1/agent/catalog/plugins` with
`{schema:"mcd-plugin-catalog-request-v1",host_uid,agent_id,generation,mautic_major,manifest_sha256}`.
The manifest SHA-256 covers canonical JSON with sorted keys, ASCII escaping,
comma and colon separators, no non-finite values and no trailing newline. The selected archive
comes from the same registered HTTPS origin on
`GET /api/v1/agent/catalog/plugins/artifacts/{sha256}/{package_uid}`.
Redirects, publication mismatch and invalid local compatibility prevent
mutation. The worker verifies the whole selection and checks the byte count
and hash of every required archive before invoking the native installer. It
reuses matching cached bytes by hash. A failed mutation cannot be automatically
replayed by the scheduler. The terminal API result nests the native receipt at
`result.plugin_receipt`, using the operation ID and instance UID of the
original request.

### Instance settings in the registered state report

An installed Advanced Permissions plugin can atomically replace
`/var/lib/mcd/instance-settings/<project-root-sha256>/advanced-permissions.json`
after committing a local settings change. The hash identifies the canonical
Mautic project root containing `bin/console`. MCD provisions the private
directory for the registered instance and its local runtime user. The producer
uses a temporary file in that directory and renames it with mode `0600`.

The file contains `schema: "mcd-instance-settings-snapshot-v1"`, `mode`, `sha256`
and `snapshot`. A master snapshot is an opaque UTF-8 string of at most 131072
bytes, with its exact SHA-256. Explicitly turning Master off writes
`mode: "receiver"`, `sha256: null` and `snapshot: null`. MCD attaches a changed
record as `instances[].settings_snapshots["advanced-permissions"]` in its normal
registered `POST /api/v1/agent/state` report. The file rename wakes the regular
state publisher immediately. The next normal report also retries pending data
after a process restart.

MCC acknowledges committed snapshots in `settings_snapshot_acks`, with the
accepted state `sequence` and one `{instance_uid, type, mode, sha256}` per saved
record. MCD stops retransmitting only when the UID, mode and digest match its
sent observation. A missing file never disables a master. The snapshot is
excluded from local telemetry archives and journal messages.

## Read endpoints

All read endpoints require the scoped bearer credential.

### `GET /health`

Example response:

```json
{
  "schema": "mcd-agent-health-v1",
  "status": "ok",
  "version": "1.8.0",
  "runtime_integrity": {"status": "ok"},
  "identity": {"host_uid": "mcd-agent-example"},
  "observed_at": "2026-01-01T00:00:00Z"
}
```

### `GET /identity`

The response contains only non-secret identity and configuration metadata:

```json
{
  "schema": "mcd-agent-identity-v1",
  "status": "ok",
  "host_uid": "mcd-agent-example",
  "agent_id": "mcd-agent-example",
  "hostname": "mcd-host",
  "configured_hostname": "mcd-host",
  "mcc_host_name": "mcd-host",
  "clone_detected": false,
  "config_sha256": "sha256-or-plain-hex",
  "config_schema_version": 2,
  "agent_version": "1.8.0"
}
```

### `GET /capabilities`

The response advertises only typed operations actually registered by this
agent build. Each operation has a scope and a mutation flag:

```json
{
  "schema": "mcd-agent-capabilities-v1",
  "contract_version": "1.0",
  "host_uid": "mcd-agent-example",
  "agent_version": "1.8.0",
  "operations": [
    {"operation": "backup-status", "scope": "host", "mutates_state": false},
    {"operation": "capabilities", "scope": "host", "mutates_state": false},
    {"operation": "config-check", "scope": "host", "mutates_state": false},
    {"operation": "discover", "scope": "host", "mutates_state": false},
    {"operation": "health", "scope": "host", "mutates_state": false},
    {"operation": "identity", "scope": "host", "mutates_state": false},
    {"operation": "instances-list", "scope": "host", "mutates_state": false},
    {"operation": "instances-rescan", "scope": "host", "mutates_state": true},
    {"operation": "operation-support", "scope": "host_or_instance", "mutates_state": false}
  ],
  "transport": {"api": "mcd-agent-api-v1", "tls_required_for_non_loopback": true},
  "observed_at": "2026-01-01T00:00:00Z"
}
```

## Typed dispatch

### `POST /operations`

The first vertical accepts only explicitly typed operations. Each mutating
operation is bound to an existing MCD executor or inventory path. The endpoint
rejects shell text, `argv`, executable paths, scripts and unknown operation
names.

Request:

```json
{
  "schema": "mcd-agent-operation-request-v1",
  "operation_id": "op-20260101-0001",
  "run_id": "run-20260101-0001",
  "idempotency_key": "mcc-request-20260101-0001",
  "operation": "operation-support",
  "scope": {
    "host_uid": "mcd-agent-example",
    "instance_uid": "instance.example"
  },
  "input": {
    "expected_root": "/var/www/instance/public_html",
    "expected_domain": "instance.example"
  },
  "artifact_pins": []
}
```

`operation_id` is durable. Repeating the same request returns the original
receipt. Reusing the ID with a different canonical request returns
`operation_id_reuse_mismatch` and never runs a second operation.

### `GET /operations/{operation_id}`

Returns the durable receipt for the exact operation. `/receipts/{operation_id}`
is an equivalent read path. Unknown IDs return `404 receipt_not_found`.

Receipt:

```json
{
  "schema": "mcd-agent-receipt-v1",
  "contract_version": "1.0",
  "status": "succeeded",
  "operation_id": "op-20260101-0001",
  "run_id": "run-20260101-0001",
  "host_uid": "mcd-agent-example",
  "operation": "operation-support",
  "idempotency_key": "mcc-request-20260101-0001",
  "generation": 3,
  "request_sha256": "sha256-of-canonical-request",
  "accepted_at": "2026-01-01T00:00:00Z",
  "started_at": "2026-01-01T00:00:00Z",
  "completed_at": "2026-01-01T00:00:00Z",
  "result": {}
}
```

The current typed adapters are `health`, `identity`, `capabilities`,
`config-check`, `discover`, `instances-list`, `instances-rescan`,
`backup-status` and `operation-support`. `instances-rescan` is the first
mutating adapter and uses the existing inventory rescan plus state-push path;
it does not accept a command or executable. Long-running adapters will return
`202` with the same operation/run IDs and use the existing MCD
TaskStore/supervision/receipt semantics; status polling is never a delivery
channel for a new job.


For a registered `mautic-task`, HTTP 202 indicates that MCD has accepted the
operation. Read the receipt for the same `operation_id` to confirm execution.
While it waits, `status` is `queued`, `result.queue_status` is `pending`, and
`started_at` is absent. Once the scheduler starts that request, the receipt
returns `status: "running"` and the durable UTC `started_at` timestamp.
The receipt's instance UID and `result.queue_request_id`, `task_type` and
`entity_id` identify the exact local request. For example, a request to update
segment 125 has `task_type: "segment"` and `entity_id: 125`. A task with no
entity ID returns `null` for `entity_id`. The terminal receipt retains these
fields and the start time if the request ran.

### Host APT operations

The active MCC registration can submit `apt-update` and `apt-dist-upgrade`
through `POST /api/v1/agent/operations`. Both use `scope: {"host_uid": "..."}`,
`input: {}` and `artifact_pins: []`. The agent reports both names in
`api_capabilities.host_operations` on systems with APT. Retries reuse the
operation ID and its host queue entry.

`apt-update` refreshes all configured APT sources. `apt-dist-upgrade` first
refreshes the same sources and then runs `apt-get dist-upgrade -y` using the
distribution's candidate selection. Partial index failures stop the operation
before any upgrade. The registered state sender publishes `apt_state` with the
observation timestamp and the count of eligible upgrades; held and phased
packages only count when the native resolver schedules them. The terminal
receipt returns `result.update_rc` and, when run, `result.upgrade_rc`.

## Failure contract

Errors use a stable `error_code` and do not echo secrets, raw subprocess
output, credentials or arbitrary exception text. Minimum transport failures:

| HTTP | `error_code` |
|---:|---|
| 400 | `invalid_request`, `operation_schema_invalid`, `invalid_json` |
| 401 | `unauthorized`, `enrollment_token_invalid` |
| 403 | `host_binding_mismatch` |
| 404 | `route_not_found`, `receipt_not_found` |
| 409 | `identity_mismatch`, `operation_id_reuse_mismatch` |
| 413 | `request_body_too_large` |
| 422 | `unsupported_operation` |
| 500 | `internal_error`, operation-specific typed failure |

## First vertical acceptance

The first vertical is accepted when an isolated MCD instance demonstrates:

1. local loopback API startup and non-loopback TLS rejection without a cert;
2. one-time bootstrap token consumption and scoped credential issuance;
3. identity, health and capabilities readback with no secret fields;
4. typed operation dispatch with host binding;
5. durable receipt readback after process-level re-open;
6. idempotent replay and rejection of changed request content under the same ID;
7. typed inventory rescan and durable state-push result;
8. rejection of arbitrary shell/argv fields and unsupported operations.
