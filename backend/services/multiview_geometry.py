"""统一多视图配准。增量任务仅匹配新增视角，核对原坐标系后才允许复用高斯。"""

import os
import sqlite3
import struct
import subprocess
from contextlib import closing
from pathlib import Path
from shutil import which

import numpy as np
from PIL import Image

from backend.services import (
    brush_engine, reconstruction_matching, reconstruction_progress, reconstruction_projects, reconstruction_views,
    video_geometry,
)


class CommandFailed(Exception):
    """外部工具已退出，携带脱敏前的内部日志供既有错误分类器解析。"""

    def __init__(self, lines):
        super().__init__('Geometry command failed')
        self.lines = lines


def _mapper_help(env):
    result = subprocess.run([which('colmap') or 'colmap', 'mapper', '-h'], env=env, timeout=15,
                            capture_output=True, encoding='utf-8', errors='replace')
    return result.stdout + result.stderr


def _update_cameras(root):
    """将上次 BA 优化过的标定写入数据库副本，防止复用初始猜测的焦距。"""
    cameras = brush_engine.read_cameras(root / 'prior')
    with closing(sqlite3.connect(root / 'colmap' / 'database.db')) as db, db:
        for key, camera in cameras.items():
            params = camera['params']
            updated = db.execute('UPDATE cameras SET params=?, prior_focal_length=1 '
                                 'WHERE camera_id=? AND width=? AND height=? AND model=?',
                                 (struct.pack(f'<{len(params)}d', *params), key, camera['width'],
                                  camera['height'], camera['model']))
            if updated.rowcount != 1:
                raise reconstruction_projects.UnavailableProject('Saved camera is missing')
    return cameras


def _extract_features(root, command, views, cameras, relation, execute, report):
    """每组共享内参，仅在明确同机且分辨率唯一匹配时沿用历史相机。"""
    used = []
    extracted = 0
    for index, ((size, _), names) in enumerate(views['cameras'].items()):
        report('features', feature_views=extracted)
        listing = root / f'camera-{index}.txt'
        listing.write_text('\n'.join(names) + '\n', encoding='utf-8')
        args = [*command, '--image_list_path', str(listing)]
        matching = [key for key, camera in cameras.items() if (camera['width'], camera['height']) == size]
        if relation == 'same' and len(matching) == 1:
            args += ['--ImageReader.existing_camera_id', str(matching[0])]
            used.append(matching[0])
        if any(name in views['alpha_pixels'] for name in names):
            for name in names:
                if name not in views['alpha_pixels']:
                    Image.new('L', size, 255).save(root / 'masks' / (name + '.png'))
            args += ['--ImageReader.mask_path', str(root / 'masks')]
        execute(args, 'video_geometry', 23)
        extracted += len(names)
    report('features', feature_views=extracted)
    return sorted(set(used))


def _preserves_poses(root, model):
    """防止相机被重定位或整体归一化后，将旧高斯放入错误坐标系。"""
    prior = brush_engine.inspect_colmap_models(root / 'prior')
    current = dict(zip(model['image_names'], brush_engine._read_colmap_poses(model['model_dir'], 'bin')))
    for name, (rotation, translation) in zip(prior['image_names'], brush_engine._read_colmap_poses(root / 'prior', 'bin')):
        if name not in current:
            return False
        new_r, new_t = current[name]
        if not np.allclose(new_r, rotation, atol=1e-6) or not np.allclose(new_t, translation, atol=1e-5):
            return False
    return True


