# ConsoleMe local evidence archive

ConsoleMe owns an independent SQLite WAL archive for its personal Recent Runs
and Recent Errors views. It reads AWS through the existing diagnostics identity;
it does not consume Observer's SSE connection or require Observer to stay online.
An explicit read-only import seeds surviving Observer records with original
source identifiers. Imported records are historical, not fresh inventory, and
Observer's checkpoints do not become ConsoleMe's collection checkpoints.

Retain raw source evidence separately from current records and derived indexes.
Commit stream checkpoints with evidence and indexes before advancing the Redis
mirror. Drain parent shards before children. Keep scoped scan projections explicit;
never replace a full image with a partial projection or apply pre-snapshot records
over newer state. No read grants are expanded for this implementation. State
collection is restricted to the existing three permitted keys, generation
snapshots to PK/SK/request_id, generation streams to their existing grant, and
automatic error log collection to the bootstrap function. Other diagnostic
lookups remain on demand.

Recent Runs combines the existing authoritative audit boundary records with
archived observations. Only an exact cleanup receipt proves cleanup complete;
instance termination and deleted state are different facts. A prepared next
request is not an observed run. Supplemental failure observations do not set the
controller phase or establish stall-baseline timings. Unknown run attribution
and collection gaps stay explicit.

Recent Errors indexes recorded DynamoDB failures and classified CloudWatch
errors, preserves cleared errors, and remains readable when AWS is unavailable.
HTTP responses contain sanitized summaries, not archived raw payloads. Persistent
storage uses the named `evidence-data` volume, independently of container rebuilds.
The archive is local to the Colima VM; it is not an AWS backup. Removing that
volume or VM removes its local evidence. SQLite backups, not lone live database
file copies, are the supported way to export the recording.

The personal plugin is versioned under `consoleme/` in Cloud Glider because the
local installation has no publishing remote. Its installer checks the imported
baseline and refuses unreviewed local changes. It changes neither Netflix's
upstream application nor personal authentication and credential configuration.
