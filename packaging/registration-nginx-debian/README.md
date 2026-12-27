# Debian Nginx provider for the registered MCD API

This QA package installs the provider and three systemd units. The installed
MCD runtime supplies the CLI at `/opt/mcd/venv/bin/mcd-cli`. The external
deployment workflow checks the signed runtime and provider pins before install.
The DEB has no maintainer scripts that start services or request enrollment.

## Deployment handoff

1. The installer provisions the verified MCD runtime and starts
   `mcd-agent.service` through the usual deployment workflow.
2. After MCC allocates the registration, the installer invokes the provider.
   The one-time proof goes through a private stdin pipe which the installer
   closes after writing the proof.

   ```text
   /usr/lib/mcd-registration-nginx/bootstrap enroll \
     --bootstrap-url <exact-mcc-enrollment-url> --registration-id <uuid> \
     --host-uid <internal-host-uid> --agent-id <internal-agent-id> \
     --api-hostname <project>-<mcdid>.mcd-mcc.link --generation <integer>
   ```

3. MCC confirms the DNS-only A record with its own provider. The installer
   proceeds after the MCC DNS step returns `dns_ready`.

   ```text
   /usr/lib/mcd-registration-nginx/bootstrap activate --email <acme-email>
   ```

4. The provider reads the assigned hostname from the local registration.
   Certbot runs DNS-01 through the installed MCD hook. The provider checks
   its Nginx vhost, starts the loopback API, reloads Nginx and verifies
   the expected HTTPS listener by hostname. It then enables
   `mcd-api-renew.timer`. MCC independently reads authenticated health and
   identity over the assigned public HTTPS address before marking ready.

`mcd-api-renew.service` renews only the certificate with the registered
name. The deploy hook verifies the lineage, reloads Nginx after a successful
configuration test and checks local HTTPS. A vhost with conflicting bytes
requires ownership reconciliation. A failed first activation removes only
the vhost created by that activation. The existing certificate is retained
for an ordinary retry.

## Evidence and limits

`qa.py` tests the packaged payload, the native Nginx configuration check,
idempotent activation, ownership conflicts and renewal lineage validation.
It substitutes Certbot issuance, systemctl calls and local HTTPS probes.
The packaged systemd units were also checked using `systemd-analyze verify`
in Linux. Production acceptance requires real DNS-01 issuance, service
startup on an admitted Debian host and successful certificate renewal.
