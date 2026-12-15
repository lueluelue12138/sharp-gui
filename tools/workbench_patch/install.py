"""Install or remove the cumulative patch from a Sharp GUI Windows portable root."""

import argparse
import hashlib
import json
import msvcrt
import os
from pathlib import Path, PurePosixPath
import stat
import sys
import tempfile
from zipfile import BadZipFile, ZipFile


ROOT = Path(__file__).resolve().parent
PAYLOAD = 'sharp-gui-comfy-workbench-payload.zip'
STATE = '.sharp-gui-comfy-workbench-patch.json'
LOCK = '.sharp-gui-comfy-workbench-patch.lock'
SOURCE = 'c8b446c2584cb97a62bfdfb8829cf7ae82053624'
TARGETS = {'cu126-mainstream', 'cu128-rtx50', 'cu128-rtx50-video-recon'}
BASELINES = ('original', 'preview-hotfix')


def safe_path(relative):
    name = PurePosixPath(relative)
    if name.is_absolute() or not name.parts or any(part == '..' or ':' in part or '\\' in part for part in name.parts):
        raise ValueError(f'Invalid patch path: {relative}')
    current = ROOT
    for part in name.parts:
        current /= part
        try:
            attributes = current.lstat().st_file_attributes
        except FileNotFoundError:
            break
        if attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f'Linked path in patch destination: {relative}')
    return ROOT.joinpath(*name.parts)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def file_digest(path):
    try:
        return digest(path.read_bytes())
    except FileNotFoundError:
        return None


def replace_file(path, data):
    if data is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def check_portable():
    launcher = safe_path('portable-run.bat')
    if not launcher.is_file() or not (ROOT / 'portable-package.json').is_file():
        raise ValueError('Extract the whole patch ZIP beside portable-run.bat in a v2.0.0 Windows portable folder.')
    metadata = json.loads(safe_path('portable-package.json').read_text(encoding='utf-8-sig'))
    if (metadata.get('sourceRevision') != SOURCE
            or metadata.get('portableRuntimeRevision') != 4
            or metadata.get('target') not in TARGETS
            or safe_path('version.txt').read_text(encoding='utf-8-sig').strip() != 'v2.0.0'):
        raise ValueError('This patch requires an original Sharp GUI v2.0.0 Windows portable bundle.')


def transition(archive, entries, before, after):
    changes = []
    for relative, versions in entries.items():
        path = safe_path(relative)
        current = file_digest(path)
        wanted = versions[after]
        if current == wanted:
            continue
        if current != versions[before]:
            raise ValueError(f'File differs from both supported versions: {relative}')
        content = None if wanted is None else archive.read(f'files/{wanted}')
        if content is not None and digest(content) != wanted:
            raise ValueError(f'Corrupt patch content for {relative}')
        changes.append((path, content))
    for path, content in changes:
        replace_file(path, content)


def save_state(path, phase, baseline):
    replace_file(path, json.dumps({'phase': phase, 'baseline': baseline}).encode('utf-8'))


def run(action, archive):
    entries = json.loads(archive.read('manifest.json'))
    state_path = safe_path(STATE)
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding='utf-8'))
        baseline = state['baseline']
        phase = state['phase']
        if baseline not in BASELINES or phase not in {'installing', 'installed', 'restoring'}:
            raise ValueError('Invalid patch state. Keep your files and see the release instructions.')
        if phase == 'installed' and action == 'apply':
            transition(archive, entries, 'installed', 'installed')
            print('The ComfyUI workbench patch is already installed.')
            return
        save_state(state_path, 'restoring', baseline)
        transition(archive, entries, 'installed', baseline)
        state_path.unlink()
        if action == 'revert':
            print('The portable installation was restored to its previous state.')
            return

    if action == 'revert':
        print('The ComfyUI workbench patch is not installed.')
        return

    current = {name: file_digest(safe_path(name)) for name in entries}
    baseline = next((mode for mode in BASELINES if all(
        current[name] == versions[mode] for name, versions in entries.items()
    )), None)
    if baseline is None:
        divergent = next((name for name, versions in entries.items()
                          if current[name] not in (versions[mode] for mode in BASELINES)), None)
        extra = f' First mismatched file: {divergent}.' if divergent else ''
        raise ValueError('The program files do not match v2.0.0 or the published preview hotfix.' + extra)

    save_state(state_path, 'installing', baseline)
    try:
        transition(archive, entries, baseline, 'installed')
        save_state(state_path, 'installed', baseline)
    except (OSError, ValueError, BadZipFile, KeyError):
        transition(archive, entries, 'installed', baseline)
        state_path.unlink()
        raise
    print('ComfyUI workbench patch installed. Start Sharp GUI with portable-run.bat.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('apply', 'revert'))
    args = parser.parse_args()
    try:
        check_portable()
        with safe_path(LOCK).open('a+b') as lock:
            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise ValueError('Another ComfyUI patch operation is already running.') from exc
            with ZipFile(safe_path(PAYLOAD)) as archive:
                run(args.action, archive)
    except (OSError, ValueError, BadZipFile, KeyError) as exc:
        print(f'Patch operation stopped. Close Sharp GUI and retry. {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
