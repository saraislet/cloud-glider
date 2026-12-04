# 0030 — CONTROL owns the approved sandbox launch configuration

**Status** Accepted; sandbox adopted on 2026-11-30 with a passing private release receipt.

The fingerprint scope is superseded by [decision 0032](0032-artifact-only-approval.md);
CONTROL ownership and the coordinated release protocol remain unchanged.

## Decision

Keep the approved AMI, artifact identity, numeric launch-template pin and
configuration fingerprint together in CONTROL/GLOBAL. This supersedes the
earlier proposal for separate immutable RELEASE records. The operator selects
the release through CONTROL; the YAML configuration contains only stable
deployment settings. Historical RELEASE tooling remains available for old
records but is not used by the new coordinator.

BOOTSTRAP/REQUEST references CONTROL's release revision and retains its own
lifecycle state. The fingerprint excludes itself and transient release/operator
status fields. Migrated START checks require READY, a valid CONTROL fingerprint,
a matching BOOTSTRAP revision and matching deployed image identity. Legacy
requests retain their existing fingerprint checks until offline adoption.

CloudFormation has no native DynamoDB dynamic reference. The operator command
`scripts/release_sandbox.sh` reads a consistent snapshot, supplies literal AMI
parameters to all four stacks, and verifies the actual deployed values. It uses
the existing security administration path for boundaries and release path for
the remaining stacks. CloudFormation's resulting numeric launch-template version
is committed back to CONTROL with its digest and BOOTSTRAP revision atomically.

Promotion occurs only while cleaned and idle. Conditional ownership, a paused
listener and an UPDATING state block START during deployment. The final gate
runs before READY; any incomplete or failed promotion keeps START blocked.
Retries require inspection and explicit transfer of the failed owner's token.
No release operation requests START, changes generation bounds, or enables
propagation. IAM roles and permissions are not expanded by this decision.

The initial adoption reconciles existing stack values and CONTROL, validates
the exact current image's guest evidence, and installs the compatible controller
while the old listener is paused. New-sandbox foundation provisioning still
requires an explicit seed image before its state table exists; this command
targets adoption and promotion of the existing sandbox.

See [the configuration, migration and recovery runbook](../control-release.md).
