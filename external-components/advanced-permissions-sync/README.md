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
