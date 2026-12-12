# Effective source quiescence

Native MCD 1.6 replaces the original enabled vhost link with its visible
zz-mcd-migration-maintenance-CODE.conf. A symlink and static file alone are not
activation evidence: hidden enabled paths can be ignored by nginx include globs.

Source quiesce and finalize, including replay, now require activation_proof:
- ok, nginx_config_included and http_503_verified are true;
- https_required and https_503_verified are booleans; required HTTPS is verified;
- probes bind every exact domain to HTTP, and HTTPS when required, with status
  503, verified=true and the SHA-256 of the expected static maintenance page.

The native observer checks nginx -T for the exact resolved maintenance config,
then probes loopback with the selected Host and TLS SNI. It does not resolve or
change DNS, disable TLS verification, start PHP, kill processes or stop cron.
The existing web-worker and focused task drain checks remain required.

Missing proof fails source quiesce before file/database transfer and restores the
original vhost through the existing rollback. Focused admission remains closed.
Finalize validates again before changing the existing instance profile to artifact.
Failures use source_effective_static_503_unverified in the existing receipt.
No new identity marker or ledger is introduced. External MCD 1.7 migration wrappers
provide equivalent proof in their independently published artifact, not core code.
