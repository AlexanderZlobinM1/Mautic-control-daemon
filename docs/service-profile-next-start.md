# MySQL hardware profile for the next ordinary start

MCC supplies resolved hardware values. `apply_mode: next_start` writes the owned
configuration drop-in and validates startup option parsing without runtime SQL,
service reload, restart or start. It never writes import durability/binlog values.
The ordinary automatic profile poll writes only this explicit supported mode;
legacy profiles remain advisory. Explicit `--dry-run` never writes.

The native 1.6 implementation reports `mysql-profile-next-start-v1` with actual
server engine/version, CPU and RAM observations. Unsupported or ambiguous server
binaries do not report support. MySQL/Percona validators support 8.0.16 through
8.x; MariaDB supports 10.5 through 11.x. Redo capacity is MySQL/Percona 8.0.30+
only. Unknown storage remains unknown. Native free datadir space is reported only when the existing startup parser
returns one actual absolute datadir and statvfs succeeds. Otherwise the field
is omitted and MCC withholds redo sizing.

The 1.7 implementation contains generic observation/cache delivery only. The
external recipe owns all server discovery, rendering and validation. Initial
MCC bootstrap is exactly `{"apply_mode":"next_start","observation_only":true}`.
The existing dry-run execution may return a bounded public runtime observation.
MCD caches it in existing runtime_sync bound to host, component, verified actual
artifact key/SHA/entrypoint, receipt SHA and observation time. Later fetches relay
facts and semantic capabilities only while local artifact integrity still passes.
A validated failed apply terminal may contain a separately successful observation.
Matching manually cached bytes require no artifact GET/HEAD or central membership.
The automatic write requires the same observed artifact, a supported next_start
mode and a full profile. An observation-only profile always stays read-only.

Use the existing command:

```sh
sudo -n mcd-cli service-profile apply --component mysql --config /opt/mcd/etc/mcd.toml
```

Add `--dry-run` for an explicit observation/planning pass. Fetch-only does not
execute an observation and cannot confer a semantic capability.

The result schema is `mcd-mysql-profile-apply-v1`. A validated written file is
`pending`, awaiting the next ordinary start. `effective` stays unverified/null;
this release does not attest that running DB values changed. State exposes the
last native automatic receipt separately from actual running-service proof.
Validation checks default option-file precedence and selected persisted-variable
conflicts (`mysqld-auto.cnf` formats 1 and 2). It never resets persisted variables
or edits unmanaged files. Selected conflicts or unknown persisted authority fail
with a bounded receipt and restore only the attempted owned drop-in. Service unit
command-line overrides and full operational startup are outside this proof.

The wire fields and limits are recorded in
`mcd_agent/contracts/service-profile-next-start-v1.json`. Local fixture tests
exercise config parser responses and cached executable terminals; they do not
claim acceptance on a running customer DB. Rollout belongs to Operations.
