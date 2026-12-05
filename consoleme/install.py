#!/usr/bin/env python3
"""Install the reviewed personal plugin and its persistent volume, without starting services."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import yaml


def install(root):
    source=Path(__file__).resolve().parent
    baseline=json.loads((source/'baseline.json').read_text())
    receipt=root/'.private/evidence-installed.json'
    installed=json.loads(receipt.read_text()) if receipt.exists() else {}
    files=sorted(p for p in (source/'plugin').rglob('*') if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc')
    # Check all files before writing any; preserve changes made by other tasks.
    for path in files:
        relative=str(path.relative_to(source))
        target=root/relative
        if target.exists():
            digest=hashlib.sha256(target.read_bytes()).hexdigest()
            expected={baseline.get(relative),installed.get(relative),hashlib.sha256(path.read_bytes()).hexdigest()}
            if digest not in expected:
                raise ValueError('Local file differs from the reviewed baseline: '+str(target))
    compose=root/'compose.yaml'
    document=yaml.safe_load(compose.read_text())
    volumes=document['services']['web'].setdefault('volumes',[])
    mount='evidence-data:/var/lib/consoleme-evidence'
    conflicts=[v for v in volumes if isinstance(v,str) and '/var/lib/consoleme-evidence' in v and v!=mount]
    if conflicts: raise ValueError('Existing evidence volume mount differs; inspect before installing')
    if mount not in volumes:volumes.append(mount)
    document.setdefault('volumes',{}).setdefault('evidence-data',None)
    for path in files:
        target=root/path.relative_to(source);target.parent.mkdir(parents=True,exist_ok=True)
        shutil.copyfile(path,target)
    compose.write_text(yaml.safe_dump(document,sort_keys=False))
    receipt.parent.mkdir(parents=True,exist_ok=True)
    receipt.write_text(json.dumps({str(p.relative_to(source)):hashlib.sha256(p.read_bytes()).hexdigest() for p in files},indent=2)+'\n')
    return len(files)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-root',required=True,type=Path)
    args=parser.parse_args()
    print('Installed',install(args.local_root),'plugin files; evidence-data volume configured.')
