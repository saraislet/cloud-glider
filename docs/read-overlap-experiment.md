# Startup imports and validation-read overlap

The EC2 entrypoint selects its backend before importing runtime code. Shared
errors, persistent AWS transport, DynamoDB conversion and lifecycle fences live
in `errors.py` and `sdk_common.py`; the legacy CloudFormation gateway/runtime
remain available only when selected. Package exports load legacy classes lazily.
The deterministic archive includes both shared modules.

`--overlap-validation-reads` is opt-in and rejected before SDK construction for
CloudFormation and timing-smoke modes. This candidate's immutable baked service
explicitly selects it through `CLOUD_GLIDER_OVERLAP_VALIDATION_READS=1`,
which only affects EC2 lifecycle mode and preserves CloudFormation/timing-smoke
compatibility. It overlaps only launch-template verification (including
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
