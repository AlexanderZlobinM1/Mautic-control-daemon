# Finish a recorded source update

The ordinary `mautic-upgrade apply` command may declare an optional
`--resume-from-run PREVIOUS` input in a verified external scenario. A new run ID
is mandatory. The previous terminal operation is not replayed or changed.

MCD admits this only when the active cache already reports the requested target,
the selected instance is Composer, and its existing journal proves a failed first
post-source patch checkpoint preceded by exactly one successful Composer step.
The prior receipt's private backup path must bind the same project root and run;
its UID and restored maintenance ownership must match. New journals also retain
the original target and application/project scope. A different target, root,
instance, incomplete source step, successful/active operation, or later lifecycle
failure rejects recovery before mutation.

Only this validated recovery allows selecting an equal target. A normal upgrade
still requires a strictly newer published target. The external scenario receives
MCD's `resume_after_stage=composer_update` fact, skips that completed source step,
and runs the unchanged patch/lifecycle/cache-clear/health/version stages through
MCD. It preserves the current cached source version; no version is fabricated.
Existing patch gates determine already/pending state and remain mandatory.
The bound old phase receipt also proves the original source version. MCD retains
that version only as the lifecycle transition identity for the internal patch
engine; the active inventory and scenario still report the installed target.
A missing, conflicting or non-advancing original transition is rejected. The
patch engine's normal strict source-before-target validation is unchanged.

This is a narrow completion route over the existing operation journal, not a
general rollback/replay mechanism or a new runner. Default Composer/ZIP upgrade
behavior and immutable previous receipts are preserved.
