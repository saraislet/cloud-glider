# Boot optimization validation

These patches are local candidates, not a deployed release. Shared sandbox
build/release/trial operations must wait until the Python-startup chat completes
and require separate operator authorization. Follow the entire sandbox-release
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
