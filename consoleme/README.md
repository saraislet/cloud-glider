# Personal ConsoleMe evidence archive

This directory is the canonical, reviewable source for Anna Sarai's existing
personal ConsoleMe diagnostics plugin. It installs into the local ConsoleMe
wrapper; it does not modify Netflix's upstream application, authentication
configuration, credentials, IAM, or propagation controls. The original local
plugin was imported at commit `2e5c87e`; `baseline.json` lets installation refuse
unreviewed local edits rather than overwrite them. Only diagnostics code and
its existing access plugin are distributed here, not the personal configuration.

## Collection and views

The web application's existing background worker collects independently of
Observer and any browser connection. SQLite WAL lives at
`/var/lib/consoleme-evidence/archive.sqlite3` in the `evidence-data` Docker volume.
Its raw payloads and current records are private server-side evidence; HTTP views
return selected, sanitized fields. The database file is created with mode 0600.

- `raw_events` retains original DynamoDB images, snapshots, fetched CloudWatch
  error-filter results, and imported Observer observations, deduplicated by source ID.
- `records` materializes the allowed CONTROL, BOOTSTRAP and CURRENT reads and
  generation stream images. Generation scans are restricted to PK, SK and
  request_id by the existing reader policy. Such projections never erase a full
  image. They are marked partial and cannot establish resource state or health.
- `checkpoints` commits stream progress atomically with archived records and
  indexes. Parent shards finish before child shards are applied. Expired stream
  checkpoints record a gap and resume retained data. Old images cannot overwrite
  a newer complete snapshot or stream image. A REMOVE is not termination proof.
- `facts` and `errors` index the run and error views. Redis mirrors the facts;
  Recent Errors reads SQLite, including while AWS is unavailable. Cleared state
  errors remain in history. Raw log messages and configuration never appear in
  the errors endpoint. Rejected preacceptance commands remain unassigned when no
  accepted run identity exists.
- CloudWatch polling uses fixed, persisted windows and pagination cursors.
  Empty pages with tokens continue. A page cursor advances only after evidence
  is committed. Subsequent windows overlap for late delivery; source IDs remove
  duplicates. Startup resumes its unfinished window and catches up missed time.
  Requests for previous hours also archive their fetched evidence. Retention or
  collection outages can still leave gaps, and the UI says so.

The worker runs every minute while idle and every five seconds during run
inspection. State reads and stream polls occur each pass; the projected generation
scan runs at startup and hourly. Logs use bounded batches so an old window can
finish across passes. Existing CloudTrail and CloudFormation evidence lookups
remain on demand; this archive's automatic error collection covers recorded
DynamoDB failures and bootstrap CloudWatch errors.

A cleanup receipt requires `cleanup_status=COMPLETE`, a valid
`cleanup_completed_at`, and a consistent successor. It belongs to
`cleanup_target_request_id`, not the next prepared request. Resource termination
requires the exact run/instance receipt, or an imported physical EC2 terminated
observation. Observer's all-observed-instances Complete label is not cleanup proof.
No accepted START boundary is invented. Archived failure observations do not
change the controller's phase or its stall baseline. Actual audit START records
continue to establish authoritative timing boundaries.

## Install and seed

Run repository tests first. The installer checks every target plugin file before
writing any and configures a named volume in the existing base Compose file, so
ordinary start/rebuild commands keep the archive. It leaves the current AWS and
sign-in configuration in place.

```sh
python consoleme/install.py --local-root /Users/saraislet/Documents/src/consoleme/local
cd /Users/saraislet/Documents/src/consoleme/local
docker-compose --context colima-consoleme -f compose.yaml -f compose.saml.yaml build web
docker-compose --context colima-consoleme -f compose.yaml -f compose.saml.yaml up -d web
```

Use SQLite's backup API to take a consistent standalone copy of Observer's
recording, then copy it into the web container and seed it:

```sh
docker --context colima-consoleme cp /private/tmp/observer-seed.sqlite3 consoleme-local-web-1:/tmp/observer-seed.sqlite3
docker --context colima-consoleme exec consoleme-local-web-1 python -m local_consoleme.evidence_archive \
  --seed-observer /tmp/observer-seed.sqlite3
```

The seed reads Observer in a read-only transaction, preserves source IDs, and
is safe to repeat. It does not import Observer's stream checkpoints or claim its
records are fresh. Imported materialized rows use `observer:` source names;
current AWS collection uses separate source names. Normalized Observer instance
observations are also archived with provenance. The background worker mirrors
newly indexed facts into Recent Runs on its next pass; a view request also
refreshes that mirror. No runtime connection to Observer is required.

The volume survives container replacement and ordinary Compose shutdown. Do not
remove it with `down -v` if its archive is needed. Inspect it using SQLite; do
not copy a live WAL database file by itself. Preserve a SQLite backup before a
manual rollback. Rolling back the plugin need not remove the archive volume.

## Validation

```sh
python -m unittest discover -s tests
node --test consoleme/test*.cjs
```

Tests cover evidence/sequence atomicity, restart and duplicate handling, source
scope, snapshots versus old streams, projected rows, parent shards, cleanup and
instance separation, Observer seeding, sanitized error output, page boundaries,
log collection failures, controller-phase isolation and install conflicts.
