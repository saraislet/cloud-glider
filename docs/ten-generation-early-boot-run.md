# Ten-generation earlier-boot AMI run

Historical evidence from October 2026. Image IDs, launch versions, lifecycle
state and test counts below describe those recorded operations, not the current
deployment. This PR reconciles source and documentation; it performs no new
AMI build, deployment or live trial. Current approvals are owned by CONTROL
through [the release workflow](control-release.md).

Anna Sarai authorized a ten-generation single-successor run on October 9, 2026.
The new AMI `ami-03f92b7982c2432d2` was already deployed; a fresh read-only release
gate verified it before the run. Baked source is
`6e0c223b523a29d604fd89acb384f5094ec71860`, archive SHA-256
`6fa4fb7072cab03608546573a92b6834e173a44dff833f7aa2456bc146c54266`, approved
seed-template commit `0c71076e694c74cf6e6cc37d969410e4a5067049`, and numeric LT 18.

## Configuration failure and controller correction

The first attempt, request 27, created one seed and no successor. CONTROL already
had the approved three-live ceiling, but bootstrap omitted `max_live_generations`
from the immutable inherited envelope. The actual seed's CloudFormation parameters
showed the field missing. The baked daemon constructor requires it to equal 3
for a single-successor cycle above generation 1 and failed closed. STOP and
supported CLEANUP were independently verified before changing the controller.
The final failed-attempt export contains 15 startup invocations / 120 records,
with complete sequence/hash receipts. It is failure evidence, excluded from the
successful trial's performance statistics.

Commit `936909c` copies the validated CONTROL field into inherited settings and
adds a regression test against the real FamilyDaemon constructor at depth 9.
All 482 tests passed; generated-template consistency, CloudFormation lint,
repository safety and whitespace checks passed. A reviewed CloudFormation change
set changed only BootstrapFunction code. The actual deployed body was patched
minimally and published as a versioned S3 template because it exceeds the inline
body size limit. No permissions, resource replacements, static deployment
parameters, daemon guard or AMI content changed. An active envelope was never
rewritten. No new bake was required for this controller-only correction.

## Successful request 28

The retry seed's actual approved configuration was verified: `max_generation=9`,
`max_live_generations=3`, binary fanout false. Ten t4g.micro instances in us-west-2a
followed only paths `r`, `r0`, ... `r000000000`; nine successors accepted ownership,
all nine predecessors terminated, and generation 9 became terminal owner.
Authoritative EC2/DynamoDB evidence is retained privately.

The independent export validator matched all ten expected instance/source/digest
identities and verified 10 producers / 3,545 records, complete sequences and
hashes, zero reported drops/upload errors, and no unexpected failed AWS API call.
No daemon restart occurred in the successful trial. This inherited-family path
used real continuation launch receipts; it recorded no EC2 DryRun call.

| Metric | This run | Historical ten-generation baseline |
|---|---:|---:|
| Seed launch to Python, n=1 | 37.154 s | 33.464 s |
| Successor launch to Python mean, n=9 | 23.091 s | 23.686 s |
| Accepted-owner hop mean, n=9 | 26.778 s | 30.935 s |
| Accepted-owner hop median | 26.000 s | 29.942 s |
| Accepted-owner hop range | 23–32 s | 28.032–34.570 s |
| Seed launch to terminal ownership | 280 s | 313.520 s |
| Sampled peak live | 3 | 3 |

This is one successful trial with nine dependent hops, not nine independent
experiments. The historical baseline used AMI `ami-0d79bff01a0f1a1db`, legacy EC2
runtime/source `88c653edc44f1ffe9bc1f52d96a7a394460a34ac`, and different
continuation/readiness machinery; its 10 producers / 1,930 records were independently
revalidated. The observed differences do not establish a causal AMI speedup.
The smaller Python candidate had one handoff at 32 seconds; it is not a matched
nine-hop benchmark. See [the candidate comparison](boot-candidate-comparison.md).

Successor launch-to-Python median is
21.476 seconds, range
20.341–29.811 seconds.
The nine ownership hops were 32, 25, 25, 26, 23, 30, 26, 25, 29 seconds.
START command response to seed EC2 launch was
15.792 seconds; this aggregates stream,
Lambda, bootstrap and CloudFormation work and is not Lambda-only duration.

| Generation | Launch to Python (s) | Python guest uptime (s) | Launch to accepted ownership (s) |
|---|---:|---:|---:|
| 0 | 37.154 | 10.82 | 39 |
| 1 | 29.811 | 11.48 | 31 |
| 2 | 21.352 | 12.02 | 23 |
| 3 | 21.350 | 10.02 | 23 |
| 4 | 20.923 | 12.60 | 23 |
| 5 | 20.341 | 11.96 | 22 |
| 6 | 24.743 | 12.38 | 28 |
| 7 | 22.301 | 12.97 | 24 |
| 8 | 21.476 | 10.15 | 23 |
| 9 | 25.521 | 13.19 | 27 |

LaunchTime and ownership fields have one-second resolution. Guest uptime has
0.01-second resolution; guest UTC versus EC2 time can have skew. Firmware, kernel,
cloud-init stage and live console timings remain unavailable under current read
roles. Do not attribute residual delays to a service or EBS initialization. No
additional service, FSR, paid volume initialization or combined Python candidate
was introduced. The single successor functional-probe duration remains unavailable.

The observer had a 3-second minimum sleep, not a guaranteed 3-second cadence:
actual sample intervals had median 3.291 seconds,
mean 8.474 seconds, and a maximum
336.409-second gap while gathering live timing streams.
Peak live is sampled and may miss brief changes. Retained ownership timestamps
and complete producer records support timing boundaries independently of that gap.
Earliest observed STATE.ready_at remains sampled and is overwritten by heartbeats.

## Cleanup and retention

Supported STOP and CLEANUP are verified. All ten exact instances are terminated;
their volumes and ENIs, all ten status alarms, and the seed stack are gone. No
generation row, provisioning lock, HOLD or live project instance remains. Request
29 is READY / cleanup COMPLETE, CURRENT is UNINITIALIZED, and propagation is false.
The previous smaller cap (`max_generation=1`, binary false) was conditionally
restored only after cleanup. The listener is healthy and the final read-only
release gate passed at 2026-10-10T03:39:25.143000+00:00, still pinning AMI
`ami-03f92b7982c2432d2` and LT 18.

Anna Sarai explicitly authorized deletion of superseded seed-only AMI
`ami-07ad9dbf4bc207c3f` and snapshot `snap-0acebc3663768a33b`; exact registration
and snapshot absence were verified. Current earlier-boot and prior tested Python
images remain available. Unrelated operator images are outside the deletion scope.
Private receipts are owner-only under `.artifacts/trial10` (failed attempt),
`.artifacts/trial10-retry` (successful retry), and `.artifacts/release`. No push or
merge was performed.