def _try_global_photos(root, executable, count, execute, report):
    """单机多图先用分布均衡的轨迹定位，再对完整匹配重新三角化并精调。"""
    path = root / 'global-trial' / 'sparse'
    path.mkdir(parents=True)
    report('map', solver='ceres')
    try:
        execute([executable, 'global_mapper', '--database_path', str(root / 'colmap' / 'database.db'),
                 '--image_path', str(root / 'images'), '--output_path', str(path),
                 '--GlobalMapper.random_seed', '42', '--GlobalMapper.ba_backend', 'CERES',
                 '--GlobalMapper.ba_gpu_index', '0', '--GlobalMapper.track_required_tracks_per_view', '800',
                 '--GlobalMapper.ba_num_iterations', '2', '--GlobalMapper.gp_max_num_iterations', '50',
                 '--GlobalMapper.ba_ceres_max_num_iterations', '50'], 'video_geometry', 42)
        candidate = brush_engine.inspect_colmap_models(path.parent)
        if candidate['registered_images'] != count or candidate['sfm_points'] < count * 40:
            return False
        intrinsics = brush_engine.read_cameras(Path(candidate['model_dir']))
        if len(intrinsics) != 1:
            return False
        camera = next(iter(intrinsics.values()))
        if not .3 < camera['fy'] / max(camera['width'], camera['height']) < 4.:
            return False
    except (CommandFailed, ValueError):
        return False
    os.replace(path, root / 'colmap' / 'sparse')
    return True


def _map(root, command, mapper_help, count, cameras, execute, report, *, global_photos=False):
    sparse = root / 'colmap' / 'sparse'
    database = sparse.parent / 'database.db'
    options, stats = reconstruction_matching.mapper_options(
        database, caspar_available=('--Mapper.ba_global_backend' in mapper_help and
                                    ('bd1fcf6' in mapper_help or 'CASPAR' in mapper_help.upper())),
    )
    if (global_photos and not cameras and stats['verified_matches'] >= count * 250
            and _try_global_photos(root, command[0], count, execute, report)):
        return {**stats, 'mapper': 'global', 'global_ba': 'ceres'}
    sparse.mkdir(exist_ok=True)
    args = list(command)
    if count < 10:
        args += ['--Mapper.min_model_size', '2', '--Mapper.tri_ignore_two_view_tracks', '0']
    if cameras:
        fixed = root / 'fixed-cameras.txt'
        fixed.write_text(''.join(f'{key}\n' for key in sorted(cameras)), encoding='utf-8')
        args += ['--input_path', str(root / 'prior'), '--Mapper.fix_existing_frames', '1',
                 '--Mapper.constant_camera_list_path', str(fixed)]
    try:
        report('map', solver=stats['global_ba'])
        execute([*args, *options], 'video_geometry', 42)
    except CommandFailed as exc:
        # 只对后端不可用重试。几何失败或坏图不重复昂贵的全局求解。
        tail = '\n'.join(exc.lines[-30:]).casefold()
        if stats['global_ba'] != 'caspar' or not any(x in tail for x in ('caspar', 'cublas', 'cusolver', 'cuda')):
            raise
        os.replace(sparse, root / 'caspar-failed')
        sparse.mkdir()
        report('map', solver='ceres-fallback')
        execute(args, 'video_geometry', 42)
        stats['global_ba'] = 'ceres-fallback'
    return stats


def _summary(views, model, parent, matching, solver, shared):
    old = set(views['old_names'])
    new = set()
    for group in views['groups']:
        (old if group.get('original') else new).update(group['names'])
    known = old | new
    registered = set(model['image_names']) if model else set()
    if not registered.issubset(known):
        raise ValueError('Unrecognized view in reconstruction')
    previous = len(old & registered)
    added = len(new & registered)
    ratio = len(registered) / max(1, len(known))
    new_ratio = added / max(1, len(new))
    min_views = 2 if any(g['kind'] == 'photo' for g in views['groups'] + views['old_groups']) else 8
    usable = (len(registered) >= min_views and ratio >= video_geometry.MIN_REGISTRATION_RATIO
              and added > 0 and (not old or previous >= 2) and model['sfm_points'] > 0)
    if parent:
        usable = usable and set(parent['registered_names']).issubset(registered)
    temporal = []
    for group in views['groups']:
        if group['kind'] == 'video':
            ids = [i for i, name in enumerate(group['names']) if name in registered]
            temporal.append((ids[-1] - ids[0] + 1) / len(group['names']) if ids else 0)
    return {
        **(views['plans'][0] if len(views['plans']) == 1 else {}),
        'extracted_frames': len(known), 'registered_frames': len(registered),
        'previous_views': len(old), 'previous_registered': previous,
        'added_views': len(new), 'added_registered': added, 'added_registration_ratio': new_ratio,
        'registration_ratio': ratio, 'temporal_coverage': min(temporal, default=None),
        'sfm_points': int(model['sfm_points']) if model else 0, 'usable': bool(usable),
        'camera_count': len(set(model['camera_ids'])) if model else 0,
        'shared_camera_count': len(shared), 'matching_method': matching['strategy'],
        'nonlocal_matching': matching, 'solver': solver,
        'initialization': 'parent' if parent else ('joint_rebuild' if old else 'sfm'),
    }


