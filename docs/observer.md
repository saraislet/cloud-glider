# Local Cloud Glider Observer

The observer preserves the interface and simulation from Sites project
`appgprj_6abefa3d28a08191aa30dfb37bcc2ea4`, version 1, source commit
`f8527659f5282f0dd5e9bbaf227fb994121f0b75`. HTML, CSS, and the final JavaScript
were recovered from the original Codex workstream's build commands. The local
adaptation is under `observer/static`; no hosted deployment was changed.
The original CSS typo corrected before hosting is also corrected locally.

## Start the observer

Run these commands from the root of your main `cloud-glider` checkout. Adjust
the path if you cloned the repository elsewhere. The server loads the UI files
from the checkout where you run the `observer.server` module.

Create the Python environment once for this checkout if `.venv/bin/python`
is missing. The `.venv` path is relative to the checkout.

```sh
cd "$HOME/Documents/src/cloud-glider"
python3 -m venv .venv
.venv/bin/pip install -r observer/requirements.txt
```

Use the existing read-only `glider-observe` role profile described in
[operator-identities.md](operator-identities.md). Refresh its source SSO session
when needed and verify the caller. To start with an existing recording from
another checkout, use the launch command in the next section.

```sh
aws sso login --profile glider-access
aws sts get-caller-identity --profile glider-observe
.venv/bin/python -m observer.server --profile glider-observe --region us-west-2
```

### Reuse an existing SQLite recording

By default, Observer uses `.observer/events.sqlite3` relative to the directory
where you start it. To keep your run history when moving from another checkout,
pass the absolute path to that checkout's recording with `--database`. Stop
the previous Observer before starting this one so that only one server uses the
recording. Replace the example path with the actual path to your recording.

```sh
cd "$HOME/Documents/src/cloud-glider"
recording="$HOME/path/to/previous/cloud-glider/.observer/events.sqlite3"
if [ -f "$recording" ]; then
  .venv/bin/python -m observer.server --profile glider-observe \
    --region us-west-2 --database "$recording"
else
  printf 'Observer recording not found: %s\n' "$recording" >&2
fi
```

### Open the UI and start collection

Leave that terminal running. Open <http://127.0.0.1:8000> and click **Start
observer** to enable AWS reads. Starting the server alone leaves collection
stopped. Starting collection does not enable propagation or launch generations.

In another terminal, check collection status:

```sh
curl --fail --silent --show-error http://127.0.0.1:8000/api/status
```

After the first successful read pass, expect `collection_active: true`,
`state: "connected"`, and no error. Check each table's collection mode and any
warnings; a connected server may still be using snapshot fallback.
If AWS reports an expired SSO session, refresh `glider-access` and retry
collection. An access-denied error requires reviewing the selected role's
permissions; signing in again does not grant missing permissions.

For terminal-only use, start or pause collection on an already-running server:

```sh
curl --fail --silent --show-error -X POST \
  -H 'Origin: http://127.0.0.1:8000' -H 'Content-Length: 0' \
  http://127.0.0.1:8000/api/observer/start
curl --fail --silent --show-error -X POST \
  -H 'Origin: http://127.0.0.1:8000' -H 'Content-Length: 0' \
  http://127.0.0.1:8000/api/observer/stop
```

Click **Stop observer** to pause reads while keeping the UI available. Press
**Ctrl-C** in the server terminal to stop both serving and collection. Before
starting another server, check the status URL. If it responds, an Observer is
already using port 8000. Stop that process before restarting.

No agent, bootstrap, lifecycle, EC2, IAM, or CloudFormation mutation API is used. Credentials
stay in Boto3's existing profile provider chain. No credentials are stored in
SQLite or supplied to the browser. Only loopback is bound; Host and Origin are
checked. Use the standard port 8000. This is a local tool for a trusted computer,
not a multiuser service.

The interface opens in Live mode, but AWS collection starts stopped. Use Start
observer to explicitly enable reads and Stop observer to pause them. Stop waits
for the current read pass to finish before confirming; all browser tabs share
this backend setting. Disconnect only disconnects the browser feed. Simulation retains the original synthetic binary
fan-out; the actual Glider system is a bounded chain. Replay → Load SQLite
recording loads collected instance observations; JSON/JSONL import/export and
seek, speed, hover, focus, and pinned ancestry remain available. Once started, collection continues while the browser is in simulation or replay
until Stop observer is clicked. Close the Python process
to stop AWS reads. Scans incur existing DynamoDB read charges; no infrastructure
or recurring cloud resources are created.

## Run timing

**Selected run launch span** measures from the earliest observed launch to the
latest observed launch in the highest generation. It updates as launches are
observed and stays fixed through readiness, draining, and termination.
Historical recordings may use approximate launch timestamps. The run picker
shows **Complete** once all observed instances are marked terminated.

