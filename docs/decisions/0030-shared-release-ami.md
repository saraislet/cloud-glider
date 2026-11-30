# 0030 — One DynamoDB release record supplies the sandbox AMI

**Status** Proposed

## Decision

Store one immutable release record in the existing sandbox state table. Use
`PK=RELEASE` and `SK=<release-id>`. Bind the AMI ID to its account, Region,
full source commit, daemon archive digest and version, and smoke-test evidence.
Use a unique release ID per build because two builds of one commit can produce
different AMIs. Create the record conditionally. A retry must verify the
existing record matches the proposed contents exactly.

The operator selects a release ID once. Release tooling reads that record
consistently, verifies the image identity and evidence, and supplies the same
literal AMI ID to all four CloudFormation change sets. This fits the existing
templates and keeps the exact AMI visible during review.

| Sandbox stack | Existing parameter | Consumer |
| --- | --- | --- |
| launch-template | ApprovedImageId | EC2 launch template ImageId |
| foundation | AllowedImageId | Image-specific IAM policy |
| boundaries | AllowedImageId | Image-specific permissions boundary |
| bootstrap | AllowedImageId | Seed configuration and image verification |

CloudFormation has no native DynamoDB dynamic reference. An edit in DynamoDB
alone cannot update these deployed resources. All four change sets belong to
one release attempt and must name the same release and image. No runtime
DynamoDB lookup or new read permission for the guest is required.
[AWS dynamic references](https://docs.aws.amazon.com/AWSCloudFormation/latest/UserGuide/dynamic-references.html)

## Promotion and recovery

Serialize promotions per sandbox and keep the existing idle and propagation
checks. Preserve the prior active release and numeric launch-template version
throughout change-set execution. After all four stacks finish, compare their
actual AMI parameters and the image in the exact EC2 launch-template version
against the immutable record. Conditionally commit the new active release ID
on CONTROL together with the existing launch-template ID, version, digest,
artifact pins and BOOTSTRAP fingerprint. Restore and verify the listener and
retain the final release receipt. Publication and promotion never request START.

Stack updates can finish independently. If a step fails, keep starts blocked,
read back the actual stack states, and resume that release or reconcile the
changed stacks to the prior release. A failed final verification leaves the
deployment incomplete. A retry or rollback must verify the actual EC2 version
returned by CloudFormation, including when restoring a previous AMI creates
a new numeric version.

## Adoption

For the existing sandbox, first reconcile the deployed stack parameters, EC2
version and CONTROL pins. Backfill the verified current release as the rollback
baseline before using this workflow for a candidate. For a new sandbox the
foundation creates the state table, so its initial provisioning still needs
an explicit, verified seed AMI. Record that baseline once the table exists.
Restrict release-record writes and promotion to the operator release path and
preserve security administration of the boundary stack.

Acceptance checks cover inconsistent AMI inputs before execution, conflicting
release IDs, partial stack failure, a concurrent promotion, idempotent retry,
and rollback to a prior image with a new numeric launch-template version.

## Available tooling

`scripts/shared_ami_release.py --profile PROFILE publish MANIFEST.json` checks
the sandbox account, AMI metadata and source tag, versioned S3 archive digest,
and retained guest PASS from the deleted smoke stack before conditionally
publishing the immutable item. The JSON manifest has string fields
`release_id`, `account`, `region`, `image_id`, `source_commit`, `daemon_sha256`,
`daemon_artifact_bucket`, `daemon_artifact_key`, `daemon_artifact_version_id`,
and `smoke_stack_id`.

Use the same tool with `resolve RELEASE_ID` to obtain the four stack image
parameters from one consistent read. Pass `--change-sets REQUESTS.json` to
fill the image parameter in four prepared change-set requests. An explicit
conflicting image fails preparation. The read-only completion gate accepts
`--release-id` and checks the deployed stacks, template version, artifact tuple,
and CONTROL's `active_release_id` against the selected release. The original
explicit-pin gate remains available for releases that predate these records.

These commands cover publication, input resolution, and verification. The
coordinated promotion transaction and change-set execution are still proposed.
