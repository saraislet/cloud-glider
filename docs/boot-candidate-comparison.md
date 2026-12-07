# Boot candidate timing evidence

Historical evidence from October 2026. Image IDs, launch versions, lifecycle
state and test counts below describe those recorded operations, not the current
deployment. This PR reconciles source and documentation; it performs no new
AMI build, deployment or live trial. Current approvals are owned by CONTROL
through [the release workflow](control-release.md).

The newly built earlier-boot image is `ami-03f92b7982c2432d2`, encrypted snapshot
`snap-095416540c981a5e4`, baked source
`6e0c223b523a29d604fd89acb384f5094ec71860`, daemon SHA-256
`6fa4fb7072cab03608546573a92b6834e173a44dff833f7aa2456bc146c54266`.
The separately published inherited seed template includes commit
`0c71076e694c74cf6e6cc37d969410e4a5067049`. Python startup/read-overlap changes
from the other candidate are excluded.

## Native boot-order evidence

One profile-free t4g.micro cold boot per path, using the actual rendered hook,
baked unit and both image-verification contexts. A local oneshot probe replaces
the daemon's ExecStart; these results prove ordering, not lifecycle functionality.
Times below are seconds since guest boot, not EC2 LaunchTime.

| Boundary | Inherited seed | Inherited successor |
|---|---:|---:|
| Network-stage exit | 14.341555 | 15.595675 |
| Verified service probe start | 14.90 | 16.20 |
| Final-stage start | 15.94 | 17.25 |
| Intentionally delayed final-stage end | 30.94 | 32.25 |

Pristine smoke independently passed exact archive/image integrity, current EC2
contract, disabled daemon, clean state and 632,254,464 free bytes. Both native
boot-order tests passed. Exact CloudFormation stack deletion, instance termination
and absent root-volume readback were verified for all three isolated tests.
These tests do not establish which firmware/kernel/cloud-init work causes the
launch-to-Python gap; no extra service was disabled.

## Live timing comparison

The new AMI completed request 26 with exactly one successor (cap 1, binary
fanout false), accepted terminal ownership and predecessor termination. Its
independent collector receipt verifies 2 producers and 329 records, complete
sequences/hashes and zero reported drops/upload errors. No DryRun or failed AWS
API call appears in either candidate receipt.

| Boundary | Python candidate | Earlier-boot AMI | Historical baseline |
|---|---:|---:|---:|
| Seed launch to Python entry | 44.531004 s | 35.652834 s | 33.463617 s |
| First successor launch to Python entry | 28.885517 s | 23.945034 s | 22.966909 s |
| First successor launch to accepted ownership | 31 s | 26 s | 27.727 s |
| First accepted-owner hop | 32 s | 28 s | 29.621 s |
| Seed launch to first successor ownership | 78 s | 65 s | 64.727 s |

Python candidate `ami-0725f2a730143bced`, source
`535798a8b169e66b4857c740b49f065f138c3d72`, LT 17, inherited request 25,
cap 1 and binary fanout false: 2 producers, 357 timing records, complete
sequences/hashes and zero reported drops/upload errors. Historical
`ami-0d79bff01a0f1a1db`, source
`88c653edc44f1ffe9bc1f52d96a7a394460a34ac`, request 16, legacy EC2 backend,
cap 9: 10 producers, 1,930 timing records, independently revalidated complete.
The historical all-instance launch-to-Python mean is 24.663494 s, median
23.063290 s, range 21.329884–33.463617 s (n=10); accepted-owner hop mean
30.934889 s, median 29.942 s, range 28.032–34.570 s (n=9).

These are observed endpoints with different runtime/configuration histories,
not causal treatment estimates. LaunchTime and family ownership fields resolve
to whole seconds; guest UTC versus AWS clock may have skew. Do not sum nested
import spans. STATE.ready_at is heartbeat-updated; earliest retained publication
is sampled and may miss its initial value. A separate inherited-family functional
probe span is unavailable. Generation console access was unavailable under the
existing read roles; missing firmware/kernel timing remains unknown. Smoke-only
unit diagnostics must not be presented as live generation timings.