def _retry_photo_mapping(root, executable, views, model, summary, shared, execute, report):
    """小批纯照片有缺失时，用相同匹配尝试全局求解。只有覆盖改善才替换增量结果。"""
    count = summary['extracted_frames']
    if (views['old_names'] or not 8 <= count <= 100 or summary['registration_ratio'] >= 0.95
            or any(group['kind'] != 'photo' for group in views['groups'])):
        return model, summary
    path = root / 'global-sfm' / 'sparse'
    path.mkdir(parents=True)
    report('map', solver='ceres-fallback')
    try:
        execute([executable, 'global_mapper', '--database_path', str(root / 'colmap' / 'database.db'),
                 '--image_path', str(root / 'images'), '--output_path', str(path),
                 '--GlobalMapper.random_seed', '42', '--GlobalMapper.gp_use_gpu', '0',
                 '--GlobalMapper.ba_ceres_use_gpu', '0', '--GlobalMapper.ba_backend', 'CERES'],
                'video_geometry', 45)
        candidate = brush_engine.inspect_colmap_models(path.parent)
        result = _summary(views, candidate, None, summary['nonlocal_matching'],
                          {'global_ba': 'ceres-fallback', 'mapper': 'global'}, shared)
    except (CommandFailed, ValueError):
        return model, summary
    if not result['usable'] or result['registered_frames'] <= summary['registered_frames']:
        return model, summary
    sparse = root / 'colmap' / 'sparse'
    os.replace(sparse, root / 'incremental-sparse')
    os.replace(path, sparse)
    result['incremental_registered'] = summary['registered_frames']
    return brush_engine.inspect_colmap_models(root), result


def _commands(root, profile, options):
    # 底层始终使用原生匹配与几何验证，Python 仅提交不重复的图像对。
    pair_profile = {**profile, 'matching_method': 'sequential', 'sfm_nonlocal_matching': True}
    feature, _, match, mapper = video_geometry.build_colmap_commands(root, pair_profile, options)
    return feature, match, mapper


