# Boot and API timing collection

The daemon emits schema-1 JSON diagnostic records locally. Timing is never a
readiness signal or input to controls, admission, ownership or retirement. Raw timing instrumentation makes no extra AWS calls. The optional durable
exporter below adds bounded CloudWatch writes using the existing log group and
permissions. A rebuilt, verified baked image and reviewed immutable pins
are required to activate this source change. Deploying or running a benchmark
requires separate operator authorization.

## Record boundaries

- `boot_timing` / `baked_image_verification`: manifest/hash verification duration,
  including failed verification. User data and the unit's ExecStartPre both run
  the verifier, so expect two records; their journals identify the context.
- `boot_timing` / `entrypoint_started`: earliest instrumented daemon entry point,
  before importing the daemon and boto3. Interpreter startup before this marker
  is not separately measured.
- `boot_timing` / `runtime_imports`, `ec2_runtime_imports`, `sdk_initialization`:
  import and gateway construction durations. Gateway initialization includes
  IMDSv2 lookups and persistent client creation, not individual IMDS timings.
- `phase_timing` / `startup_identity_validation`, `candidate_functional_probe`
  and existing lifecycle phases: aggregate daemon checks. The candidate probe
  ends before STATE publication; it does not prove that the parent accepted it.
- `api_timing`: one record per SDK invocation, including each pagination page,
  success, AWS error and transport failure. It records service, operation,
  duration, outcome, error code, DryRun flag and instance/generation/request
  correlation. No parameters, responses, credentials, exception messages or
  user data are copied into timing records. Expected `DryRunOperation` remains
  an `AWS_ERROR` at the SDK boundary; use the error code and lifecycle result to
  identify a passing continuation check. Request serialization, credentials,
  transport and service latency are combined. Streaming response body reads
  after the invocation returns are excluded.

Durations use a monotonic clock. UTC timestamps indicate record completion;
existing phase records additionally retain phase start. `boot_elapsed_seconds`
is Linux `/proc/uptime`, or null if unavailable. It gives local boot-relative
milestones, not EC2 launch-relative durations. Do not subtract uptime across
instances. Repeated entry points can indicate a service restart.

## Capture before retirement

Local journals disappear with instance deletion. The durable collector below
exports the timing records to the existing operations log group. CloudTrail does
not contain internal durations. Require complete receipts for every independently
identified instance after termination; missing receipts mean failed collection.
Do not add a pause or weaken retirement gates to collect logs.

Kernel/systemd and cloud-init logs are needed
to separate pre-daemon boot delays: uptime alone cannot attribute time to network
readiness, cloud-init or disk reads. Do not sum overlapping systemd unit times.
Retain raw logs privately under the audit logging contract. Timing IDs are for
private correlation; sanitize public summaries.

Compare repeated runs with identical instance type, AZ, image and observer
cadence. Record launch → verifier → entry point → first completed candidate
probe → published STATE → accepted handoff separately. Report API count and
latency by service/operation, expected DryRuns, errors and retries, plus sample
count and median/range. Use retained launch/handoff evidence for whole-hop time;
account for cross-host clock skew and observer sampling delay. Instrumentation
adds local log I/O; quantify its overhead during the next bounded benchmark.

## Durable collection

The revised baked runtime enables bounded background collection into the existing
`daemon_operations_log_group`. The daemon enqueues only allowlisted timing fields;
no request parameters, response bodies, exception messages or secrets are sent.
A dedicated persistent CloudWatch Logs client runs off the measured API path,
with one SDK attempt and 0.5-second connection/read timeouts. It is not instrumented.
Batches contain at most 32 records and are assembled for up to 0.2 seconds. Queued
messages are bounded to 2 MiB/2048 records; an in-flight batch adds at most 512 KiB,
and pre-client import records are bounded to 128 records. Queue overflow and
upload failures are diagnostic losses, never lifecycle failures or retries.

User-data and ExecStartPre verifier records use a bounded 64 KiB spool per boot.
The runtime imports user-data verification and only the current systemd invocation's
pre-start verification. A system-interpreter failed-start helper is externally
bounded to three seconds; it attempts export if verification or the runtime entry
interpreter fails before normal collection starts. Missing SDK/library files or
credentials can still prevent diagnostics: absence of a receipt must be treated
as failed collection, never as an empty successful capture. The helper runs only
on startup failure; it cannot clear failed verification or run the lifecycle.

