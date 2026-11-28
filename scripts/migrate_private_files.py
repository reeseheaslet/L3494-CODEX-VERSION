"""Manifest/copy legacy private files; never removes source. Review before --apply."""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATHS = ('documents', 'images/family', 'images/members', 'images/profiles', 'images/discussion_attachments')


def digest(path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='copy verified files; never delete originals')
    parser.add_argument('--destination', type=Path, default=Path(os.environ.get('PRIVATE_STORAGE', ROOT / 'instance/private')))
    args = parser.parse_args()
    src = ROOT / 'static'
    dst = args.destination.resolve()
    if dst == src.resolve() or src.resolve() in dst.parents:
        parser.error('destination must be outside static')
    for prefix in PATHS:
        for file in sorted((src / prefix).rglob('*')):
            if file.is_symlink():
                raise RuntimeError(f'Symlink requires manual review: {file}')
            if not file.is_file():
                continue
            relative = file.relative_to(src)
            target = dst / relative
            checksum = digest(file)
            if target.exists() and (not target.is_file() or digest(target) != checksum):
                raise RuntimeError(f'Destination conflict: {target}')
            print(json.dumps({'path': str(relative), 'bytes': file.stat().st_size, 'sha256': checksum, 'action': 'copy' if args.apply else 'planned'}))
            if args.apply and not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                with file.open('rb') as source, target.open('xb') as output:
                    shutil.copyfileobj(source, output)
                os.chmod(target, 0o600)
                if digest(target) != checksum:
                    raise RuntimeError(f'Copy verification failed: {target}')

if __name__ == '__main__':
    main()
