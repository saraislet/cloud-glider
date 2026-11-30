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

A timeout, unknown launch result or inventory conflict is NEEDS_ATTENTION. Keep
LOCK/PROVISIONING, CREATING status and closed cleanup gates while reconciling the
exact client token. Never clear a marker just because DescribeInstances returned
nothing: an accepted request may still be in flight. Do not use a new request ID
to bypass an ambiguous submission. Preserve EmergencyHold until operator recovery.

Timing retains `root_submit_epoch_seconds`, now sampled immediately before
RunInstances. Submission telemetry and lifecycle records use instance_id; historical
CloudFormation trial evidence retains its original meaning.
