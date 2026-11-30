# Bootstrap performance measurements

Historical evidence from October 2026. Image IDs, launch versions, lifecycle
state and test counts below describe those recorded operations, not the current
deployment. This PR reconciles source and documentation; it performs no new
AMI build, deployment or live trial. Current approvals are owned by CONTROL
through [the release workflow](control-release.md).

Bootstrap emits BOOTSTRAP_TIMING JSON through existing Lambda logs. No additional
AWS writes or permissions are required. SDK clients and transports are reused
within an execution environment; all lifecycle and validation reads remain fresh.
Scheduler construction is deferred until cleanup actually uses it. Approved AMI
metadata is fetched once per bootstrap invocation and checked for both image
readiness and launch-template/artifact agreement. It is never cached across requests.

Collect handler entry, module import, SDK imports/client initialization, command
consumption, validation, inventory, AWS calls, claims, fresh snapshots, seed
submission, bookkeeping and handler exit. Durations use monotonic nanoseconds;
UTC timestamps connect external boundaries. Nested spans must not be summed.
API response records retain AWS request IDs and retry counts when available;
errors record only their type. Pagination has an aggregate inventory span rather
than per-page API timing. Artifact validation includes body reads and hashing.

Correlate Lambda invocation ID, stream event ID/approximate creation time, command
sequence, lifecycle request ID and exact submitted stack ID. Obtain seed instance
identity and LaunchTime separately from approved read-only evidence. Stream age
and cross-service intervals have clock skew and source-resolution uncertainty.
First-invocation is process-local evidence, not a complete cold-start measurement:
combine Lambda Init Duration/REPORT with handler spans. Module import timing
excludes runtime startup; SDK imports are inside handler timing. Reset/reinitialization
and timeout cases can leave incomplete records. Missing spans remain missing,
not zero; telemetry loss is not lifecycle success evidence.

Report separately operator-write-to-handler, handler-to-CreateStack acceptance,
acceptance-to-seed-LaunchTime and LaunchTime-to-Python entry. Never attribute a
post-LaunchTime gap to earlier CloudFormation work. Report independent START
counts, cold/warm counts, missing records, release/configuration identities and
clock resolution. Existing single-cycle observations cannot establish causality.

These local changes do not authorize deployment or trials. After separate approval
and sandbox availability, compare instrumentation-only baseline with individual
client-reuse and AMI-read candidates under matched configuration, preserving
HOLD, fresh controls, ownership/fencing, deterministic submission and verified
cleanup between independent starts. Do not combine with an AMI candidate.
