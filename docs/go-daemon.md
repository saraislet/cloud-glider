# Native Go family runtime

Decision [0032](decisions/0032-native-go-family-daemon.md) defines the runtime scope.
The systemd service executes `/opt/cloud-glider/bin/cloud-glider-go`. It accepts
the existing `--config` and read-only `--timing-smoke` interfaces for schema-3
inherited EC2 families. Legacy configurations require their existing Python image;
there is no automatic language fallback inside this release.

Use Go **1.26.0** and the committed `daemon-go/go.mod` / `go.sum`. For a local
toolchain outside PATH, set `GLIDER_GO=/absolute/path/to/go`. The builder resolves
the exact official toolchain if the default Go differs and populates a dedicated
module cache from committed pins with checksum verification. Cached builds work
offline. An explicit `GLIDER_GO` must already be the pinned version. Existing CI
workflows and permissions remain unchanged.

```sh
GOCACHE=$PWD/.artifacts/go/build-cache \
GOMODCACHE=$PWD/.artifacts/go/module-cache go -C daemon-go test -race ./...
GOCACHE=$PWD/.artifacts/go/build-cache \
GOMODCACHE=$PWD/.artifacts/go/module-cache go -C daemon-go vet ./...
python3 scripts/build_daemon_artifact.py --output .artifacts/ami/daemon.tar.gz
```

The artifact builder cross-builds two static Linux ARM64 executables with CGO disabled,
GOARM64=v8.0, trimmed paths and stripped symbols. Build metadata embeds the source
commit and pins toolchain/modules; the binary receipt records hashes, size and
settings. Cross-compilation is build evidence, not native execution evidence.
Commit and review source before the release build; use the standard AMI/release
runbooks and preserve the exact private receipts.

`cloud-glider-go --contract-smoke` is strictly local: no metadata, credentials or
AWS requests. `--build-info` prints source, target, toolchain/module identity.
Guest smoke executes these natively and checks the image's source commit. The
normal lifecycle cannot run without validated EC2 identity and inherited pins.

The image uses a native Go bootstrap and verifier, systemd-networkd and systemd-resolved.
It removes Python, boto3, cloud-init and netplan from the target image. The bootstrap
accepts versioned JSON user data, verifies the image before starting the daemon,
and records both user-data and service-pre verification contexts. Native diagnostics
report cloud-init stages as not applicable, not zero-duration observations. Restoring
a Python release requires coordinated promotion of its matching source, templates,
image, artifact and pins while idle; an AMI-only rollback is insufficient. Ubuntu GRUB management packages, including
packages marked essential by apt, are removed after generating and preserving the
EFI boot files. Kernel or bootloader maintenance requires rebuilding the image;
the isolated cold guest smoke validates the preserved boot path before release.

Go timing streams retain schema 2 and include `runtime_language=go`. Startup phases
are `entrypoint_started`, `sdk_initialization` and `configuration_load`; the last
includes initial configuration/IMDS/self lookup through full config validation.
This interval overlaps SDK construction and must not be added to it. Python's
runtime import phases remain available only for historical Python comparisons.
The exporter uses separate bounded request contexts and background boot-profile
work. Receipt validation checks both verification contexts, producer sequences,
correlation, drop/error counters and canonical digest before timings are accepted.
