# AGENTS.md

## Cloud Glider Agent Rules

### Design authority and first-pass scope

- Keep implementation consistent with the **Cloud Glider design doc - simplified first pass**.
- Optimize for a system that is understandable, bounded, observable, and easy to stop.
- Start in one AWS account and one Region, with a small EC2 instance type and a low `max_generation`.
- Defer multi-account support, automated IAM shutdown, advanced recovery automation, stronger lease coordination, and automated quarantine or cleanup until the basic propagation cycle works reliably.
- Do not add deferred complexity without an explicit design decision.

### Architecture and lifecycle invariants

- Operator-approved decision 0032 selects the native Go daemon for new inherited
  EC2 source releases. It preserves the existing schema-3 family protocol and
  rejects unsupported legacy configurations; existing Python AMIs retain legacy
  backend support. No live cycle changes runtime, image or backend.

- The operator-approved EC2 backend in `docs/decisions/0019-direct-ec2-propagation.md` supersedes the CloudFormation-only rules below for explicitly selected EC2 cycles. CloudFormation retains the control plane and persistent launch template; decision 0031 replaces the seed with direct EC2 bootstrap and cleanup for EC2 cycles; successor daemons use direct EC2 APIs with a pinned numeric launch-template version and digest, cycle-fenced DynamoDB state, and EC2 dry-run continuation. EC2 launch may overlap accepted predecessor retirement; ownership remains with the retiring predecessor’s successor until termination is confirmed. See decision 0020. Legacy CloudFormation cycles retain the rules below. Never switch a live cycle's backend.

- Manage generation creation and deletion through **CloudFormation**. Prefer declarative changes over direct AWS resource mutations.
- A generation template creates one EC2 generation. A small Python daemon on that generation coordinates propagation.
- Store propagation control and basic generation state in **DynamoDB**.
- Generation `N` may create `N+1` only from the approved, versioned generation template and only after confirming that propagation is enabled.
- Read DynamoDB again immediately before provisioning. If `propagation_enabled` is false or `emergency_hold` is true, do not create another generation.
- Disabling propagation must stop new generations without disrupting already-running instances.
- Wait for `N+1` to pass explicit health validation before considering retirement of `N`.
- Do not retire `N` until real `N+1` has passed approved identity/configuration and explicit health validation, fresh control checks, and conditional ownership transfer. No separate N+2 continuation change set is required. See `docs/decisions/0018-remove-continuation-preflight.md`.
- Prefer two or fewer live generations. CloudFormation deletion of `N` may overlap creation of `N+2` after handoff. Three may exist temporarily; four are never allowed. Count retiring generations until termination is confirmed and reconcile in-flight creation before admitting more work.
- Lifecycle operations must be idempotent, deterministic, and safe to retry after partial failure.

### Health and readiness

- For EC2 source releases implementing operator-approved decision 0021, successor-produced functional daemon readiness replaces the fixed two-heartbeat observation wait. Preserve exact identity, bounded freshness, successor-executed continuation, final controls and conditional handoff; the daemon remains the only workload. Legacy CloudFormation readiness is unchanged. See `docs/decisions/0021-successor-functional-readiness.md`.

- Never treat EC2 `running` state as proof that a generation is healthy.
- Authoritative readiness must verify the expected generation and approved template, current control state, and valid handoff ownership in addition to workload health.
- Treat EC2 Application Status Checks as corroborating telemetry and an alert signal, not as the authoritative readiness or retirement gate.
- Preserve the predecessor whenever health, identity, ownership, control state, or successor validation are missing or ambiguous.

### IAM and AWS safety

- For EC2 cycles, the daemon may launch only through the approved template and terminate only verified Glider generations; it may pass only its existing daemon role to EC2. Runtime IAM and template mutation remain prohibited. See decision 0019 for the explicitly approved change to the legacy rules below.