Every collector producer uses stable boot/cycle/generation/instance/source
correlation, unique sequence IDs, and a terminal count/SHA-256 receipt. Read-only
validation deduplicates identical records and rejects missing sequences, conflicting
duplicates, corrupt messages, mismatched identity, loss counters or absent markers.
Successful boot validation also requires both verifier contexts and all early
entry/import/SDK phases. Validate records retrieved after instance termination.

A drain is limited to 1.5 seconds after `run()` returns. It is not a handoff gate,
and can race an already authorized successor retirement. No receipt means incomplete
collection. For the operator-approved best-effort diagnostic run, prove that
actual timings reach CloudWatch before starting, then measure post-termination
coverage and loss rather than requiring complete receipts for every generation. The read-only executable `--timing-smoke` path
initializes actual imports/SDK/identity and describes only its own instance; it
cannot read/write lifecycle state, launch successors or invoke emergency hold.

Collection has CPU, allocation, network and potential post-run exit overhead.
Measure enabled/disabled initialization, enqueue latency, CPU, and exit/retirement
impact separately. Never claim zero overhead or infer boot speedup from a single
instrumented run. Failed delivery cannot delay lifecycle operations; a bounded
shutdown wait remains visible in measurements.

The failed-start helper imports an independently installed stdlib exporter, not
the failed daemon package or gateway. It still depends on the AMI-installed SDK
libraries for transport; SDK corruption can prevent delivery. Runtime-start
markers are scoped to the current systemd invocation, so an earlier crashed
producer cannot suppress later startup-failure diagnostics. The collector
initialization and client-initialization durations are included explicitly.
The local `collector_shutdown` record supplies drain and process CPU timings
for isolated paired smoke measurements; it is emitted after sealing and is not
a durable timing receipt.

## Initial overhead measurement

Three alternating enabled/disabled synthetic runs on the operator workstation
(Python 3.14, 2000 records each, immediate fake transport) measured median enqueue
latency of 4.96–5.38 microseconds and p99 of 8.42–10.17 microseconds with collection
enabled. Process CPU was 10.65–12.36 milliseconds per 2000 records, including the
background fake-sink worker. These are local bounds for the tested workload, not
measurements of AMI startup, AWS networking, or retirement. Real paired smoke
results and live sample coverage must accompany any deployment/run conclusions.

The operator accepts partial diagnostic collection for the initial live rerun.
Report each phase's observed sample count and instance coverage beside its mean
and median. Never replace a missing duration with zero or present partial captures
as complete. Lost final receipts can obscure exact losses and bias averages toward
instances that survived long enough to upload; retain available sequence gaps,
completion counters and upload errors as evidence. Lifecycle safety requirements
are unchanged by acceptance of diagnostic loss.

## Offline binary-family report (generations 0–9)

