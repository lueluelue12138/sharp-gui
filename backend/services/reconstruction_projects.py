"""维护可继续补拍的私有重建数据。每次生成独立项目，源模型始终只读。"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from pathlib import Path

from backend.services import brush_engine, model_gallery

PROJECT_VERSION = 1
VIEW_NAME = re.compile(r's[0-9]{4,8}_(?:frame|photo)_[0-9]{6,10}\.(?:jpg|png)')
SPARSE_FILES = ('cameras.bin', 'images.bin', 'points3D.bin', 'frames.bin', 'rigs.bin')


class UnavailableProject(ValueError):
    """原始项目缺失、已修改或与所选模型不匹配。"""


def _checked(root, *parts):
    """限制在预定的本地目录，并拒绝符号链接和 Windows 目录联接。"""
    root = Path(root).resolve()
    child = root.joinpath(*parts)
    if child.resolve() != child or not child.is_relative_to(root) or '..' in child.parts:
        raise UnavailableProject('Unsafe reconstruction project path')
    return child


def _root(paths):
    return _checked(paths.video_reconstruction_folder, 'projects')


def _manifest(paths, model_id, project_id):
    if not isinstance(project_id, str) or not re.fullmatch(r'[0-9a-f]{32}', project_id):
        raise UnavailableProject('Invalid project identifier')
    directory = _checked(_root(paths), project_id)
    path = _checked(directory, 'manifest.json')
    if path.stat().st_size > 4 * 1024 * 1024:
        raise UnavailableProject('Invalid project manifest')
    data = json.loads(path.read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or data.get('version') != PROJECT_VERSION
            or data.get('owner') != model_id or data.get('project') != project_id):
        raise UnavailableProject('Project does not belong to this model')
    return directory, data


def reshoot_kind(paths, model_id, metadata):
    """仅允许本应用生成的原始重建，旧版有源视频的模型可从头联合重建。"""
    if (not model_id or model_gallery.normalize_model_item_id(model_id) != model_id
            or metadata.get('generator') != 'video_3dgs' or metadata.get('editing')):
        return None
    try:
        if metadata.get('reconstruction_project_id'):
            _, data = _manifest(paths, model_id, metadata['reconstruction_project_id'])
            ply = _checked(paths.output_folder, f'{model_id}.ply')
            if data['ply_size'] == ply.stat().st_size:
                return 'incremental'
        if (metadata.get('source_media_type') == 'video'
                and (metadata.get('source_media_id') or metadata.get('source_video_path'))):
            return 'rebuild'
    except (KeyError, OSError, ValueError, TypeError):
        return None
    return None


def _digest(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def source_fingerprints(paths, model_id, project_id):
    """对补拍素材做跨代去重。旧版快照只能从原样保留的照片恢复摘要。"""
    _, data = _manifest(paths, model_id, project_id)
    values = data.get('sources')
    if values is None:
        values = [digest for key, digest in data['files'].items() if key.startswith('images/')]
    if not isinstance(values, list) or not all(
            isinstance(value, str) and re.fullmatch('[0-9a-f]{64}', value) for value in values):
        raise UnavailableProject('Invalid source fingerprints')
    return set(values)


def _copy_checked(source, target, expected, cancelled):
    """复制时同时校验，避免父项目同步变更或硬链接污染旧模型。"""
    digest = hashlib.sha256()
    with source.open('rb') as reader, target.open('xb') as writer:
        while chunk := reader.read(4 * 1024 * 1024):
            if cancelled():
                raise InterruptedError
            digest.update(chunk)
            writer.write(chunk)
    if digest.hexdigest() != expected:
        raise UnavailableProject('The saved reconstruction has changed')


def materialize(paths, task, job_dir, data_dir, cancelled):
    """校验项目和 PLY，复制出仅本次任务可写的数据库、图片与相机。"""
    model_id = task['parent_model_id']
    try:
        if model_gallery.normalize_model_item_id(model_id) != model_id:
            raise UnavailableProject('Invalid model identifier')
        metadata = model_gallery.read_model_metadata(paths, model_id)
        project_id = task['parent_project_id']
        if (metadata.get('reconstruction_project_id') != project_id
                or reshoot_kind(paths, model_id, metadata) != 'incremental'):
            raise UnavailableProject('Source model has changed')
        directory, data = _manifest(paths, model_id, project_id)
        groups = data['groups']
        names = [name for group in groups for name in group['names']]
        if not names or len(names) > 10000 or len(set(names)) != len(names):
            raise UnavailableProject('Invalid source views')
        for name in names:
            if not VIEW_NAME.fullmatch(name):
                raise UnavailableProject('Unsafe source view')
        dest = Path(data_dir)
        sparse = dest / 'prior'
        sparse.mkdir()
        files = data['files']

        def restore(relative, target):
            _copy_checked(_checked(directory, relative), target, files[relative], cancelled)

        for name in SPARSE_FILES:
            if name in files:
                restore(name, sparse / name)
        for name in names:
            restore('images/' + name, dest / 'images' / name)
        restore('database.db', dest / 'colmap' / 'database.db')
        _copy_checked(_checked(paths.output_folder, model_id + '.ply'), Path(job_dir) / 'parent.ply',
                      data['ply_sha256'], cancelled)
        data['registered_names'] = brush_engine.inspect_colmap_models(sparse)['image_names']
        if not set(data['registered_names']).issubset(names):
            raise UnavailableProject('Unknown camera in source reconstruction')
        return data
    except (InterruptedError, UnavailableProject):
        raise
    except (KeyError, TypeError, ValueError, OSError, AttributeError) as exc:
        raise UnavailableProject('The reconstruction project is missing or incomplete') from exc


def save_project(paths, task, data_dir, cancelled):
    """只保留再次配准需要的原图、特征数据库和原始坐标系，不保留训练缓存。"""
    src = Path(data_dir)
    model = brush_engine.inspect_colmap_models(src)
    sparse = Path(model['model_dir'])
    project_id = uuid.uuid4().hex
    root = _root(paths)
    root.mkdir(parents=True, exist_ok=True)
    ply = Path(task['output_path'])
    groups = task['_view_groups']
    files = {}
    manifest = {
        'version': PROJECT_VERSION, 'project': project_id, 'owner': task['output_name'],
        'groups': groups, 'files': files, 'up_alignment': task['details']['up_alignment'],
        'ply_sha256': _digest(ply), 'ply_size': ply.stat().st_size,
        'point_count': task['details']['output_stats']['vertex_count'],
        'source_count': task.get('source_count', 1),
        'sources': task.get('_source_fingerprints') or ([task['source_id']] if task.get('source_id') else []),
        'alpha_pixels': task.get('_alpha_pixels', {}),
    }
    with tempfile.TemporaryDirectory(dir=root, prefix='.saving-') as temp:
        temp = Path(temp)
        (temp / 'images').mkdir()

        def store(source, relative):
            if cancelled():
                raise InterruptedError
            target = temp / relative
            if task.get('keep_intermediate_files') or task.get('mode') == 'object':
                shutil.copyfile(source, target)
            else:
                # 位于同一工作区，移动本任务独占的文件，避免多份 4K 副本。
                os.replace(source, target)
            files[relative] = _digest(target)

        for group in groups:
            for name in group['names']:
                if not VIEW_NAME.fullmatch(name):
                    raise ValueError('Unexpected view name')
                store(src / 'images' / name, 'images/' + name)
        for name in SPARSE_FILES:
            if (sparse / name).is_file():
                store(sparse / name, name)
        store(src / 'colmap' / 'database.db', 'database.db')
        if task.get('_raw_orbit_ply'):
            # 提交快照前原件必须仍在任务目录，快照写入失败时才能回退。
            original = task['_raw_orbit_ply']
            try:
                os.link(original, temp / 'raw.ply')
            except OSError:
                shutil.copyfile(original, temp / 'raw.ply')
            files['raw.ply'] = _digest(temp / 'raw.ply')
        (temp / 'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, root / project_id)
    task['reconstruction_project_id'] = project_id


def delete_project(paths, model_id, metadata):
    """只有拥有该项目的模型才能删除它，编辑副本不继承删除权。"""
    project_id = metadata.get('reconstruction_project_id')
    if not project_id:
        return False
    try:
        directory, _ = _manifest(paths, model_id, project_id)
        shutil.rmtree(directory)
        return True
    except (ValueError, OSError, TypeError):
        return False
