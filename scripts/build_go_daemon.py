#!/usr/bin/env python3
"""Build the pinned native daemon. All output/caches stay in ignored artifacts."""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess

ROOT = Path(__file__).resolve().parents[1]

def build(output: Path, *, go: str | None = None, command: str = 'cloud-glider') -> dict:
    if command not in ('cloud-glider','cloud-glider-boot'):
        raise ValueError('Unsupported native executable')
    executable = go or os.environ.get('GLIDER_GO') or shutil.which('go')
    if not executable:
        raise RuntimeError('Go 1.26.0 is required; set GLIDER_GO to its executable')
    executable = str(Path(executable).resolve())
    directory = ROOT / '.artifacts/go'
    directory.mkdir(parents=True, exist_ok=True)
    version = subprocess.check_output([executable, 'version'], text=True).strip()
    if version.split()[2] != 'go1.26.0':
        if go or os.environ.get('GLIDER_GO'):
            raise RuntimeError('Use pinned Go 1.26.0; found '+version)
        # Resolve the exact official toolchain on existing CI runners without
        # changing workflows, permissions, or the selected release version.
        bootstrap={**os.environ,'GOTOOLCHAIN':'go1.26.0','GOMODCACHE':str(directory/'module-cache'),
                   'GOPROXY':'https://proxy.golang.org','GOSUMDB':'sum.golang.org'}
        goroot=subprocess.check_output([executable,'env','GOROOT'],env=bootstrap,text=True).strip()
        executable=str(Path(goroot)/'bin/go')
        version=subprocess.check_output([executable,'version'],text=True).strip()
        if version.split()[2]!='go1.26.0':
            raise RuntimeError('Pinned toolchain resolution failed: '+version)
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, 'GOTOOLCHAIN':'local', 'GOOS':'linux', 'GOARCH':'arm64',
           'GOARM64':'v8.0', 'CGO_ENABLED':'0', 'GOCACHE':str(directory/'build-cache'),
           'GOMODCACHE':str(directory/'module-cache'), 'GOPROXY':'off', 'GOSUMDB':'off'}
    source = subprocess.check_output(['git','-C',str(ROOT),'rev-parse','HEAD'],text=True).strip()
    manifests={name:(ROOT/'daemon-go'/name).read_bytes() for name in ('go.mod','go.sum')}
    downloaded=subprocess.run([executable,'mod','download','all'],cwd=ROOT/'daemon-go',env=env,
                              capture_output=True,text=True)
    if downloaded.returncode:
        online={**env,'GOPROXY':'https://proxy.golang.org','GOSUMDB':'sum.golang.org'}
        subprocess.run([executable,'mod','download','all'],cwd=ROOT/'daemon-go',env=online,check=True,
                       capture_output=True,text=True)
    verified = subprocess.run([executable,'mod','verify'],cwd=ROOT/'daemon-go',env=env,
                              check=True,capture_output=True,text=True)
    if any((ROOT/'daemon-go'/name).read_bytes()!=data for name,data in manifests.items()):
        raise RuntimeError('Dependency manifests changed; review and commit them before building a release')
    subprocess.run([executable,'build','-trimpath','-buildvcs=false',
                    '-ldflags=-s -w -X main.sourceCommit='+source,
                    '-o',str(output),'./cmd/'+command],cwd=ROOT/'daemon-go',env=env,check=True)
    info = subprocess.check_output([executable,'version','-m',str(output)],text=True)
    receipt = dict(source_commit=source, toolchain=version,module_verification=verified.stdout.strip(),
                   toolchain_executable_sha256=hashlib.sha256(Path(executable).read_bytes()).hexdigest(),
                   sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                   size_bytes=output.stat().st_size, build_info=info,
                   go_mod_sha256=hashlib.sha256((ROOT/'daemon-go/go.mod').read_bytes()).hexdigest(),
                   go_sum_sha256=hashlib.sha256((ROOT/'daemon-go/go.sum').read_bytes()).hexdigest())
    output.with_suffix(output.suffix+'.json').write_text(json.dumps(receipt,indent=2)+'\n')
    return receipt

if __name__ == '__main__':
    import argparse
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--go')
    args=parser.parse_args()
    print(json.dumps(build(args.output,go=args.go),indent=2))
