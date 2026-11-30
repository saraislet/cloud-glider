# Startup imports and validation-read overlap

The EC2 entrypoint selects its backend before importing runtime code. Shared
errors, persistent AWS transport, DynamoDB conversion and lifecycle fences live
in `errors.py` and `sdk_common.py`; the legacy CloudFormation gateway/runtime
remain available only when selected. Package exports load legacy classes lazily.
The deterministic archive includes both shared modules.

`--overlap-validation-reads` is opt-in and rejected before SDK construction for
CloudFormation and timing-smoke modes. Serial validation remains the default,
including in the checked-in baked service. An explicitly reviewed experiment may
select `CLOUD_GLIDER_OVERLAP_VALIDATION_READS=1` through an immutable startup
configuration; it only affects EC2 lifecycle mode. It overlaps only launch-template verification (including
fresh approved-image checks) with an exact self-instance read. Both workers join
before identity validation; template errors take precedence, and scope exit
drains outstanding reads. SDK timeouts remain unchanged. No controls, ownership,
launch, readiness publication, continuation, handoff or retirement operations
are moved into this pair.

The legacy daemon helper and experiment safety suite were recovered from the
local October 6 implementation in worktree ba70, which was absent from the
current source/release. Inherited families use the same two-read protocol in
their gateway self-verification; missing self data preserves the predecessor
with a transient failure. Immutable family configuration remains authoritative.

## Local evidence, October 9, 2026

Twenty alternating fresh processes per source on macOS Python 3.14 with pinned
SDK packages and a warm filesystem measured imports at 88.350 ms baseline and
87.858 ms candidate (means). SDK client initialization was 89.008 ms and
88.451 ms, with mocked IMDS and static testing credentials and no AWS calls.
These differences do not establish meaningful startup savings. Historical EC2
boot measurements are not a current baseline. The import split reduces loaded
legacy code; no claim of whole-hop improvement follows from this local result.

The recovered overlap suite exercises disabled propagation, HOLD, duplicate
execution, stale parent, expiry, failed reads and handoff preservation. Family
adapter tests use a barrier to prove concurrency and join-before-identity,
including both-read failure precedence and missing self data. Fresh-process
imports verify EC2 does not load legacy backend modules. Synthetic injected
latency tests demonstrate the overlap mechanism, not AWS performance.

The authorized release requires a new AMI, isolated guest PASS and verified
cleanup, coordinated image/artifact/template pins and fingerprints, normal
listener restoration and a private passing release-verifier receipt. Then
supported START uses inherited single mode with max_generation=1 (generations
0 and 1 only); STOP and cleanup require fresh readback. One run establishes
functionality and observed timing, not causal performance improvement.

## Historical sandbox receipt, October 9, 2026

This describes the separately authorized historical candidate, whose service
selected overlap. It is not the current deployment or an activation of this PR.
The reconciled source keeps overlap off by default.

The immutable build from source `535798a8b169e66b4857c740b49f065f138c3d72`
is private AMI `ami-0725f2a730143bced`, deployed through numeric launch-template
version 17. The isolated guest smoke passed with Python 3.12.3 and the exact
daemon digest. Builder and smoke resources were independently verified removed.
The mandatory release gate passed before START and again after cleanup.

Run 25 produced exactly generation 0 and generation 1 in inherited single mode.
The successor took ownership and reached terminal readiness; the predecessor
retired. Root launch to successor handoff was 78 seconds, and successor launch
to handoff was 31 seconds (one-second timestamp resolution). Sampled peak live
instances was two. Complete strict timing validation accepted 357 records from
two producers, with no loss, failed API calls or inherited DryRuns.

Root and successor launch-to-Python were 44.531 and 28.886 seconds. Runtime
imports were 295.267 and 352.671 ms, with separate family imports of 13.503 and
13.278 ms. SDK initialization was 249.868 and 258.279 ms. The paired validation
spans were 313.519 and 367.906 ms; observed API overlap was 164.698 and
248.149 ms. This one run proves functionality and records timings; it does not
establish a causal startup or whole-hop improvement. The inherited runtime
has no separate legacy functional-probe span; its self validation, terminal
readiness and actual handoff provide the functional evidence.

Supported STOP and cleanup completed. Readback confirmed both exact instances
terminated, their volumes and network interfaces absent, status alarms absent,
and the seed stack DELETE_COMPLETE. Request 26 completed, generation records
were removed, CURRENT returned to UNINITIALIZED, HOLD and LOCK were absent,
and the stable control state was paused with max_generation=1 and binary fanout
disabled. The normal bootstrap listener remains available.

Owner-only raw receipts remain under `.artifacts/ami`, `.artifacts/release` and
`.artifacts/trial`; final verification is `final-propagation-ready.json` and
`cleanup-verified.json`. Source validation passed 545 unit tests plus the
48-test recovered safety suite. Native CloudFormation validation and the real
smoke validated WaitCondition.Data without LanguageExtensions; cfn-lint E6101
was excluded narrowly for this native output because its inferred type is
inaccurate. Other template validation preserved existing unused-parameter
warnings. No merge was performed.