Select a propagation run to see median, P5, P95, and sample counts above the
generation map. **Creation → ready** uses each instance's observed creation
and first readiness timestamps. Creation may be approximate when the source
only retains an early observation. **Generation → generation** uses readiness
timestamps for each observed parent-child pair within the run. In a fan-out
run, each child with a recorded ready parent contributes one interval.

The table omits intervals with missing or reversed timestamps. Percentiles
interpolate between sorted samples. A single sample supplies all three values
and an empty row shows dashes. In Replay and Simulation, the table reflects
observations up to the current playback position.

## Data and fidelity

Both tables are paginated and consistently scanned initially. Existing Streams
are consumed through DescribeStream, GetShardIterator, and GetRecords, with
parent-before-child discovery, iterator renewal, per-stream/per-shard sequence
checkpoints, and event-ID deduplication. SQLite archives full scan snapshots, and commits raw stream records and checkpoints
in one transaction. Pre-snapshot stream events are archived without regressing
the initial view. SSE sends a current atomic snapshot/cursor on connection and
reconnection, then observations and keepalives. Reconnection replaces browser
state. A restart reuses local records and checkpoints and reconciles AWS state.

Read access needed: DynamoDB DescribeTable and Scan on the two selected tables;
DescribeStream, GetShardIterator and GetRecords on their enabled streams.
Stream API IAM actions use the `dynamodb:` prefix. The observer never grants these.

Both sandbox tables now have NEW_AND_OLD_IMAGES streams, enabled through the
owning foundation stack. The default profile has narrowly scoped stream read
access. The UI reports each table's actual collection mode. Tables with usable
streams reconcile every 30 seconds; denied or disabled streams fall back to
5-second snapshots. Stream discovery retries every 30 seconds.

Snapshot polling can miss intermediate updates or entire short-lived records.
Streams have finite retention; trimmed checkpoints produce a visible gap warning
and restart from retained records. SQLite cannot recover events never collected.
Start observer automatically recovers missing run summaries from the local
raw_events archive. As retained pre-snapshot stream records arrive, Observer
also recovers their summaries without applying old writes over current records
or replacing normal live observations. Repeated starts do not duplicate events.
These summaries appear in Live and Replay; the inspector labels their source
and approximate creation time. They contain retained readiness and explicit
termination evidence, but do not invent intermediate transitions. Deleted
records alone do not prove termination.

