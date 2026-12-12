# MCD publication workflow

Publish MCD owns canonical merge, release packaging, immutable artifact pins,
catalog metadata, HTTPS readback and channel promotion. MCD Inbox owns runtime
source and tests. MCC owns its channel consumers and host assignments. Portal
owns external recipes. Do not modify another owner's checkout.

## Mandatory Definition of Done

A runtime fix is complete only after all applicable gates below have evidence:

1. Reproduce the original failure and add a regression for it. Exercise the
   affected queue/ring, identities and instances, including unrelated work
   continuing; a single host or happy-path unit test is not global acceptance.
2. Commit and push the owner changes, merge them into canonical release source,
   and verify the remote merge commit. A worktree, feature branch or live-only
   patch is not delivery. Apply the two-line hotfix policy below.
3. Publish through Publish MCD from the verified canonical commit. Record the
   immutable package and QA SHA-256, manifest and channel readback. Never
   overwrite or republish different bytes under an existing version.
4. Operations performs the authorized standard rollout, preserving configuration
   and running post-checks. Read back installed/running/package identity and
   health; keep MCC server marker evidence distinct from MCD package evidence.
   A repository-cache hash is not the published runtime archive hash.
5. Accept the original scenario through the ordinary workflow: queue/status/
   receipts, settings desired/effective/ACK, restart/recovery and continued
   unrelated work as applicable. Do not manufacture acceptance by clearing
   state, editing host configuration or manually running the affected task.
6. Return source and merge refs, tests and their limits, published artifact or
   server marker, remote readback, health and timestamped acceptance evidence.
   Clean the owner's worktree and coordinate remaining work with its owner.

Code complete, merged, published, deployed and accepted are distinct states.
Keep the fix open when a required gate is pending; report the concrete blocker
and owner rather than declaring success. Never leave an accepted fix only in a
working branch or on one host. Documentation/test-only changes are published
by canonical Git merge and remote readback; they do not authorize rebuilding an
already immutable runtime version. The 1.7 architecture HOLD remains binding.

## Channels

Approved identifies accepted runtime releases. Test selects the candidate under
release validation. Dev is a separate development channel for the 1.7 line,
using the same catalog/channel machinery, never a second release registry.

An empty Dev channel has no selected release. The agreed existing-catalog
representation is `channels.dev: null` (MCC 1.2.300 contract). API/CLI reject host
assignment, UI shows Dev (empty), and agents receive no target. A future pointer
requires an explicitly accepted build flagged `dev`. Never invent a version,
publish an unlisted QA fixture as a release, or point Dev at Approved as a
placeholder. Unlisted R31 and other nominal 1.6.x QA fixtures are not Dev releases.

Dev selection is explicit. It must not become latest, a missing-channel fallback,
an enrollment default or an automatic host assignment. Adding Dev changes no host
assignment. Initial operator policy assigns zero hosts to Dev. Record a verified
assignment count from the assignment owner rather than inferring it from catalog
contents. Stable Approved/latest is read from the authoritative release catalog;
changing it requires the ordinary authorized release process.

Test and Dev are independent; never reinterpret Test as Dev. A Dev publication
does not imply Test/Approved promotion or whole-1.7 acceptance. Preserve historical
approved flags, immutable artifact bytes, runtime_only evidence and rollback pins.

## Release validation

Start from a clean immutable owner handoff. A stable candidate must descend from
the exact current approved source on origin/main; it does not move main before
packaging. An already approved build is verified against origin/main. A candidate
build is not an approved release. Publish immutable artifacts once, verify actual HTTPS bytes
and SHA-256, and atomically compare-and-swap catalog metadata with rollback copies.
Promote only after the explicitly required source/native/channel gates pass.
Describe baseline failures and proof limits honestly. Keep host rollout separate.

Wheel assembly uses a fresh exact tracked Git snapshot. Reused local build/lib
or untracked modules never enter the wheel; old local build trees are preserved.

### Canonical lane selection

The default stable lane verifies an existing approved source with
`HEAD == origin/main` and fresh remote readback. For a new native 1.6 candidate,
use explicit `--lane stable-candidate --approved-source-commit EXACT_SHA`.
The candidate HEAD and requested SHA must match the maintained native branch and
its fresh remote readback. Local and remote main must still equal the exact
observed approved source, the candidate must descend from it, and its 1.6 version
must advance that approved version. The receipt explicitly says
`candidate_descendant_not_approved`. This only prepares local ready artifacts;
it does not publish, promote channels or install anything. Main stays at approved
through preparation and is synchronized to the exact new approved source only
AFTER an authorized approved publication. There is no arbitrary-ref or unlisted
release endpoint and no waiver of source-to-payload verification.

