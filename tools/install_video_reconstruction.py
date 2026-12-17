#!/usr/bin/env python3
"""安装 Windows 视频路线所需的原生 COLMAP 与固定版本 Brush。"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.install_brush import download_verified_archive, install_brush, sha256_file
TOOLS_DIR = ROOT / '.sharp-gui-tools'
COLMAP_DIR = TOOLS_DIR / 'colmap'
COLMAP_VERSION = '4.2.1-runtime.2'
COLMAP_ARCHIVE = f'colmap-{COLMAP_VERSION}-windows-x64-f5438334-run46248639027-attempt1.zip'
COLMAP_URL = f'https://github.com/ooolabdev/ooosplat-colmap/releases/download/colmap-{COLMAP_VERSION}/{COLMAP_ARCHIVE}'
COLMAP_ARCHIVE_SHA256 = '7f9e850fee97808a9298c1a442202ba56e4ac4c51e4a587c1c0e9c4b356e650c'
COLMAP_LOCK_SHA256 = '0e166fa65831ab0a2cab1a46e5f6ad9bf2ae1bcd6d6d1778b65d7a1bb5c71d0c'


def verify_colmap(directory: Path) -> str:
    executable = directory / 'bin' / 'colmap.exe'
    result = subprocess.run([str(executable), '-h'], check=True, capture_output=True,
                            text=True, encoding='utf-8', errors='replace', timeout=30)
    return (result.stdout + result.stderr).splitlines()[0]


def extract_colmap(archive_path: Path, destination: Path) -> None:
    root = destination.resolve()
    with zipfile.ZipFile(archive_path) as archive:
        for entry in archive.infolist():
            target = (root / entry.filename).resolve()
            if not target.is_relative_to(root):
                raise ValueError('COLMAP archive contains a path outside its destination')
        archive.extractall(root)


def verify_locked_colmap(directory: Path) -> str:
    """先校验由固定摘要保护的上游清单与运行库，再执行 CLI。"""
    lock = directory / 'SHA256SUMS'
    if sha256_file(lock) != COLMAP_LOCK_SHA256:
        raise ValueError('Unexpected COLMAP integrity manifest')
    for line in lock.read_text(encoding='utf-8').splitlines():
        digest, name = line.split(maxsplit=1)
        target = (directory / name).resolve()
        if not target.is_relative_to(directory.resolve()) or sha256_file(target) != digest:
            raise ValueError(f'COLMAP integrity check failed for {name}')
    return verify_colmap(directory)


def ensure_colmap(*, upgrade=False, archive=None) -> Path:
    """更新使用独立临时目录，完整保留之前的本机安装。"""
    if (COLMAP_DIR / 'SHA256SUMS').is_file() and sha256_file(COLMAP_DIR / 'SHA256SUMS') == COLMAP_LOCK_SHA256:
        print(f'[OK] {verify_locked_colmap(COLMAP_DIR)}', flush=True)
        return COLMAP_DIR
    if not upgrade and (COLMAP_DIR / 'bin' / 'colmap.exe').is_file():
        print(f'[OK] {verify_colmap(COLMAP_DIR)}', flush=True)
        return COLMAP_DIR
    TOOLS_DIR.mkdir(parents=True, exist_ok=True)
    # 只迁移已验证的原生程序，保持重建结果；不复制旧 Python 环境。
    legacy_native = ROOT / '.video-reconstruction-env' / 'colmap'
    with tempfile.TemporaryDirectory(prefix='colmap-install-', dir=TOOLS_DIR) as temporary:
        staging = Path(temporary) / 'colmap'
        if not upgrade and (legacy_native / 'bin' / 'colmap.exe').is_file():
            version = verify_colmap(legacy_native)
            shutil.copytree(legacy_native, staging)
            provenance = {'source': 'existing-native-installation', 'version': version}
        else:
            if archive is None:
                print(f'[INFO] Downloading COLMAP {COLMAP_VERSION}', flush=True)
                archive = download_verified_archive(
                    COLMAP_URL, TOOLS_DIR / '.downloads' / COLMAP_ARCHIVE, COLMAP_ARCHIVE_SHA256,
                )
            elif sha256_file(archive) != COLMAP_ARCHIVE_SHA256:
                raise ValueError('COLMAP archive SHA-256 mismatch')
            staging.mkdir()
            extract_colmap(archive, staging)
            provenance = {'source': COLMAP_URL, 'version': verify_locked_colmap(staging),
                          'archiveSha256': COLMAP_ARCHIVE_SHA256, 'runtime': COLMAP_VERSION}
        (staging / 'INSTALLATION.json').write_text(json.dumps(provenance, indent=2) + '\n', encoding='utf-8')
        backup = None
        if COLMAP_DIR.exists():
            if not upgrade or COLMAP_DIR.resolve().parent != TOOLS_DIR.resolve():
                raise RuntimeError(f'Unexpected installation at {COLMAP_DIR}; inspect it before retrying')
            backup = TOOLS_DIR / f'colmap.previous-{uuid.uuid4().hex}'
            COLMAP_DIR.rename(backup)
            print(f'[INFO] Previous COLMAP kept in {backup}', flush=True)
        try:
            staging.rename(COLMAP_DIR)
        except BaseException:
            if backup:
                backup.rename(COLMAP_DIR)
            raise
    return COLMAP_DIR


def main() -> int:
    if os.name != 'nt':
        print('[INFO] On Linux/macOS install COLMAP and FFmpeg with your package manager, then run tools/install_brush.py.')
        return 0
    try:
        colmap = ensure_colmap(upgrade=True)
        brush = install_brush()
        print(f'[OK] Video reconstruction ready: COLMAP={colmap}, Brush={brush}', flush=True)
        print('[INFO] FFmpeg and ffprobe are provided by install.bat or the full video portable package.', flush=True)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f'[ERROR] Video dependencies could not be installed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
