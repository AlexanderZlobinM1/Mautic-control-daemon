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

## Native 1.6

The existing native deletion path retains resource ordering and nginx rollback.
Folder, database, database account, vhost and certificate decisions are separate;
absence is benign. Source DB metadata comes from local configuration or the exact
cached inventory, including nonsecret columns when password material is absent.
Explicit DB names cannot override a conflicting actual source DB.

All database inspection and mutation binds the selected local host/port over TCP;
a missing endpoint is not a default socket. The existing privileged local socket
may be reused only after matching actual hostname/port/socket/server-id/version
read through the selected TCP endpoint with cached application credentials;
subsequent mutations recheck that local server identity. Unavailable ownership evidence
preserves the affected resource. Before account deletion, every exact user@host
row requires readable SHOW GRANTS restricted to the selected DB and no known
other registered consumer or active connection to another DB. Global privileges,
roles, proxy, ambiguous wildcard grants, unreadable/unknown grants or another DB
preserve the account. Recheck account set/grants before DROP USER. Database
ownership is independent: preserving a shared user does not prevent deletion of
an otherwise exclusively selected DB. Raw grants/authentication clauses never
enter receipts. Unknown inspection preserves resources; actual deletion failures
remain errors. No SQL runtime configuration changes occur.

Certificate cleanup retains active-reference and exact-domain ownership checks.
Unproven residual lineages are preserved, never reported as already absent.
