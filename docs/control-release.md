# Release the sandbox from CONTROL

`config/sandbox-release.yaml` contains account, Region, AWS profile names, stacks,
table keys and artifact/evidence locations. It contains no AMI, artifact version,
numeric launch pin or fingerprint. It deliberately supports the existing sandbox
only and cannot redirect deployment to arbitrary accounts or stacks.

Install the operator dependencies once, using Python 3.10 or newer:

```sh
python3 -m venv .venv
.venv/bin/pip install -r scripts/requirements-release.txt
```

The wrapper finds `.venv/bin/python` automatically. `GLIDER_RELEASE_PYTHON` can
select another installed interpreter. Then apply a release with:

```sh
./scripts/release_sandbox.sh
```

Add `--plan` to validate the live idle state, image, deleted guest smoke and
versioned artifacts and write a plan without AWS writes. The script never
requests START or enables propagation.

## Authoritative record

After the [configuration cutover](decisions/0033-separate-configuration-table.md),
`cloud-glider-sandbox-configuration`, `PK=CONFIG`, `SK=GLOBAL` owns these
fields. Before cutover they are read from `CONTROL/GLOBAL` in the state table.

- `approved_image_id`: approved AMI for all four stacks.
- Existing `daemon_artifact_*`, `template_s3_*`, `template_sha256`,
  `template_build_id`, `desired_bootstrap_version`, and `desired_template_version`.
- Existing `launch_template_id`, numeric string `launch_template_version`, and
  `launch_template_sha256`.
- `smoke_stack_id`: exact deleted smoke stack ARN, retaining explicit guest PASS
  for this AMI and archive digest.
- `release_revision`: coordinator-assigned revision identifying the approval.
- `control_sha256`: artifact approval fingerprint covering only `approved_image_id`
  and the daemon artifact bucket, key, S3 version ID and SHA-256 digest. Run settings,
  template pins, release metadata and operational fields are excluded.

CONTROL owns `release_status` (`UPDATING` or `READY`) and `release_token`, which
fences the release owner. Published release manifests are stored in the existing
audit table at `AUDIT#RELEASE/MANIFEST#<release-id>`.

BOOTSTRAP owns lifecycle state and `control_revision`, a reference to
CONTROL's `release_revision`. It no longer owns a separate `control_sha256` for
migrated releases. Existing immutable cycle snapshots and their integrity hashes
remain evidence; they are not another editable release source.

CloudFormation and EC2 retain deployed copies. The coordinator also derives
`ApprovedGenerationTemplateUrl` from CONTROL's exact seed-template bucket, key
and version and supplies it to the foundation and boundary stacks for retained
legacy compatibility. Direct EC2 bootstrap uses `AllowedLaunchTemplateId` from
CONTROL instead of that URL; decision 0031 removes its CloudFormation runtime
dependencies. The release gate verifies these deployed approvals; an AMI-only
update cannot qualify changed artifact inputs. The coordinator generates their
inputs from one CONTROL snapshot, checks the results and writes CloudFormation's
resulting numeric version back to CONTROL. A DynamoDB edit alone does not update
the stacks.

## Initial migration

Existing records and deployed controllers remain supported until migration.
The first apply needs the exact deleted smoke stack ARN for the current image:

```sh
./scripts/release_sandbox.sh --plan --adopt-current DELETED_SMOKE_STACK_ARN
./scripts/release_sandbox.sh --adopt-current DELETED_SMOKE_STACK_ARN
```

Adoption proves all four stacks agree on the current AMI and that CONTROL's
numeric version, userdata and digest match. It verifies the AMI source tag,
metadata, archive bytes, seed-template bytes and retained smoke signal. It pauses
the old listener and installs the compatible controller before atomically
introducing the new CONTROL fields. The listener UUID is preserved. No AMI
rebuild, instance replacement or trial is needed.

