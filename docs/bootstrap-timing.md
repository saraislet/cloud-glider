# Bootstrap controller timing

The timing instrumentation is versioned in `bootstrap/handler.py` and embedded
in `cfn/bootstrap.yaml` by `scripts/render_bootstrap_template.py`. It preserves
the instrumentation already deployed in the sandbox and retains the existing
`BOOTSTRAP_SUBMITTED.root_submit_epoch_seconds` field used by trial collectors.

The controller emits JSON `BOOTSTRAP_TIMING` events for handler entry, stream
records, inventory/validation and lifecycle phases, SDK initialization, API calls
and seed submission. Events include UTC nanoseconds, monotonic phase durations,
Lambda invocation identity and available cycle/stack identity. API response
events include AWS request IDs and retry counts; they do not log response bodies
or exception messages. Errors record their exception class and preserve the
original exception. Logging failures do not change API results or lifecycle
outcomes.

SDK clients reuse their transports between warm invocations. Calls still perform
fresh reads; no AWS response or approved state is cached. Scheduler creation is
lazy. Invocation-local context resets in `finally`, including on failure, so warm
invocations do not inherit a prior request's timing context.

`first_invocation` identifies the first call in this Python process; it is not an
independent measurement of Lambda platform startup. `module_import_ns` measures
module import after the initial timestamp. Wall-clock timestamps and monotonic
durations serve different purposes: compare UTC with external events and use
monotonic durations for work within one invocation. Timing alone does not prove
successor readiness, ownership, cleanup or a performance improvement.

Run `python3 scripts/render_bootstrap_template.py --check` to detect stale inline
source. `tests/test_bootstrap_timing.py` checks transport reuse with fresh reads,
warm-invocation isolation, stream timestamps, API correlation, exception handling
and logging failure behavior. No propagation trial is required for these tests.
