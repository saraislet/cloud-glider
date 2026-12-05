# 0032 — Native Go daemon for inherited EC2 families

Accepted by the operator's request to rebuild the daemon with the modular Go SDK,
release a new AMI on the bootstrap-startup fixes, and compare it live with the last
Python timing run. This decision authorizes a language/runtime change; it does
not change lifecycle, ownership, health, IAM, concurrency or emergency-stop rules.

The new systemd entrypoint is a static Linux ARM64 Go executable. It implements
the deployed schema-3 inherited EC2 protocol for single successors and binary
families. Unsupported legacy CloudFormation and non-inherited configurations
fail closed before lifecycle writes; their existing pinned Python AMIs remain
the supported runtime. A live cycle is never switched to the new image/runtime.
Future legacy migration requires its own parity evidence and release.

The Go port retains deterministic child tokens, cycle and configuration fencing,
durable submission reconciliation after ambiguous EC2 responses, explicit
successor readiness, independent live-continuation evidence, conditional owner
transfer, fresh final HOLD/STOP checks, accepted retirement receipts, and verified
ancestor termination before extending a single-successor chain beyond three
live generations. Throttle retries require a durable definitive-rejection receipt.
The control monitor remains asynchronous, monotonic-stop and stale-read closed.
An accepted launch or retirement is never inferred from a transport exception.

Runtime clients are modular AWS SDK for Go v2 packages for EC2, DynamoDB, Lambda,
CloudWatch and CloudWatch Logs. Credentials come from the refreshable EC2 role
provider using IMDSv2 with fallback disabled. No runtime IAM or launch-template
mutation is added. Tests inject fake credentials and HTTP/operation transports.
Internal typed protocol errors unwind to a documented cycle boundary; programming
panics are not swallowed. Concurrent launch workers join before later handoff work.

The Python image verifier and boot diagnostics remain installed and unchanged in
purpose. Python/boto3 are retained for diagnostics and the legacy source contract;
the production service has no Python lifecycle fallback. This release makes no
Python-removal or whole-image footprint-reduction claim. Artifact identity covers
the native executable as well as retained files, and guest smoke executes the
native contract checks and validates its target/source metadata.

Timing retains the bounded best-effort producer/receipt protocol and Python-compatible
canonical JSON. Go records identify `runtime_language=go`; configuration loading
and SDK construction are measured directly. Static linking has no Python-style
runtime imports, so the validator requires actual Go phases rather than fabricated
zero-duration import records. Diagnostic collection never gates lifecycle work.

Every image must complete metadata validation, isolated native guest smoke,
verified cleanup, coordinated four-stack/pin/artifact promotion and the sandbox
release gate. Leave propagation disabled between release and the separately
authorized bounded live test, then stop/clean and reverify release readiness.
Use complete cycle-34 Python receipts as the historical comparison baseline.
Separate measured behavior from projections; a single trial per runtime cannot
attribute all differences to language because image build/kernel/cache and
external EC2/network scheduling may also differ.