def run_geometry(manager, task_id, task, job_dir, data_dir, profile, run_command, env):
    """单视频低覆盖允许补密一次，组合输入保留数据库扩大新图的匹配范围。"""
    def cancelled():
        with manager.task_lock:
            return manager.task_status.get(task_id, {}).get('status') == 'cancelled'

    def execute(command, stage, progress):
        code, lines, stopped = run_command(manager, task_id, command, cwd=job_dir, stage=stage, progress=progress)
        if stopped:
            raise InterruptedError
        if code:
            raise CommandFailed(lines)

    def report(phase, **values):
        reconstruction_progress.report(manager, task_id, phase, **values)

    options = video_geometry.colmap_option_names(env)
    mapper_help = _mapper_help(env)
    root = Path(data_dir)
    parent = None
    cameras = {}
    candidates, attempts = [], []
    try:
        for attempt in range(2):
            report('prepare', attempt=attempt + 1)
            denser = bool(attempt and not task.get('materials') and profile.get('sampling_fps'))
            if denser:
                root = Path(job_dir) / 'colmap-rescue'
            feature, match, mapper = _commands(root, profile, options)
            if not attempt or denser:
                (root / 'images').mkdir(parents=True, exist_ok=True)
                (root / 'colmap').mkdir(exist_ok=True)
                if task.get('parent_project_id'):
                    report('restore')
                    if '--Mapper.fix_existing_frames' not in mapper_help or '--Mapper.constant_camera_list_path' not in mapper_help:
                        raise reconstruction_projects.UnavailableProject('Install the matching COLMAP runtime.')
                    parent = reconstruction_projects.materialize(manager.paths, task, job_dir, root, cancelled)
                    cameras = _update_cameras(root)
                    task['source_count'] = len(task['materials']) + parent['source_count']
                views = reconstruction_views.prepare_views(task, root, profile, env, execute, cancelled,
                                                           parent=parent, denser=denser, report=report)
                shared = _extract_features(root, feature, views, cameras, task.get('camera_relation'), execute, report)
            elif (root / 'colmap' / 'sparse').exists():
                os.replace(root / 'colmap' / 'sparse', root / 'sparse-first')
                if candidates:
                    candidates[0]['saved'] = root / 'sparse-first'
            report('retrieve')
            matching = reconstruction_matching.write_pairs(
                root, views['groups'], old_names=views['old_names'], broaden=bool(attempt), cancelled=cancelled,
            )
            if matching['candidate_pairs']:
                report('match', matching_pairs=matching['candidate_pairs'])
                execute(match, 'video_geometry', 34)
            count = len(views['old_names']) + sum(len(group['names']) for group in views['groups'])
            solver = {}
            try:
                global_photos = (not attempt and not parent and not views['old_names'] and 24 <= count <= 100
                                 and len(views['cameras']) == 1 and matching['strategy'] == 'exhaustive'
                                 and all(group['kind'] == 'photo' for group in views['groups']))
                solver = _map(root, mapper, mapper_help, count, cameras, execute, report, global_photos=global_photos)
                model = brush_engine.inspect_colmap_models(root)
            except CommandFailed as exc:
                if not any(marker in '\n'.join(exc.lines).casefold() for marker in (
                        'no good initial image pair', 'failed to create any sparse model',
                        'no images with matches', 'no images registered', 'no reconstruction')):
                    raise
                model = None
            except ValueError:
                model = None
            summary = _summary(views, model, parent, matching, solver, shared)
            if not parent and not attempt:
                model, summary = _retry_photo_mapping(
                    root, mapper[0], views, model, summary, shared, execute, report,
                )
            if parent and summary['usable'] and not _preserves_poses(root, model):
                raise reconstruction_projects.UnavailableProject('The original cameras were moved during registration.')
            attempts.append(summary)
            if summary['usable']:
                candidates.append({'root': root, 'model': model, 'summary': summary, 'views': views})
                if min(summary['registration_ratio'], summary['added_registration_ratio']) >= video_geometry.GOOD_REGISTRATION_RATIO:
                    break
            if attempt or (matching['strategy'] == 'exhaustive' and not views['old_names']
                           and (task.get('materials') or not profile.get('sampling_fps'))):
                break
            task['details'].setdefault('warnings', []).append({
                'code': 'video_reconstruction_geometry_retry',
                'message': 'Incomplete camera registration. Retrying with more views or broader matching.',
            })
    except InterruptedError:
        return 'cancelled', None, None, None
    except CommandFailed as exc:
        if not candidates:
            return 'failed', None, exc.lines, {'attempts': attempts}

    if not candidates:
        return 'quality_failed', None, None, {'attempts': attempts, 'source': views['source']}
    chosen = max(candidates, key=lambda item: (item['summary']['added_registration_ratio'],
                                               item['summary']['registered_frames']))
    root, views = chosen['root'], chosen['views']
    if chosen.get('saved'):
        sparse = root / 'colmap' / 'sparse'
        if sparse.exists():
            os.replace(sparse, root / 'sparse-second')
        os.replace(chosen['saved'], sparse)
    task['_view_groups'] = views['old_groups'] + views['groups']
    task['_alpha_pixels'] = views['alpha_pixels']
    if parent:
        task['_fixed_alignment'] = parent['up_alignment'].get('rotation_matrix', np.eye(3).tolist())
        task['_parent_points'] = parent['point_count']
    if task.get('materials'):
        task['_thumbnail_source'] = str(root / 'images' / min(chosen['model']['image_names']))
    summary = {**chosen['summary'], 'attempts': attempts, 'source': views['source'], 'retried': len(attempts) > 1,
               'undistortion': {'applied': False, 'reason': 'native_radial'}}
    return 'ok', str(root), None, summary
