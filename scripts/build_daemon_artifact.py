#!/usr/bin/env python3
"""Build a deterministic Cloud Glider daemon tarball."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import tarfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DAEMON_ROOT = ROOT / "daemon"
SOURCE_FILES = (Path('bin/cloud-glider-go'),Path('bin/cloud-glider-boot'))


def build(output: Path) -> dict[str, object]:
    import importlib.util
    spec = importlib.util.spec_from_file_location('build_go_daemon', ROOT/'scripts/build_go_daemon.py')
    native_builder = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(native_builder)
    native = ROOT / '.artifacts/go/bin/cloud-glider-go'
    go_receipt = native_builder.build(native)
    boot = ROOT / '.artifacts/go/bin/cloud-glider-boot'
    boot_receipt = native_builder.build(boot,command='cloud-glider-boot')
    archive_files = SOURCE_FILES
    output.parent.mkdir(parents=True, exist_ok=True)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for relative in archive_files:
            source = native if relative == Path('bin/cloud-glider-go') else boot
            data = source.read_bytes()
            info = tarfile.TarInfo(str(relative))
            info.size = len(data)
            info.mode = 0o755
            info.mtime = 0
            info.uid = info.gid = 0
            info.uname = info.gname = "root"
            archive.addfile(info, io.BytesIO(data))
    with output.open("wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as compressed:
            compressed.write(buffer.getvalue())
    data = output.read_bytes()
    return {
        "artifact": str(output),
        "sha256": hashlib.sha256(data).hexdigest(),
        "size_bytes": len(data),
        "files": [str(path) for path in archive_files],
        "go_binary": go_receipt,
        "boot_binary":boot_receipt,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(build(args.output), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
