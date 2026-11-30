# Bootstrap deployment and ten-generation trial receipt

Historical evidence from October 2026. Image IDs, launch versions, lifecycle
state and test counts below describe those recorded operations, not the current
deployment. This PR reconciles source and documentation; it performs no new
AMI build, deployment or live trial. Current approvals are owned by CONTROL
through [the release workflow](control-release.md).

The bootstrap source at `29aeee5` was deployed through a reviewed CloudFormation
UPDATE change set modifying only `BootstrapFunction.Code`, without replacement.
The deployed template was read back exactly. Existing IAM, release pins, AMI
`ami-03f92b7982c2432d2` and numeric launch-template version 18 were preserved.
No AMI rebuild, push or merge was performed. The template was uploaded as a
versioned object in the existing approved artifact bucket because its size
exceeds CloudFormation's inline template limit.

The local work has separate commits for instrumentation (`bbb9e60`), client
reuse (`6dd4427`), invocation-local AMI metadata reuse (`78ad186`), and the
prerequisite inherited live-cap transfer (`29aeee5`). The cap fix copies and
validates the existing value 3; it does not relax the daemon guard. An earlier
trial owned by the earlier-boot chat exposed the missing field. For any future
instrumentation-only ten-generation baseline, include the cap fix as well.
All 487 local tests, affected CloudFormation lint, renderer consistency,
repository safety checks and diff checks passed.

## Live functional evidence

Request 29 used supported CONTROL START, generations 0–9 including the seed,
binary fanout false and max_live_generations 3. Exactly ten independently
identified instances and nine handoffs passed. All nine predecessors terminated
and generation 9 owned its terminal node. No HOLD or unexpected branch was
observed. Sampled peak occupied instances was 3; the read-only watcher
sampled at approximately 3.3 seconds, so this is not continuous peak telemetry.

Supported STOP preceded complete timing verification: 10 producers and
2,790 records, complete sequence/hash coverage against all ten independently
expected identities, and zero reported drops or upload errors. Supported CLEANUP
was requested only after stopped lifecycle and settled submission checks plus
pre-cleanup inventory. Readback verified ten terminated instances, ten absent
root volumes, ten absent ENIs, absent generation alarms, DELETE_COMPLETE for the
exact seed stack and reconciled generation/state/lock records. Request 30 is READY,
propagation/bootstrap/cleanup are false, CURRENT is UNINITIALIZED, HOLD and
provisioning lock are absent, and CONTROL has the restored max_generation 1.
The persistent control plane, deployed AMI/root snapshot and approved release
artifacts remain retained.

## Timing boundaries

| Boundary | Observation | Independent sample count |
|---|---:|---:|
| START command beginning → seed LaunchTime | 8.389420 s | 1 |
| START command return → seed LaunchTime | 7.112358 s | 1 |
| Warm START handler duration, monotonic | 2.427504 s | 1 |
| CloudFormation CreateStack call duration | 0.333106 s | 1 |
| Seed launch → Python entry | 34.031017 s | 1 |
| Successor launch → Python entry, mean | 23.593303 s | 9 |
| Accepted-owner hop, mean | 27.888889 s | 9 |
| Seed launch → terminal ownership | 287 s | 1 |

The START invocation was warm (process-local invocation 2). Its logs contain
one DescribeImages call and no client reconstruction spans. An earlier
configuration-feedback invocation initialized this execution environment; AWS
reported 8.443 seconds invocation duration and 122.67 ms Init Duration. SDK
imports inside the handler are not included in AWS Init Duration. The initial
observation in another execution environment (rejected duplicate START) spent
3.602 seconds in SDK imports and 4.600 seconds constructing four clients; this
is not a matched comparison with successful START.

Within the successful START: process validation/submission took 1.790 seconds;
instance inventory 0.516 seconds; artifact retrieval, body reads and hashes
0.318 seconds; AMI describe 0.063 seconds; template verification 0.042 seconds;
command consumption 0.239 seconds. These spans are nested and must not be summed.
The expected DescribeStacks missing-stack response is logged as an API error,
then handled by existing logic; the enclosing process completed successfully.
Stream approximate creation time was 1791623068 and handler entry
1791623069.0266, but the source timestamp has whole-second resolution. The
submission event was 1791623071.228 and LaunchTime 1791623076; this approximately
4.77-second interval is post-acceptance CloudFormation/EC2 work before launch.

One warm START cannot establish a causal performance improvement. The earlier
17.07-second command-return-to-launch observation had a different execution
history. The 2,790 timing records are not independent START samples. Guest UTC,
operator UTC and AWS timestamps may have clock skew; LaunchTime and ownership
resolve to whole seconds. Missing spans remain missing, not zero. No post-launch
guest delay is attributed to CloudFormation work before launch. Live HOLD,
failed handoff and ambiguous readiness were not injected in this successful run;
those paths remain covered by local safety tests.

## Shared sandbox coordination

Another operator started request 28 during this chat's deployment/pre-start
window. A shell wrapper incorrectly continued to issue START after a final
preflight assertion failed. The lifecycle guard rejected that duplicate START,
with no second seed. Request 28 remained owned and cleaned by the earlier-boot
chat. This chat waited for its exact VERIFIED_CLEANUP receipt, paused READY
state and restored bound before starting request 29. No messages to other chats
were sent. Deployment-only success and each trial's evidence remain distinct.

Private owner-only receipts are ignored under `.artifacts/bootstrap-timing`,
including change-set review, versioned-template upload, exact deployed-template
readback, START/STOP/CLEANUP receipts, samples, timing records, functionality
proof, exact pre-cleanup inventory, cleanup verification and final paused state.
See [measurement semantics](bootstrap-performance.md).
