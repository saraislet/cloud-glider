# Boot optimization validation

Historical evidence from October 2026. Image IDs, launch versions, lifecycle
state and test counts below describe those recorded operations, not the current
deployment. This PR reconciles source and documentation; it performs no new
AMI build, deployment or live trial. Current approvals are owned by CONTROL
through [the release workflow](control-release.md).

These candidates were built and deployed after the separately authorized
Python-startup trial completed and its cleanup was independently verified. Follow the entire sandbox-release
procedure in [ami-build.md](ami-build.md), including private verification receipts.

## Separate comparisons

1. Baseline: current approved image/template.
2. Earlier start only: boothook template plus revised baked systemd unit.
3. Boot trimming only: make no removals until unit/package evidence identifies
   unnecessary work. The separate diagnostics patch gathers that evidence in
   isolated smoke tests; it does not change generation boot or disable services.
4. Combine only individually passing changes; retain identical source archive,
   instance type, AZ, network, collector settings and observer cadence for comparisons.

Capture several cold boots per variant, including EC2 LaunchTime, boot ID,
cloud-init stage timestamps/logs, service activation, both verifier contexts,
entrypoint, readiness publication and parent acceptance. Preserve private raw
systemd/cloud-init logs before termination. The smoke diagnostic summary contains
unit active/exit monotonic times and current state; a still-running cloud-final
unit has no completed duration. Parallel service times must not be summed.
Firmware/GRUB/kernel and early network delays need console evidence too.
Local fixture timings do not predict EC2 savings; report sample counts and
median/range separately for boot, imports and accepted handoff.

## Failure and recovery checks

An isolated profile-free smoke stack must still pass pristine-image checks: no
configuration/state, inactive and disabled daemon, exact digest/manifest, IMDSv2,
2 GiB root and retained free-space floor. This existing smoke does not exercise
the generation boothook or prove lifecycle safety. Before release, exercise the
actual rendered hook on an isolated ARM64 guest with a non-propagating test
configuration and a test unit: prove the network stage finishes, config is complete
before ExecStartPre, and startup precedes intentionally delayed final-stage work.
Test missing manifest, corrupt unit/archive and wrong digest; none may start the
runtime. Repeat the hook and reboot the same guest; verify no duplicate daemon,
no partial config reads and fresh identity/control checks on runtime restart.

Then, only under separately authorized bounded propagation, exercise disabled
control, HOLD, delayed networking/IMDS/API failures, ambiguous child health and
failed ownership transfer. Preserve predecessors and confirm no unapproved launches
or retirement. Use supported cleanup and exact resource/state readback receipts.
Do not relax network wait-online, time synchronization, entropy, cloud-init identity,
filesystem checks or integrity verification to improve a timing result.

## Evidence for trimming

The source already disables SSH and SSM on generation images and removes snapd.
The builder stops apt timers, but this alone does not establish their target-image
boot behavior. No retained unit-level boot evidence was found in the inspected
checkouts. No service has been demonstrated to cause the historical gap, so no
additional service is disabled by these patches. The smoke-only diagnostic helper
collects bounded, allowlisted unit properties without user data, credentials or
logs. Missing tools, unsupported units and timeouts produce unavailable diagnostics
and cannot turn a failed runtime smoke into a pass. Candidate service removals need
review of both measured startup impact and their maintenance/recovery role.

The helper is baked and included in the image integrity manifest. Its summary is
attached to the existing isolated-smoke result, using seven read-only systemctl
queries with a 0.5-second timeout each (up to 3.5 seconds of diagnostic waiting
plus process overhead). It runs after runtime smoke assertions, outside generation
startup measurements. Account for it when comparing total smoke duration.
A fresh build is required for this helper too. Neither patch is suitable for a
standalone Launch Template rollout against an unchanged approved image.

## Local verification receipt

On October 9, 2026, the combined candidates passed 479 unittest cases in 11.593
seconds using the available SDK test environment. The three diagnostics tests also
passed independently; earlier-start fixtures passed before diagnostics were added.
Repository safety checks, affected-template cfn-lint, Packer syntax-only validation,
installer shell syntax and diff whitespace checks passed. This is workstation
verification. Native systemd ordering, target cloud-init version behavior, ARM64
cold boot, release deployment and propagation failure paths remain untested here.
That initial local receipt preceded AWS operations; subsequent authorized build,
release, live trial and cleanup evidence is recorded below. No push or merge was performed.

The initial seed-only candidate was found incomplete for inherited successors:
`FamilySdkGateway.child_request` supplies its own user data. The corrected release
must bake the reviewed `inherited.user_data` boothook change as well as the unit,
and boot-order validation must exercise the actual launch-template, inherited seed, and successor scripts. No Python
startup/read-overlap changes from the other candidate are included.


## Authorized build and trial receipt

Fresh baked source `6e0c223b523a29d604fd89acb384f5094ec71860` and seed-template
commit `0c71076e694c74cf6e6cc37d969410e4a5067049` produced AMI
`ami-03f92b7982c2432d2`. All 481 workstation tests passed in 12.736 seconds,
repository safety checks and affected CloudFormation lint passed. Native
pristine smoke plus both actual inherited boot hooks passed on isolated t4g.micro
instances. Their stacks, instances and volumes were independently verified gone.
The coordinated release preserves live infrastructure and repins image/template
approvals, versioned archive and seed-template tuples, and numeric LT 18.

Request 26 used supported START, cap 1, binary false, and exactly two instances.
The real successor accepted ownership and the predecessor terminated. Supported
STOP closed both timing producers; 329 records passed complete sequence/hash,
zero-drop/upload-error and independently expected-identity verification. Supported
CLEANUP passed actual resource readback and reconciled state, advancing to idle
request 27. Final `verify_sandbox_release.py` receipt passed at
2026-10-10T02:25:37.935812Z with the normal listener enabled and propagation false.
Private receipts remain ignored and owner-only. See
[the timing comparison](boot-candidate-comparison.md) for measurements and gaps.

No additional service was disabled. Networking/IMDS faults, live ambiguous health,
failed handoff and repeated guest reboot were not injected in this run. The
superseded seed-only candidate `ami-07ad9dbf4bc207c3f` and backing snapshot were
retired after Anna Sarai explicitly authorized deletion; registration and snapshot
absence were verified. Other operators' retained images are outside this task's
deletion scope and are included in the private retention inventory.

A separately authorized generations 0–9 single-successor trial subsequently passed after correcting the bootstrap envelope to carry the approved three-live capacity value. See [the ten-generation receipt](ten-generation-early-boot-run.md) for the failed attempt, tested controller correction, complete timing data and final cleanup.