The bootstrap update uses the live template, replacing the function's inline
source with checked-out `bootstrap/handler.py` and reconciling the reviewed runtime
policy, launch-template parameter and environment. The boundary update replaces
only BootstrapBoundary's policy document. Unrelated live resources, policy extras
and parameters are preserved. Only the
expected image policies, bootstrap function/listener and existing launch template
may be modified. Resource additions, deletions and replacements are rejected.
Existing Release and SecurityAdmin grants remain separate and unchanged. The
bootstrap runtime receives scoped EC2 root launch, tagging and daemon PassRole
permissions while its CloudFormation grants are removed. The completion gate also
checks deployed bootstrap source, runtime policy, environment and boundary, plus
all five listener filters required for START and cleanup delivery.

## Subsequent promotion

After building and smoke-testing a candidate and publishing its versioned
artifacts, stage its approved image, artifact tuple, source commit and smoke ARN
on CONTROL through the existing conditional operator path while idle. Preserve
the current numeric launch pin until CloudFormation returns the new version.
Changing the approved AMI or daemon artifact identity invalidates the stored
fingerprint and blocks START until the release command verifies and finalizes the
artifacts. Changing `binary_fanout_enabled`, `max_generation` or timing settings
does not require artifact reapproval. These settings remain validated and are
pinned in the next cycle snapshot; edits do not change an active inherited run.
Template and deployment pins retain their separate consistency checks. Do not
manually recompute the fingerprint or mark a release READY.

The command checks idle CURRENT, cleaned BOOTSTRAP, no HOLD, no pending command,
and empty generation records and instance inventory. A conditional transaction
claims CONTROL as UPDATING, comparing snapshots and guarding absent fields.
It pauses the listener, updates the four stacks, verifies every pin and userdata
field, then atomically writes the numeric launch pin, fingerprint and BOOTSTRAP
revision. It restores the listener and runs the full release gate while START
is still blocked. Only a successful gate permits the conditional transition to
READY. Generation bounds and propagation switches are preserved.

Receipts, original stack parameters, original state, change sets and failures
are owner-only files in `.artifacts/sandbox-release/<attempt>/`.
`propagation-ready.json` is written only after verification and promotion.
Recheck an already promoted release with:

```sh
.venv/bin/python scripts/verify_sandbox_release.py \
  --profile glider-observe --from-control \
  --receipt .artifacts/release-recheck.json
```

## Interrupted or failed release

A failure after ownership is claimed leaves UPDATING and blocks START, even if
some stacks completed or the listener was restored. A normal rerun refuses to
take ownership. Inspect the private evidence, stack states and active AWS
operations. Wait for stacks to settle and stop the previous release process
before using its recorded token:

```sh
./scripts/release_sandbox.sh --resume PREVIOUS_RELEASE_TOKEN
```

Resume conditionally replaces the token, revalidates evidence, and reconciles
all stacks to CONTROL. Matching stacks are no-ops. A rollback is an inspected
promotion of prior verified pins from retained evidence; never copy an old
numeric version over CloudFormation's actual returned version. The tool does
not automatically roll back partially updated stacks or recover active incidents.

The existing sandbox was adopted on 2026-11-30 with a passing private receipt in
`.artifacts/sandbox-release/20261130T211827Z-6c181b64/propagation-ready.json`.
Propagation remained disabled; no trial was started. Other deployments still
require their own passing receipt. Tests cover legacy compatibility, stale
approvals, concurrent requests, partial stack failure, final gate failure, retry
and numeric version reconciliation.

## Migrate to artifact-only approval

Decision [0032](decisions/0032-artifact-only-approval.md) narrows the fingerprint;
it does not change the full cycle configuration digest. Existing full-CONTROL
fingerprints are not accepted as artifact approval by the new controller.
Finish and clean the active cycle first. From a checkout containing this change,
run `./scripts/release_sandbox.sh --plan`, inspect the plan, then apply
`./scripts/release_sandbox.sh`. The existing coordinator pauses the listener,
installs the matching bootstrap implementation and writes the new fingerprint
and revision through its conditional release flow before restoring READY.
Retain the passing `propagation-ready.json` receipt. No new AMI or daemon build
is required when the existing artifacts and smoke evidence still verify.
Until that promotion completes, deployed controllers retain their old behavior.
