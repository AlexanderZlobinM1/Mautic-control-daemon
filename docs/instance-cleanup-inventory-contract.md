# Deleted placement inventory contract

Published 1.6.204 and 1.7.104 are immutable. This fix uses the existing inventory,
operation journal and state push; it adds no deletion tombstone or scenario registry.

After a verified apply succeeds, folder decision `deleted` or `already_absent`
permits removal of the exact selected placement from inventory. Mutation flags
are not a prerequisite: an all-absent apply still reconciles. Preflight never
invalidates inventory. The root must remain absent. UID/domain aliases are
matched only at that root; another UUID, changed row generation, replacement
registration or reappeared root is preserved. Transport failure leaves the
inventory correction durable for the next ordinary push.

Customer retries, new deletion applies and host rollout are not component QA.
Local tests and package receipts do not assert installed-state acceptance.

## Scenario 1.7+

OS deletion remains independently versioned external code. Core validates the
existing terminal receipt and projects it into inventory. The pre-execution row
snapshot stays private in the existing no-replay operation journal. Ordinary
state push also projects previously completed verified deletion entries, without
executing a script or touching application resources. Entries predating a newer
registration cannot remove it. Payload construction reloads durable inventory
after pending control jobs so an outer stale snapshot cannot resurrect a row.

New partial-resource scenarios declare `context.inventory`:

```json
{"include_retired":true,"expected_root":"command.inputs.expected_root",
 "expected_domain":"command.inputs.expected_domain"}
```

Both locator inputs must be required (path/string). The existing selected_instance
provider uses actual cached inventory, including retired rows and missing roots,
with exact root/domain/UID or verified legacy domain alias checks. No target DB
name formula, PHP evaluation, credentials or missing-identity fabrication is used.
Optional actual fields are instance_code, database_name/user/host/port; unknowns
are omitted/null. There is no inferred database socket.

Optional database_consumers_json uses mcd-database-consumer-inventory-v1,
scope registered_instance_inventory, complete/unknown_count/selected_root and
consumers carrying root/UID/DB host/port/name/user. Port is a string. Matching
DB/user names are included regardless of host aliases. This is a cached registered
inventory snapshot, not an assertion about all applications or SQL grants. The
optional field is omitted above 4096 bytes; it is never silently truncated.
External code independently proves resource ownership and account exclusivity.

The new context requires MCD 1.7.105. Existing delete1.0.12 receives the inventory
fix without new inputs. Partial resource behavior requires the separately
published compatible scenario; its publication/acceptance is the scenario owner's
responsibility, not an embedded OS recipe in this component.
