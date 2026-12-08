# MCD SQLite state recovery

The daemon validates its local state file before opening scheduler stores or
starting executor threads. Three failed checks permit reset only for SQLite
CORRUPT/NOTADB errors. Busy, permission, disk and live-handle failures defer
recovery. The process waits 60 seconds between deferred recovery rounds instead
of exiting into a systemd restart loop. Ordinary CLI readers never reset state.
The reset is restricted to the SQLite backend; it cannot import or erase the
separate MySQL-hybrid authority.

Writable state connections hold shared access leases. Startup replacement needs
the exclusive lease and also checks Linux process descriptors for older runtimes
without leases. Validation does not checkpoint the damaged database. SQLite may
update SHM read marks while checking it; DB/WAL bytes stay unchanged. All hashes
in the receipt bind the bytes at quarantine time.

The original DB and existing WAL/SHM are renamed into a private sibling
`<state-db>.quarantine-*` directory. The receipt is atomically written to
`<state-db>.recovery.json` and lists each original path, quarantine path, SHA-256
and byte count. Each quarantine also retains its own `recovery-evidence.json`
so a later incident cannot overwrite the previous hash/path evidence.
A journaled phase allows interrupted quarantine/creation to
resume without resetting again or reading old tasks. Native TaskStore and
Inventory schema initialization builds a staging database. It is checked and
fsynced, then atomically renamed into place. `fresh_database_sha256` describes
the file at creation, before subsequent runtime and inventory writes.

No old task rows, queues, claims, cursors, pending/completed states, outbox or
replay intents are copied. The native inventory scan runs again. The first
normal MCC desired-state pull fills only absent or invalid runtime values;
valid local settings, including false, zero and explicit empty containers,
remain authoritative during this recovery step. MCC-derived plugin and patch
inventory catalogs retain their existing central authority and are refreshed
from delivered data, so accepted digests match the materialized catalogs.
Only key names are logged.
The config replacement is atomic. No scheduler admission starts before this
pull and a valid config reload succeed. MCC failure has three bounded attempts,
then a 60-second in-process wait. Health reports recovery pending while the
quarantine receipt has not reached `ready`.

Existing Mautic processes are discovered by actual PID, command, root and PID
start identity before new admission. `mautic:import`, segments and campaigns
use the existing process adoption and watchdog path. MCD-owned live children
get fresh TaskStore tracking; independent processes get a fresh non-executable
runtime observation and in-memory watchdog tracking. These observations are
never replay inputs. A PID identity change replaces the observation. CSV files,
Mautic databases, installed roots and live processes are not recovery targets.

Receipt schema: `mcd_agent/contracts/mcd-state-db-recovery-v1.json`.
The Linux disposable regression combines a damaged runtime_sync page, old task
and manual-request states, missing desired runtime fields and a live import.
It proves continued progress, re-adoption on a subsequent start, duplicate
admission prevention, natural completion and actual next-item execution through native submit/supervision (rc=0). Native tests
also cover interrupted reset, forensic hashes, occupied leases, unavailable
MCC and local operator-value preservation.
