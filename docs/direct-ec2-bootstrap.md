# Direct EC2 bootstrap operations

Use the existing CONTROL START, STOP and CLEANUP switches. START submits one root
through RunInstances using CONTROL's approved numeric pin. BOOTSTRAP.instance_id
and GEN#r RESOURCE#instance-id replace the seed stack identity. Do not create a
seed stack or set an exact CloudFormation URL for the Lambda.

Release with `scripts/release_sandbox.sh`. Its configuration remains
`config/sandbox-release.yaml`. The coordinator conditionally marks CONTROL
UPDATING, pauses the listener, replaces only the reviewed bootstrap runtime policy,
code, environment and boundary, applies coordinated pins and verifies the deployed
runtime contract before publishing READY. Unrelated live resources and policy
extras remain intact. Inspect its private change-set receipts before recovery;
resume only with the recorded token after the previous process has stopped.

An idle migration is mandatory: no generation records, live instances, active
commands or provisioning markers. Legacy stack-owned cycles must be cleaned with
the old controller or explicit external operator recovery before deployment.
Historical cleanup-stack fields in a completed BOOTSTRAP record are only receipts;
active stack_id fields block launch/cleanup.

For an explicitly authorized one-root functional smoke, run
`python scripts/smoke_ec2_bootstrap.py` with the release dependencies installed.
It uses the configured release/observer profiles and `glider-operate`, conditionally
sets maximum generation to zero, invokes the supported START command, requires
cycle-bound daemon readiness, verifies there is exactly one instance, then invokes
CLEANUP. It restores the original depth only after idle checks and verifies root
volume/interface removal. It incurs one short t4g.micro run. Keep its private
`.artifacts/direct-bootstrap-smoke-*/` receipts. Run the normal release verifier
again afterward to retain proof that pins agree and propagation is disabled.

During cleanup, a root provisioning marker can be released when an exact EC2
client-token lookup verifies the instance against the cycle, root path, and
pinned launch template. Cleanup writes inventory, settles the bootstrap
request, and removes the marker in one transaction. Missing or conflicting
evidence keeps the marker and launch gates closed. After bounded retries,
cleanup reports the blocker in NEEDS_ATTENTION. Do not use a new request ID
to bypass an ambiguous submission. Preserve EmergencyHold until operator recovery.

Timing retains `root_submit_epoch_seconds`, now sampled immediately before
RunInstances. Submission telemetry and lifecycle records use instance_id; historical
CloudFormation trial evidence retains its original meaning.

## Sandbox validation on 2026-11-30

PR #40 merged as `d26ff29d7fa37b7c54d4aae04560ecdbbf11532b` after 536
local tests and the GitHub safety-contract job passed. The coordinated deployment
passed its release gate with the listener restored. Actual IAM role inline
policies and the default bootstrap-boundary version were read back: both expose
EC2 root launch permissions and no CloudFormation actions. Persistent control
plane stacks continue to use CloudFormation.

One bounded root smoke exercised START for cycle 30. The Lambda launched instance
`i-0abcb9e25a0161040` with the `cg-root-` token, numeric template version 20,
inherited path `r`, and no CloudFormation ownership tag. Exactly one cycle instance
was found. Its daemon wrote matching cycle/configuration readiness with
`daemon_live=true` and `continuation=BOUNDARY`; no successor could be launched at
depth zero. CLEANUP terminated the root and rearmed cycle 31. Root volume
`vol-032795c64e416f72d` and interface `eni-0834c5d07738cc364` were verified absent.
Maximum generation was restored to 1; propagation, bootstrap and cleanup switches
were false, CURRENT was UNINITIALIZED, and no generation records remained.

The existing AMI `ami-06898b02893473c5f` and launch template
`lt-09e12d4ca882601db` version `20` remain approved. No software baked into the image
changed, so no AMI rebuild was needed. The final release gate reported
SANDBOX_PROPAGATION_READY with `bootstrap_backend=ec2`. This is one functional
smoke, not a propagation-performance benchmark.

Private receipts retained in the implementation worktree:

- `.artifacts/sandbox-release/20261130T224229Z-167604c2/propagation-ready.json`
- `.artifacts/direct-bootstrap-smoke-527269ab5cc04f0e9f597b747a6ac176/root-ready.json`
- `.artifacts/direct-bootstrap-smoke-527269ab5cc04f0e9f597b747a6ac176/complete.json`
- `.artifacts/direct-bootstrap/iam-runtime.json`
- `.artifacts/direct-bootstrap/propagation-ready-after-smoke.json`

The listener had all five required filters during the smoke. The completion gate
now compares their parsed content explicitly rather than relying only on Enabled/OK.
Raw receipts remain private.
