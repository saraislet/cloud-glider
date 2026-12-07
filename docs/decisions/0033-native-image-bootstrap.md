# 0033 — Native image bootstrap and verification

**Status:** Accepted by operator direction for the pure Go benchmark. A coordinated
idle release and successful native smoke are required before use.

The inherited EC2 image replaces cloud-init, netplan and Python with systemd-networkd,
systemd-resolved and a native Go bootstrap. The bootstrap consumes an explicitly
versioned JSON user-data envelope through IMDSv2, writes the configuration, verifies
the image and only then starts the daemon. Unknown formats and failed verification
fail closed. The service independently verifies the image again before execution.
Both verification contexts retain their timing records and image identity checks.
The numeric launch-template version and cycle configuration digest remain separate
identity fences; the format version is not an authentication mechanism.

The target image removes Python, boto3 and the Python daemon. Build-host and control
plane tools may still use Python. Native boot diagnostics identify cloud-init timing
as not applicable. This changes startup instrumentation as well as runtime, so a
live timing comparison cannot isolate language effects alone.

This supersedes the Python-helper portion of decision 0032 for this image. Legacy
images and their matching source remain available for rollback through a coordinated
idle release. No active cycle changes runtime, and lifecycle, health, ownership,
control and IAM invariants remain unchanged. Smoke validates native networking,
absence of Python, both build identity and image integrity before promotion.