[DynamoDB Streams retains records for up to 24 hours](https://docs.aws.amazon.com/amazondynamodb/latest/developerguide/Streams.html).
The local archive can preserve records longer while its SQLite database is kept.
Runs absent from both sources cannot be recovered by starting Observer.

CloudFormation completion, EC2 running, and workload heartbeats do not establish
readiness. CURRENT ownership is displayed as accepted readiness; candidate
functional-readiness proof is reported telemetry, not a replacement for agent
validation. Missing candidate proof displays Booting. Retirement-completed
CURRENT evidence establishes predecessor termination. A deleted record alone
shows Waiting, physical state unknown. HOLD/ACTIVE takes precedence. Controls
come from CONTROL/GLOBAL, BOOTSTRAP/REQUEST, and HOLD/ACTIVE. Request ID plus
instance ID fence lineage across cycles; generation alone is never an identity.

The browser's lifecycle/readiness intervals and lifetime use observation times
unless timestamps were present in an imported log. An initial snapshot cannot
establish original launch time. Ownership and source update timestamps are
preserved separately; heartbeat age uses the recorded heartbeat clock. These
metrics are not the isolated API phase durations discussed in
[performance-log.md](performance-log.md). Stale heartbeats retain their dashed
outline. The interface makes no lifecycle decisions.

Local `.observer/events.sqlite3` (WAL) is ignored by Git and contains private AWS
state. Protect it like an operational log. History grows with collection; stop
collection and archive the database when no longer needed. Only one collector
should use a database at a time. No system startup service is installed.

Validation (the HTTP/SSE tests bind temporary loopback ports):

```sh
.venv/bin/python -m unittest discover -s tests -p 'test_observer*.py' -v
node tests/test_observer_ui.cjs
.venv/bin/python scripts/validate_repository.py
```

GenerationTable StreamSpecification is the only foundation-template change.
Live handoffs, shard rollover, and collection during a real propagation run
remain untested; the operator has deferred propagation until later.

## Local test results — October 3, 2026

The test pass exercised paginated scans, SQLite integrity/persistence, delayed
duplicate protection, transaction rollback, cycle fencing, stop/hold/ambiguous
health, ERROR precedence, parent/child shard order, trimmed checkpoints, expired
iterators, denied stream access, and preservation of lifetime/history across SSE
reconnection. Temporary HTTP fixtures tested incremental SSE delivery, reconnect
snapshots, 1,005-event replay pagination, invalid cursors, Host/Origin rejection,
and missing routes. These fixture tests perform no AWS writes or propagation.

The real browser imported a 12-event JSONL fixture, sought forward and backward,
and verified pinned ancestors, 13-second creation-to-readiness, a 20-second stale
heartbeat, two 22-second ancestor intervals and 44-second lineage elapsed time.
The browser disconnect badge now remains disconnected while collection continues.
The deterministic UI check covers simulation's 255 nodes/128 active frontier,
JSONL import, duplicate events, ancestry, and feed state/snapshot replacement.
Live stream discovery/read access is separately verified below. Mock stream
tests do not establish live propagation correctness.

## Observer stream permission supplement

[iam/observer-stream-read.json](../iam/observer-stream-read.json) contains a
narrow operator permission supplement for the observer's existing IAM identity.
Replace placeholder account `123456789012` with the selected sandbox account.
It allows only DescribeStream, GetShardIterator, and GetRecords on the two
sandbox table streams in us-west-2; it does not enable Streams, grant table
writes, create access keys, or change any agent role. An IAM administrator must
apply the supplement to the existing observer identity.

The operator explicitly approved the recipient/action/resource scope on October 3.
The approved application then failed with AWS AccessDenied: the default
GliderManager identity lacks iam:PutUserPolicy on itself. No live IAM changes
were made. An existing IAM administrator identity is required to apply the policy,
after which actual stream reads must be verified. The generation table still requires a separate operator decision to
enable Streams; this IAM supplement alone does not change its configuration.

## Permission fix verified — October 3, 2026

Using the operator's Chrome IAM session, created customer-managed policy
`CloudGliderObserverStreamRead` and attached it only to `GliderManager`, after
explicit browser confirmation. The inline approach was rejected by the user's
aggregate inline-policy size limit, so existing policies were preserved.
The policy matches `iam/observer-stream-read.json` with the sandbox account
substituted. Actual DescribeStream, GetShardIterator, and GetRecords calls using
the existing default profile succeeded. The earlier access-denied account above
is historical; state-table stream reads are now authorized. Generation-table
Streams remain disabled and that table continues snapshot polling. No table
configuration, runtime role, or propagation controls were changed.

## Generation stream deployment — October 3, 2026

Decision 0022 enables generation-table Streams through CloudFormation. The first
update rolled back because the foundation service role lacked UpdateTable.
After explicit operator approval, inline policy
`cloud-glider-foundation-observer-stream` grants only `dynamodb:UpdateTable` on
the sandbox generation table. Its existing boundary is unchanged. The source
supplement is `iam/foundation-observer-stream-supplement.json`; substitute the
sandbox account before applying. UpdateTable also permits other table settings;
this is a deployment-role capability, never an observer/runtime-agent capability.

The retry change set contains only GenerationTable StreamSpecification, with no
replacement. Both streams retain NEW_AND_OLD_IMAGES. Snapshots remain the
bootstrap/reconciliation and retention-gap recovery path; DynamoDB stream history
expires after 24 hours. Cost savings have not been measured. The generation table
is empty: real generation events cannot be validated without an independently
authorized propagation run. Fixture tests cover INSERT/MODIFY/REMOVE ingestion,
deduplication, checkpoint restart, SSE and SQLite replay without AWS data writes.

Deployment validation: foundation stack UPDATE_COMPLETE; both tables report
StreamEnabled true and NEW_AND_OLD_IMAGES. Actual DescribeStream,
GetShardIterator and GetRecords succeed with the default profile. Local status
and browser show both tables as stream + reconciliation without warnings.
SQLite persists four empty generation shard checkpoints (NULL sequence, open);
there are no generation records or normalized replay events yet. Empty-checkpoint
restart, INSERT/MODIFY/REMOVE history and replay are covered by fixture tests.
All 309 Python tests, deterministic UI checks, cfn-lint and repository safety
validation pass. Propagation remains disabled, CURRENT UNINITIALIZED.

## Live retirement projection correction

Run 9 exposed retained CANDIDATE/readiness records being displayed as active after
CURRENT advanced. Confirmed termination now remains terminal for the exact
cycle/instance identity. Read-only EC2 DescribeInstances reconciles known instance
IDs every five seconds, in batches of 100, and records physical state in SQLite.
Running is telemetry only and never establishes readiness. Terminated overrides
retained readiness; shutting-down displays Draining. The existing profile must
allow ec2:DescribeInstances. This adds API reads, no lifecycle mutations.
Correction observation times cannot reconstruct missed historical termination
times; lifetime remains an observation metric. Regression tests cover retained
readiness after termination and CURRENT advancing to another predecessor.

A compact run selector lists history newest first. In Live mode, the first
snapshot selects the newest propagation run, and an observation from a newer
run automatically switches the selection and clears the previous instance
inspector. A reconnect snapshot also selects a newer run missed while disconnected.
You can select an older run to inspect it; ordinary updates and reconnects with
the same known runs preserve that selection until another newer run arrives.
Late observations from older runs do not switch it. Replay keeps manual run
selection. Only the selected run is displayed, with explicit generation labels and state text; rows wrap within the
panel instead of adding horizontal width. Summary counts refer to that run. Each completed run freezes its observation duration at its last confirmed
termination; prior run history remains available. The lifecycle controller, not
the read-only Observer, performs automatic terminal cleanup (decision 0023).

## Inherited family support

For schema-3 binary runs, Observer joins NODE, STATE, RESOURCE and STOP by exact
cycle and lineage. It verifies proof identity/configuration before displaying
reported functional readiness; accepted NODE ownership is distinguished from
candidate proof. RETIRING displays Draining, a durable STOP displays Waiting,
and confirmed EC2 termination remains terminal. CURRENT stays UNINITIALIZED in
family mode and does not indicate a failed run.

EC2 LaunchTime supplies creation time. New family releases retain first_ready_at
while ready_at refreshes live proof every five seconds; Observer uses the former
for readiness intervals and the latter for proof/heartbeat age. History records
observed state transitions and survives SSE reconnection and SQLite restart.
Existing recordings cannot establish first readiness if it was never captured.

## Backfill ConsoleMe's durable history

Observer's SQLite file is a recording, not the controller's durable run ledger.
The collector starts paused. **Start observer** enables AWS reads. Each consistent
DynamoDB scan records its full decoded snapshot in `raw_events` and replaces that
table's materialized `records`. Stream reads resume from per-shard `checkpoints`,
or the oldest retained record for a new shard. Original stream records, current
record changes, normalized `events`, instance `nodes`, and the checkpoint commit
atomically. A repeated stream event ID is ignored. Records older than a scan's
watermark are archived without overwriting newer materialized state. Physical
EC2 reconciliation adds actual instance-state observations. Historical recovery
projects archived images separately into labeled summaries. SQLite uses WAL;
keep the database and WAL together, or use SQLite's backup API for a standalone
copy. The `/events` SSE connection sends a current node snapshot and then new
normalized events; it does not collect AWS records itself. Replay reads `events`.

To preserve surviving facts for ConsoleMe independently of this local recording:

```sh
python -m observer.audit_backfill \
  --database /absolute/path/to/.observer/events.sqlite3 \
  --plan /private/tmp/observer-audit-plan.json
# Review the manifest, then append with an expiring GliderManager profile:
python -m observer.audit_backfill \
  --database /absolute/path/to/.observer/events.sqlite3 \
  --plan /private/tmp/observer-audit-applied.json \
  --profile YOUR_GLIDER_MANAGER_PROFILE --apply
```

Preview is offline and reads SQLite in a consistent read-only transaction.
Apply is pinned to sandbox account `482268323955`, `us-west-2`, and
`cloud-glider-sandbox-audit`. It assumes the existing
`cloud-glider-sandbox-consoleme-history-writer` and diagnostics reader roles;
it changes no permissions, lifecycle state, or resources. The writer must already
allow conditional PutItem for the seven history attributes. Each append is
conditional and verified through a strongly consistent reader query. A retry
keeps existing evidence; conflicting content fails verification. A failure can
leave a verified partial import; rerun safely to finish it. Keep the local
manifest with the original archive as provenance. No raw archive payloads or
credentials are committed.

Only `RUN_HISTORY` is written. An archived `BOOTSTRAP/REQUEST` image with
`cleanup_status=COMPLETE`, a valid source `cleanup_completed_at`, and a matching
successor proves a cleanup receipt. Attribute it to `cleanup_target_request_id`,
not the prepared next `request_id`. A `RESOURCE#<instance>` termination receipt
must match the run and exact instance. Normalized physical EC2 `terminated`
observations are also preserved as `TERMINATED`, never `COMPLETE`. A deleted row,
logical terminal state, or Observer's all-observed-instances **Complete** label
cannot prove completed cleanup. `SUBMITTED` uses the archived observation clock;
it does not assert an accepted START timestamp. Unsupported observations are
reported as runs without exportable evidence rather than assigned a false phase.

The deterministic history keys deduplicate facts, with source `observer_archive`.
The `stream` attribute contains JSON archive locator and exact fact identity,
not a CloudWatch stream name. ConsoleMe's audit reader accepts the existing
`SUBMITTED`, `TERMINATED`, and `COMPLETE` phases and can rebuild its Redis mirror
from this partition. No `RUN_STARTS` item is manufactured: only the controller's
accepted START transaction may establish an authoritative run boundary. Older
runs may have unknown start times and incomplete timelines. Do not use these
partial histories as complete cleanup-duration or stall-baseline measurements.
