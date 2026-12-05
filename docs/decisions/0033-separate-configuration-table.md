# 0033 — Separate configuration from lifecycle state

The foundation defines a retained, deletion-protected
`cloud-glider-{environment}-configuration` table with on-demand billing and
35-day point-in-time recovery. Each environment uses one shared configuration
table. Runs and releases write records to existing tables. Review storage
and backup costs before rollout.

| Record | Table | Contents |
| --- | --- | --- |
| `CONTROL/GLOBAL` | Existing `-state` | START, STOP and CLEANUP switches, operation status and result, command and cycle bookkeeping, `max_generation`, `max_live_generations`, and release readiness and ownership gates. |
| `CURRENT/GLOBAL`, `BOOTSTRAP/REQUEST`, `HOLD/ACTIVE`, locks | Existing `-state` | Current owner, effective lifecycle gates, cleanup state, emergency hold and concurrency fencing. |
| `CONFIG/GLOBAL` | New `-configuration` | Backend, binary fan-out, readiness and retry timing, account and environment constraints, table routing, image and artifact approvals, launch-template pins, and approval revision and digest. |
| `AUDIT#RELEASE/MANIFEST#<release-id>` | Existing `-audit` | One immutable manifest item per published release, alongside existing release audit records. |

The configuration table holds the currently approved pins. The audit table
holds release history. Release publication and lookup use the same manifest
key, with a conditional put on publication to preserve immutability.

`max_generation` and `max_live_generations` are next-run settings for inherited
cycles. START captures their values with the selected configuration and retains
the existing immutable cycle snapshot and digest. Cleanup and terminal detection
use the active cycle's pinned depth and resource identity even if the operator
changes the next-run settings. The Python and Go inherited daemons currently
compare `CONTROL.audit_table_name` against their launch configuration.
`CONFIG/GLOBAL` owns the setting and CONTROL carries a compatibility copy for
those baked runtimes. START rejects a mismatch. Cutover is restricted to
inherited EC2 cycles so legacy daemons can continue using the old schema.

## Cutover sequence

1. Inventory the deployed schema and release. Pass a complete unfiltered state
   table Scan JSON snapshot to
   `python3 scripts/inventory_configuration_split.py snapshot.json`. The output
   lists keys and attribute names only. Resolve unclassified fields with their
   writers. Confirm the deployed daemon build and account guardrails before
   preparing cutover.
2. Update bootstrap, initialization, release publication and verification,
   operational scripts and the deployed daemon readers. Give each principal
   access only to the configuration and audit keys it needs. Keep the bootstrap
   stream on the state table. For START, transactionally read CONTROL, CONFIG,
   CURRENT, HOLD and BOOTSTRAP and condition the acceptance write on the same
   inputs. Recheck live gates and the approved launch inputs at EC2 submission.
   A missing or mismatched configuration in the new schema must block START
   with operator-visible feedback. STOP and the cleanup of an existing run
   must remain possible using state and the pinned cycle data.
3. Cut over while propagation is disabled, cleanup is verified, and no hold,
   pending commands or provisioning locks exist. Pause configuration writers
   and the stream listener under the release gate. Conditionally copy each
   `RELEASE/<release-id>` manifest from state into the audit table under
   `AUDIT#RELEASE/MANIFEST#<release-id>`. Compare all non-key attributes before
   removing the old copies. In one transaction, create CONFIG and remove the
   migrated fields from CONTROL, checking the observed lifecycle state and
   source values. Preserve command sequences, limits, the approval fingerprint,
   and its relationship to BOOTSTRAP's revision. Have compatibility readers
   select the new schema explicitly and reject a missing CONFIG after cutover.
4. Exercise START, STOP and CLEANUP with fixtures and verify the deployed idle
   release with propagation disabled. Restore the stream listener and verify
   its filters and health. Record the pre-cutover items for rollback, which
   requires the same idle lifecycle checks and conditional restoration before
   restoring old readers.

Use `python3 scripts/migrate_configuration.py --profile PROFILE` to check idle
state and preview the AWS cutover. Before using `--apply`, deploy the table and
split-aware BootstrapRole, boundary and Lambda, grant the configuration access
rendered for operator identities, and pause the bootstrap mapping. Scope the
foundation stack role to the new table using the
[configuration table supplement](../../iam/foundation-configuration-table-supplement.json)
with the verified sandbox account ID. The migration
profile needs conditional read/write access to the named items and read access to
the sandbox instance inventory. The script copies and verifies audit manifests
before deleting their source items and verifies the complete configuration
after the conditional cutover. Re-enable the mapping and run the regular release
verification once the migration succeeds.
