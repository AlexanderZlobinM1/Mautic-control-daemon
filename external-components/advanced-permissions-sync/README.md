# Advanced Permissions synchronization component

The installed component runs one synchronization cycle for the MCD inventory
instance supplied by the existing plugin scheduler. The Advanced Permissions
bundle provides `describe`, `export` and `apply` through its local JSON
protocol on `advanced-permissions:central-sync`. MCD uses the inventory's PHP,
console and user and passes the JSON privately over stdin. MCC requests use
the registered state credential. Only the cycle status or an error code is
written to the scheduler output.

The first component identity and version are
`advanced-permissions-sync-component` and `0.1.0`. The tar archive contains
`runner.py`, `cycle.py` and `mcc_client.py` in one directory. The descriptor
exposes the installed-only operation `synchronize` on `runner.py` with empty
arguments and the existing captured, noninteractive result contract. Declare
these two fields in its string-map runtime input:

| Field | Source | JSON fields |
| --- | --- | --- |
| `instance_json` | `caller_operation_input` | `instance_uid`, `root` |
| `config_json` | `effective_caller_cfg` | `config_file_path` |

Register `scheduled-operation.json` in the Advanced Permissions package
catalog for agents reporting `agent_capabilities: ["scheduled-external-plugin-v1"]`.
MCC projects the template interval into the existing per-instance settings.
The operation keeps the default interval of 3600 seconds for an unassigned
instance so it can report a future Master mode. MCC controls whether that
instance can receive a snapshot.

The snapshot stays a UTF-8 string of at most 131072 bytes. The local bundle
performs the transaction and verifies the applied digest. Running the exchange
against a fixture does not register or alter a production instance.

## Registered settings operation

The component also exposes `reconcile-settings` on the same entrypoint and
with the same installed-only contract. This binding adds one string-map input:

| Field | Source | JSON fields |
| --- | --- | --- |
| `assignment_json` | `caller_operation_input` | `mode`, `template_id`, `sha256`, `bootstrap_sha256`, `bootstrap_enabled` |

The agent advertises `registered-settings-sync-advanced-permissions-v1` after
it validates this installed binding. MCC returns assignment references for the
accepted instance UID, root and report sequence in `synchronization_desired`.
An explicit null template clears the local offer. A missing sidecar leaves
the current offer alone. The component fetches snapshot bytes and submits the
application result through the registered synchronization endpoint.

Advanced Permissions 1.5.0 and later can provide a role-name attachment,
limited to 65536 UTF-8 bytes, for the digest already accepted in the master's
state report. The component offers the attachment on assigned receivers. It
applies a locally confirmed request only after fetching the exact snapshot and
attachment digests again for the live assignment. Existing receivers continue
to apply the snapshot through the same local command.

An unchanged receiver completes the ordinary exchange without calling the
synchronization endpoint. Advanced Permissions 1.5.1 accepts a
`bootstrap_offer` with only the template ID and both digests. It renews a
matching cached offer or returns the missing `snapshot` and `bootstrap`
fields. The component requests only those fields through `bootstrap_fetch`
using `include_snapshot` and `include_bootstrap`. When a local administrator
has confirmed a request, the same fetch with both flags false verifies the
current assignment and digests before the local transaction. Version 1.5.0
still requires both fields to accept an offer. If ordinary role rules still
differ after an offer is accepted, the receiver's local `apply` uses the
offer's exact template ID and digests and the ordinary local binding check.
