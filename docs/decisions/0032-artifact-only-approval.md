# 0032 — Approve only the AMI and daemon artifacts

**Status** Accepted by operator direction; live migration requires a coordinated
idle release promotion.

## Decision

The release approval fingerprint (`CONTROL.control_sha256`, also used by legacy
prepared requests) covers only these artifact identity fields:

- `approved_image_id`
- `daemon_artifact_bucket`
- `daemon_artifact_key`
- `daemon_artifact_version_id`
- `daemon_artifact_sha256`

Hash their DynamoDB attribute-value representation with the existing canonical
JSON encoding and SHA-256. This supersedes decision 0030's full-CONTROL approval
scope. Binary fan-out, depth, timing, template/deployment pins, release metadata
and future nonartifact settings do not participate in artifact approval.

Changing run settings with the same approved artifacts must not require another
release promotion. START still requires a READY release and matching lifecycle
revision, validates run settings and deployed artifact identities, honors HOLD
and cleanup gates, and pins the complete inherited configuration for that cycle.
The full cycle digest remains unchanged and continues to distinguish chain and
binary configurations. Active cycles never adopt subsequent CONTROL edits.

The controller compares the full launch configuration again immediately before
submission to detect concurrent changes independently of the narrowed approval
hash. Template integrity and numeric launch-template consistency checks remain.
Changing executable deployment inputs still requires their deployment checks;
excluding them from artifact approval does not skip those checks.

## Migration

Do not reinterpret or manually overwrite a stored full-CONTROL hash. After the
active cycle is finished and cleaned, use the existing release coordinator to
deploy the new bootstrap implementation and conditionally migrate the approval
hash and lifecycle revision while START is blocked. Only its passing release
gate can restore READY. Existing artifact and smoke evidence may be reused when
valid; no new AMI build is required solely for this hashing change. See the
[release runbook](../control-release.md#migrate-to-artifact-only-approval).

The duplicated fingerprint implementations are needed because the bootstrap
Lambda is deployed as standalone source. Tests verify they agree, reject AMI or
daemon identity drift, accept next-run settings changes, preserve the complete
cycle digest, and still reject launch-input changes during submission.