Private evidence is retained under `.artifacts/release`, `.artifacts/trial` and
`.artifacts/comparison`; these directories are ignored and owner-only. No FSR,
paid volume initialization, IAM expansion, merge or combined candidate is included.

## Common guest and startup boundaries

Each candidate cell below is one seed / one successor, respectively. Timing
spans use monotonic clocks; guest milestone uptime has 0.01-second resolution.

| Boundary | Python candidate seed / successor | Earlier-boot seed / successor |
|---|---:|---:|
| Python entry, guest uptime | 20.20 / 11.55 s | 19.28 / 11.62 s |
| Entry to completed SDK initialization, guest uptime | 1.25 / 1.47 s | 1.62 / 1.53 s |
| Reconstructed initial validation API envelope | 0.312296 / 0.365381 s | 0.228219 / 0.338979 s |
| Runtime import span | 0.295267 / 0.352671 s | 0.436215 / 0.379850 s |
| SDK span | 0.249868 / 0.258279 s | 0.265150 / 0.265042 s |
| Launch to earliest retained ready publication | 46 / 30 s | 37 / 25 s |
| Launch to accepted ownership | 46 / 31 s | 37 / 26 s |

The initial validation envelope runs from the first of the initial exact-template,
image and instance reads beginning to the last finishing, reconstructed from API
UTC completion timestamps and monotonic durations. It includes gaps and differs
from the tiny in-memory identity comparison. Python's runtime and EC2 import
spans nest; the boot candidate imports EC2 afterward. Python separately times
family imports (0.013503 / 0.013278 s); the boot candidate includes them in SDK
initialization. Do not add or directly equate differently scoped labels.

The successor's guest-uptime entry is essentially unchanged (11.55 versus
11.62 seconds), although launch-to-entry wall time is lower. Consequently the
4.94-second observed successor difference cannot be attributed to the earlier
hook from this run. The residual includes launch-to-guest startup and possible
clock differences; no firmware/kernel or EBS-init attribution is established.
The seed's guest entry changed by 0.92 seconds. More matched repeated boots are
required for an effect estimate.

For the new run, the supported START command completed at
2026-10-10T02:20:22.930858Z and seed LaunchTime was 02:20:40Z: 17.069142 seconds
from command response to launch, plus 2.065766 seconds for the command itself.
This aggregate includes stream/Lambda/bootstrap/CloudFormation work; it is not a
Lambda-only duration. The Python run retained only watcher-start-to-launch
(52.129571 seconds), an unmatched reference that includes sequencing delay; no
matched bootstrap improvement claim is possible.

Live unit-stage/console timing remains unavailable under current read roles.
Native ordering and smoke diagnostics cover separate instances. Failure-path
safety checks passed locally; networking/IMDS faults, ambiguous health, failed
handoff and repeat/reboot behavior were not injected in this bounded live run.

## Final operational receipt

Supported STOP and CLEANUP completed. Both exact trial instances are terminated;
their volumes, ENIs, status alarms and seed stack are absent. No generation rows,
provisioning lock, HOLD or live project instance remains. Request 27 is READY with
cleanup COMPLETE, CURRENT UNINITIALIZED, no pending command and propagation false.
The normal listener is healthy, and final release verification passed at
2026-10-10T02:25:37.935812Z for AMI `ami-03f92b7982c2432d2` and LT 18.

The deployed AMI/root snapshot and prior tested Python release remain available.
The superseded seed-only AMI `ami-07ad9dbf4bc207c3f` / snapshot
`snap-0acebc3663768a33b` were later retired after explicit operator authorization;
registration and snapshot absence were independently verified.
Unrelated retained images were inventoried without expanding deletion scope.

The later authorized [ten-generation run](ten-generation-early-boot-run.md) provides nine observed ownership hops and its final paused release receipt. It also records a tested bootstrap capacity-field transfer fix, deployed separately from the baked image.