- `CloudGliderDaemonRole` may read and update only Cloud Glider DynamoDB records and operate only approved CloudFormation generation stacks.
- The daemon may pass only the designated CloudFormation service role. Restrict `iam:PassRole` to that role and the CloudFormation service.
- The CloudFormation service role may create and delete only resources required by the approved generation template.
- Generation instances must never create or modify IAM roles, policies, permissions, or trust relationships.
- Apply least privilege to every role and policy. Do not broaden permissions merely to make a deployment pass.
- Require IMDSv2 and use an approved, versioned generation template.
- Do not use or create long-lived AWS access keys. Prefer GitHub Actions OIDC and narrowly scoped deployment roles for repository-driven AWS changes.
- Never modify unrelated AWS resources.

### DynamoDB state

- Keep the first schema small:
  - `CONTROL`: `propagation_enabled`, `emergency_hold`, `max_generation`, and `max_live_generations` (absolute maximum `3`).
  - `CURRENT`: current generation number, current stack and instance identifiers, and status.
- Use conditional writes when changing `CURRENT`; an unexpected generation must not silently take ownership.
- Treat unauthorized or conflicting control-state changes as a safety incident. Stop new propagation and preserve live generations for inspection.

### Operations and cost

- Before the first propagation test, set a small `max_generation` and keep propagation disabled until ready to observe the complete handoff. Billing alerts and notification-delivery verification are deferred to V2 by operator decision.
- Bootstrap the first generation only through the approved operator path. Enable propagation only when ready to observe the complete handoff.
- To stop normally, set `propagation_enabled = false`. For an incident, also set `emergency_hold = true`.
- Before cleanup, verify that no new generation is being provisioned.
- Use a small sandbox instance type and avoid unnecessary quota increases.
- AWS Budgets thresholds, a forecast alert, a CloudWatch `EstimatedCharges` alarm, and Cost Anomaly Detection notifications are not first-pass prerequisites.
- Tag Cloud Glider resources consistently for cost attribution.
- Billing alerts are warnings, not the circuit breaker. When an alert fires, disable propagation first, then inspect live stacks, instances, and current spend.
- Changes capable of increasing recurring cost require explicit review.

### Git, review, and documentation

- Work only within the `cloud-glider` repository and use a dedicated branch or worktree for each independent task.
- Do not push directly to protected branches. Keep changes narrowly scoped and reviewable.
- Include ignored local operational folders such as `.artifacts/` when searching for affected writers, readers, and generated inputs. Preserve historical receipts and snapshots.
- Do not modify `.github/workflows/`, deployment permissions, secrets, or repository security settings unless explicitly assigned.
- Never commit credentials, tokens, private keys, or other secrets.
- Record significant architectural decisions under `docs/decisions/` and update runbooks when behavior or recovery procedures change.
- Do not silently change an invariant. Surface the conflict and propose the design change explicitly.

### Completion checks

Every AMI build is a sandbox release task. Packer success or an available image is
an intermediate candidate, never completion. After metadata and isolated guest
smoke validation and verified smoke cleanup, deploy the coordinated image
allow-lists, bootstrap code/configuration and pinned numeric launch-template
version, update CONTROL and BOOTSTRAP fingerprints conditionally while idle,
and restore the normal bootstrap stream listener. Run
`scripts/verify_sandbox_release.py` and retain its passing private receipt before
calling the build complete. Keep propagation disabled; the completed release must
be operable immediately through the supported START/DynamoDB operator switch.
Never enable a bare legacy lifecycle boolean for inherited families. Do not
replace a live cycle's release: stop and clean it first. A denied permission,
failed smoke, incomplete cleanup or mismatched pin is an incomplete release to
fix or report, not permission to skip deployment. See `docs/ami-build.md`.

Before completing a change:

1. Validate it against these invariants and the simplified design document.
2. Run applicable tests, linting, and CloudFormation validation.
3. Review the diff for unintended infrastructure, IAM, lifecycle, state, security, or cost changes.
4. Exercise relevant failure paths, including disabled propagation, emergency hold, duplicate execution, ambiguous health, and failed handoff.
5. Document important operational or architectural changes and identify anything that could not be tested.

Never bypass a safety check merely to make a test or deployment succeed.