The Dev lane is explicit and separate. It may be selected only with
`--lane dev`; that mode accepts only
`origin/codex/mcd-1.7.17-plugin-config` and its matching remote ref
`refs/heads/codex/mcd-1.7.17-plugin-config`. The local HEAD, requested SHA and
remote readback must all be identical, and the source version must be `1.7.x`.
The package receipt records the lane and exact local/remote refs. There is no
arbitrary-ref fallback, no reuse of the stable `origin/main` gate for Dev, and
no Dev-to-Approved promotion or host assignment implied by a Dev build.

## Operational root-cause gate

If acceptance is blocked by an operational condition—such as host resource
pressure, swap, storage, service state or routing—do not alter MCD behavior,
weaken a safety guard or add a compatibility workaround to force the test
through. Operations must diagnose and correct the condition through the
standard host process and return before/after evidence. Only then may the
original MCD path be tested. Change MCD only when evidence proves that the
remaining defect is in MCD itself; operational symptoms never justify changing
the scheduler model.

## Temporary two-line HOTFIX policy

For every defect, first record applicability to both maintained 1.6 and developing
1.7. Backport or forward-port the minimal relevant fix only when applicable; an
unaffected line gets an explicit rationale. Do not copy all commits, recipes,
profiles or 1.7 architecture into 1.6 as a hotfix.

Shared-logic fixes are one synchronous hotfix cycle, not a deferred backport.
Rings, queues, scheduler and shared core Mautic logic require paired source fixes,
tests and commit/evidence links in stable 1.6 and developing 1.7. Do not close the
hotfix or publish the stable fix while its Dev source/test counterpart is pending.
If whole 1.7 is still on HOLD, record its fix and tests in the development branch;
this does not authorize Approved promotion, production or host assignment. A truly
branch-specific fix requires concrete not-applicable evidence for the other line,
not mechanically copying incompatible implementation. Audit existing migration
hotfixes for paired coverage without interrupting the native QA actor.

Each affected line needs its own exact source commit, tests, artifact hashes,
channel decision and receipt. A PASS on one line is not acceptance of the other.
Whole-1.7 acceptance remains on HOLD independently of Dev availability and ongoing
unlisted/native QA. Channel administration must not interrupt those QA actors.

## Operator exception: this MCD 1.7 development campaign

The operator explicitly authorizes direct 1.7 development on exactly
`135.181.110.14` and `46.225.78.247`. This narrow campaign exception supersedes
the earlier zero-Dev-host development restriction; it is not a general policy for
other projects, production or fleet hosts. `46.224.209.196` is forbidden.
Channel assignment is a separate owner-controlled operation, not inferred from
this development authorization.

MCD code remains owned by MCD Inbox; Portal code/scenarios by Portal owner.
Serialize shared host mutations and restarts through MCD and Infra leases.
Before changes, capture baseline services/instance facts and exact owned backups.
Keep local diffs/evidence while iterating directly, debugging and testing on these
hosts. Commit only the final proven result, not every experiment. Coordinate DNS
and shared infrastructure changes separately.

Publish must not produce another unlisted Rxx artifact, VM package cycle,
Test/Approved release or reinstall for each 1.7 experiment. Receive the final
publication handoff after the owners demonstrate working behavior and regression
checks. Do not auto-update live Dev source or deploy automatically from Dev;
never overwrite in-progress changes or add unrelated host assignments.

Preserve terminal/evidence from any already-running QA actor without interrupting
it, then transition development to the two-host workflow rather than initiating
new package/VM cycles. Existing immutable 39/40/QA bytes remain unchanged.
The separately authorized stable40 Test hotfix lane may reach terminal acceptance
using its owner proofs. It is not the template for Dev iteration. Shared hotfixes
still require the synchronous paired stable/Dev source-and-test cycle above;
stable publication occurs only in its separately agreed stable release cycle.

## Subsequent operator freeze and operational stable40 HOLD

The operator freezes 1.6 feature development. No new features, scenarios, Portal
adaptations or architecture-validation builds may target 1.6. New 1.6 work must
first be justified as a narrow necessary production defect; shared fixes remain
synchronous with 1.7. Do not backport 1.7 architecture. Existing live Portal/MCD
versions do not establish a compatibility target for new development.

Portal development proceeds directly with MCD 1.7 on the two authorized Dev hosts.
Tests and final Git commits never constitute production authorization: no 1.7
Approved/latest activation, broad Test assignment, auto-deploy, fleet rollout or
other host use without a separate explicit operator command. Dev may remain empty.

The operator's direct steering was to freeze 1.6 and move Portal development
directly to 1.7; the operator did not literally say "STOP40". MCD Inbox interpreted
that steering as an operational HOLD on stable40 promotion, and the coordinator
confirmed the HOLD, superseding the earlier permission to finish it. Preserve immutable Test40 and its
receipts; do not promote it to Approved. Publish's next owned 1.7 action is to
collect exact owner evidence/final handoff from direct two-host work, without
per-iteration builds, publication or host operations. Do not interrupt live Dev.