Run `python3 scripts/family_timing_report.py report manifest.json records.json`.
The output is JSON. Use one run's exported timing records, decoded as a JSON
array in the same format as the receipt verifier. The manifest contains
`request_id` (string), `instances` (independent inventory mapping binary paths
such as `r` and `r01` to EC2 instance IDs), `root_submit_epoch_seconds` from
the matching bootstrap submission log, and `clock_error_seconds` (a defensible
upper bound on each endpoint's wall-clock error, including timestamp precision).
Use null for unknown root submission or clock accuracy. The root boundary is
submission of the seed stack's CreateStack request. Reconciliation leaves an
unknown original submission time null. Keep inputs and reports private.

Each interior node queues up to two first launch submissions, successful launch
returns, and accepted ownership transfers. Each node also records first successful
readiness publication, and a leaf records its terminal state update. Publication
and acceptance timestamps are client observations after successful writes.
Recovery of an already-owned child does not synthesize a fresh acceptance.
Records carry the exporter identity and the subject path. The kernel/cloud-init snapshots described below are enabled in this source release. Formatting and uploading new
daemon milestones run on the existing bounded exporter worker.
Set `CLOUD_GLIDER_FAMILY_MILESTONES=0` before daemon startup for baseline
collection with the existing telemetry enabled.

The report includes 1,022 possible hops, 511 paired sibling comparisons and
512 branches. It takes the earliest observation of each milestone and rejects
conflicting duplicate record IDs. Per-stage distributions compare each node's
median within the stage, with both instance and event counts. Repeated SDK calls
are grouped by operation. Intervals with absent or reversed endpoints are omitted.
Generation completion requires all expected acceptances (first readiness at the
root). Branch totals require nine measured hops, with the root's readiness
starting the first. The end-to-end interval ends at first confirmed LEAF.
Receipt loss and missing streams remain visible. A pass requires coverage and
receipt validation; near a limit the clock bound can make a verdict undetermined.

For overhead, use `python3 scripts/family_timing_report.py overhead pairs.json`.
Supply an array of at least two matched trial pairs. Each pair has `baseline`
and `instrumented` maps from all 1,022 non-root paths to elapsed hop seconds.
Measure both arms independently using identical observation boundaries and
precision. Match image, instance type, placement, workload and observer cadence.
Hops share ancestors within a run. This is a descriptive comparison across
the supplied trials. The increase in pooled median must be strictly below 1%
of baseline median and the increase in nearest-rank p95 strictly below one
second. Local exporter measurements do not establish production hop overhead.

## Optional startup and validation-read experiments

The launch-template, inherited seed/successor, and legacy generation user-data
paths capture `user_data_entry` using shell builtins before configuration or
Python startup. The verifier replays the original epoch and uptime into its
bounded timing spool. Missing or invalid timestamps produce no marker; the
marker has no duration and must not be counted as a completed phase. A failure
before verification can lose it. Existing images do not gain this marker.

`scripts/profile_timing_records.py records.json --expected-instances instances.json`
produces a read-only, explicitly unvalidated partial profile from retained JSON
and independently expected instance IDs. It reports duration sample counts,
instance coverage, absent identities and completion-receipt counters. It rejects
foreign identities and conflicting duplicate record IDs. Missing durations remain
missing. This profiler does not replace strict receipt validation.

The optional startup import split and bounded two-read overlap are documented in
[the experiment runbook](read-overlap-experiment.md). Serial validation remains
the default in both the executable and baked unit; activation requires explicit
selection in a reviewed immutable startup configuration. No trial is part of
this source reconciliation.

## Early boot profiles

The diagnostic exporter records two `boot_profile` snapshots, when its worker
starts and five seconds after the first collection finishes. This is read-only
work on the existing export thread: readiness, launch, handoff and retirement do
not await it. The worker does not wait for a future snapshot during shutdown.
Four subprocesses each have a 0.7-second deadline and bounded output; status JSON
is limited to 64 KiB. Collection elapsed time is itself recorded. Collection can
consume CPU and delay diagnostic uploads; it is not free instrumentation.

Snapshots retain systemd manager boot timestamps, start/exit/activation timestamps
and states for an explicit set of boot units, selected kernel journal milestones,
cloud-init `/var/lib/cloud/data/status.json` stage start/finish times and error counts, and available
`systemd-analyze time` component durations. Raw journals, kernel command lines,
service environments, cloud-init user data and error text are never exported.
Unavailable sources and stages still in progress remain explicit. Inactive or
missing units do not acquire invented zero durations.

`value_seconds` for manager and unit timestamps is systemd's monotonic boot
time. Kernel milestones use the kernel source timestamp
`_SOURCE_MONOTONIC_TIMESTAMP`, never journal receipt time; missing source clocks
remain unavailable. Cloud-init `start_seconds`/`finish_seconds` preserve the
status file's reported clock (`clock=cloud_init_reported`), which can vary by
cloud-init version. Use their same-stage difference for duration; do not treat
them as Unix epoch timestamps. Snapshot `timestamp` and `boot_elapsed_seconds`
permit approximate boot/UTC conversion; EC2 launch/guest UTC differences still
have an unknown clock error.
Systemd unit intervals can overlap and represent elapsed service execution or
activation, not CPU time. Never sum all unit durations into boot time.

The coordinated release now reconciles only the launch template's UserData from
the reviewed source, preserving its other live properties. Its completion gate
checks that source and both root entry-marker variables against the numeric pin.
This closes the earlier source/deployment gap that omitted the root shell marker.
