"""Build the cumulative Windows patch from the committed release source tree."""

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PREVIEW_SHA = '424bd0b0f831bf782c7b22bd2c041f3314136db997743f91f2ca6e95ef800e64'
PAYLOAD = 'sharp-gui-comfy-workbench-payload.zip'
PACKAGE = 'sharp-gui-v2.0.0-comfy-workbenches-patch.zip'
RUNTIME = ('backend', 'frontend/dist', 'tools/start_comfy_desktop.ps1')


def git(*args, cwd=REPO):
    return subprocess.check_output(['git', *args], cwd=cwd)


def zip_git_tree(ref, file, paths):
    git('archive', '--format=zip', f'--output={file}', ref, '--', *paths)


def file_bytes(root, name):
    path = root / name
    return path.read_bytes() if path.is_file() else None


def make_batch(action):
    lines = [
        '@echo off',
        'setlocal',
        'cd /d "%~dp0" || exit /b 1',
        'if not exist "python\\python.exe" (',
        '    echo Extract this ZIP beside portable-run.bat in your v2.0.0 portable folder.',
        '    if /i not "%~1"=="--no-pause" pause',
        '    exit /b 1',
        ')',
        f'"python\\python.exe" -B "comfy-workbench-patch.py" {action}',
        'set "result=%errorlevel%"',
        'if /i not "%~1"=="--no-pause" pause',
        'exit /b %result%',
        '',
    ]
    return '\r\n'.join(lines).encode('ascii')


def build(previous, output):
    if git('status', '--porcelain').strip():
        raise ValueError('Commit the release source and frontend build before packaging.')
    if hashlib.sha256(previous.read_bytes()).hexdigest() != PREVIEW_SHA:
        raise ValueError('The published preview hotfix ZIP digest differs.')
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='sharp-workbench-build-') as temp:
        root = Path(temp)
        original = root / 'original'
        preview = root / 'preview'
        installed = root / 'installed'
        zip_git_tree('v2.0.0', root / 'original.zip', RUNTIME[:2])
        zip_git_tree('HEAD', root / 'installed.zip', RUNTIME)
        with ZipFile(root / 'original.zip') as source:
            source.extractall(original)
            source.extractall(preview)
        with ZipFile(root / 'installed.zip') as source:
            source.extractall(installed)
        with ZipFile(previous) as archive:
            old_patch = root / 'previous.patch'
            old_patch.write_bytes(archive.read('sharp-gui-preview-hotfix.patch'))
        git('apply', '--whitespace=nowarn', str(old_patch), cwd=preview)
        changed = git('diff', '--name-only', '-z', 'v2.0.0', 'HEAD', '--', *RUNTIME)
        files = {name for name in changed.decode().split('\0') if name}
        files.update(
            item.relative_to(preview).as_posix()
            for item in (preview / 'frontend/dist').rglob('*') if item.is_file()
        )
        entries = {}
        blobs = set()
        payload_path = root / PAYLOAD
        with ZipFile(payload_path, 'w', compression=ZIP_DEFLATED, compresslevel=9) as payload:
            for name in sorted(files):
                snapshots = {
                    'original': file_bytes(original, name),
                    'preview-hotfix': file_bytes(preview, name),
                    'installed': file_bytes(installed, name),
                }
                if len(set(snapshots.values())) < 2:
                    continue
                entries[name] = {}
                for mode, content in snapshots.items():
                    checksum = None if content is None else hashlib.sha256(content).hexdigest()
                    entries[name][mode] = checksum
                    if checksum is not None and checksum not in blobs:
                        payload.writestr(f'files/{checksum}', content)
                        blobs.add(checksum)
            payload.writestr('manifest.json', json.dumps(entries, indent=2))
        package = output / PACKAGE
        with ZipFile(package, 'w', compression=ZIP_DEFLATED, compresslevel=9) as archive:
            archive.write(payload_path, PAYLOAD, compress_type=ZIP_STORED)
            archive.write(HERE / 'install.py', 'comfy-workbench-patch.py')
            archive.write(HERE / 'README.md', 'README-comfy-workbench-patch.md')
            archive.writestr('apply-comfy-workbench-patch.bat', make_batch('apply'))
            archive.writestr('revert-comfy-workbench-patch.bat', make_batch('revert'))
        checksum = hashlib.sha256(package.read_bytes()).hexdigest()
        (output / (PACKAGE + '.sha256.txt')).write_text(f'{checksum}  {PACKAGE}\n', encoding='ascii')
        print(f'{package}\nSHA256 {checksum}\n{len(entries)} application files')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('previous', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    build(args.previous.resolve(), args.output.resolve())
