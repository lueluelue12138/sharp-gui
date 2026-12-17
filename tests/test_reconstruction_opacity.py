"""同向移动拍摄的近镜可见度修正。"""

import math
import threading
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from plyfile import PlyData, PlyElement

from backend.services import reconstruction_opacity as opacity
from backend.services import reconstruction_progress
from backend.services import video_reconstruction as video


CAMERA = {'model': 2, 'params': (800., 480., 270., .005), 'width': 960, 'height': 540, 'fy': 800.}
VIEWER = {'position': [0, 0, 0], 'target': [0, 0, 5]}


def track(scale=1):
    angles = np.arange(64) * math.pi / 32
    return [(np.eye(3), -scale * np.array([np.cos(a), np.sin(a), 0])) for a in angles]


def scene(tmp_path, scale=1, size=100_000):
    source = tmp_path / 'raw.ply'
    names = ('x', 'y', 'z', 'opacity', 'scale_0', 'scale_1', 'scale_2', 'f_rest_0')
    v = np.zeros(size, dtype=[(name, '<f4') for name in names])
    v['z'] = 5
    v['opacity'] = 1
    v['f_rest_0'] = -.9
    for k in range(3):
        v[f'scale_{k}'] = math.log(.02 * scale)
    v['x'][:3] = 1
    v['z'][:3] = [.05, .2, .35]
    v['opacity'][:3] = -3
    # 第 4、5 个点一样大，但只有第 4 个点在所有相机的中央视野外。
    v['z'][3:5] = .6
    v['x'][3:5] = [1.7, 1.]
    v['opacity'][3:5] = -.5
    v['scale_0'][3:5] = math.log(.4 * scale)
    v['x'] *= scale
    v['z'] *= scale
    return source, v


def save(source, vertices):
    PlyData([PlyElement.describe(vertices, 'vertex')], byte_order='<').write(str(source))


@pytest.mark.parametrize('scale', [.2, 1., 10.])
def test_forward_export_is_scale_invariant_and_preserves_attributes(tmp_path, scale):
    source, v = scene(tmp_path, scale)
    save(source, v)
    original = source.read_bytes()
    target = tmp_path / 'out.ply'
    viewer = {**VIEWER, 'target': [0, 0, 5 * scale]}
    result = opacity.stabilize_forward_opacity(source, target, track(scale), viewer, CAMERA)
    assert result['adjusted'] == 3 and result['method'] == 'forward'
    assert source.read_bytes() == original
    data = PlyData.read(str(target))['vertex'].data
    assert data['opacity'][0] == data['opacity'][3] == -20
    assert 1 / (1 + math.exp(-data['opacity'][1])) == pytest.approx(.5 / (1 + math.exp(3)))
    assert data['opacity'][2] == -3 and data['opacity'][4] == -.5
    v['opacity'][:4] = data['opacity'][:4]
    np.testing.assert_array_equal(data, v)


def test_forward_export_rejects_uncertain_depth_foreground_and_budget_overflow(tmp_path):
    source, v = scene(tmp_path)
    target = tmp_path / 'out.ply'
    poses = track()
    for group in [poses[:24], poses[:1] * 64, [(np.eye(3), np.array([x, 0, 0])) for x in np.linspace(-2, 2, 64)]]:
        assert opacity._forward_track(group, VIEWER) is None
    assert opacity._forward_track(poses, {**VIEWER, 'target': [0, 0, 25]}) is None

    def reason(camera=CAMERA):
        result = opacity.stabilize_forward_opacity(source, target, poses, VIEWER, camera)
        assert not result['applied'] and not target.exists()
        return result['reason']

    assert reason({**CAMERA, 'model': 4, 'params': (800, 800, 480, 270, 0, 0, 0, 0)}) == 'unsupported_camera'
    save(source, v[:10])
    assert reason() == 'small_model'
    v['opacity'][0] = 1
    save(source, v)
    assert reason() == 'foreground_present'
    v[:201] = v[1].copy()
    save(source, v)
    assert reason() == 'too_many_candidates'
    v[:201] = v[-1].copy()
    save(source, v)
    assert reason() == 'no_outliers'


def test_forward_export_gate_and_archive_original(tmp_path, monkeypatch):
    source, v = scene(tmp_path)
    save(source, v)
    details = {'resource_profile': {'native_camera': True}, 'viewer_camera': VIEWER}
    task = dict(details=details, quality='extreme', _view_groups=[{'kind': 'video'}], mode='auto')
    dataset = {'model_dir': str(tmp_path), 'model_format': 'bin', 'camera_ids': [1] * 64}
    monkeypatch.setattr(video.brush_engine, 'inspect_colmap_models', lambda _: dataset)
    monkeypatch.setattr(video.brush_engine, '_read_colmap_poses', lambda *_: track())
    monkeypatch.setattr(video.brush_engine, 'read_cameras', lambda _: {1: CAMERA})
    for overrides in [{'retain_project': False}, {'mode': 'environment'}, {'mode': 'object'},
                      {'quality': 'high'}, {'parent_project_id': 'original'},
                      {'_view_groups': [{'kind': 'photo'}]}, {'_view_groups': [{'kind': 'video'}] * 2}]:
        assert video.stabilize_orbit_export({**task, **overrides}, tmp_path, tmp_path, source) == source
    dataset['camera_ids'][0] = 2
    assert video.stabilize_orbit_export(task, tmp_path, tmp_path, source) == source
    dataset['camera_ids'][0] = 1
    result = video.stabilize_orbit_export(task, tmp_path, tmp_path, source)
    assert result != source and task['_raw_orbit_ply'] == source
    assert details['orbit_opacity']['method'] == 'forward'
    np.testing.assert_array_equal(PlyData.read(str(source))['vertex'].data, v)


@pytest.mark.parametrize(('x', 'applied'), [(1., False), (1.12, False), (1.14, True)])
def test_near_strong_wide_splat_must_be_outside_expanded_frame(tmp_path, x, applied):
    source, v = scene(tmp_path)
    target = tmp_path / 'stable.ply'
    v['x'][0] = x
    v['z'][0] = .19
    v['scale_0'][0] = math.log(.2)
    v['opacity'][0] = -.1
    # 最近相机位于 x=1，取景框半宽为 .114，额外保护 10% 的边缘。
    save(source, v)
    result = opacity.stabilize_forward_opacity(source, target, track(), VIEWER, CAMERA)
    assert result['applied'] is applied
    if applied:
        assert PlyData.read(str(target))['vertex'].data['opacity'][0] == -20.
    else:
        assert result['reason'] == 'foreground_present' and not target.exists()


def test_outer_scattered_splats_do_not_disable_near_correction(tmp_path):
    source, v = scene(tmp_path)
    target = tmp_path / 'stable.ply'
    # 中央和外侧各一个较强的大点。仅允许衰减始终偏离画面中心的那个。
    v['x'][3:5] = [1.3, 1.]
    v['z'][3:5] = [.15, .32]

    def adjust():
        save(source, v)
        return opacity.stabilize_forward_opacity(source, target, track(), VIEWER, CAMERA)

    assert adjust()['applied']
    data = PlyData.read(str(target), mmap=False)['vertex'].data
    assert data['opacity'][0] == data['opacity'][3] == -20.
    assert data['opacity'][4] == v['opacity'][4]
    v['opacity'][3] = 2.
    assert adjust()['reason'] == 'foreground_present'
    v['opacity'][3] = -.5
    v[5] = v[3].copy()
    assert adjust()['reason'] == 'foreground_present'
    v[5] = v[10].copy()
    v['scale_0'][3] = math.log(.02)
    assert adjust()['reason'] == 'foreground_present'


@pytest.mark.parametrize('outcome', ['success', 'cancelled', 'oom', 'missing', 'invalid', 'existing', 'few'])
def test_refit_progress_and_fallback(tmp_path, monkeypatch, outcome):
    stable = tmp_path / 'stable.ply'
    stable.write_bytes(b'training seed')
    data = tmp_path / 'dataset'
    data.mkdir()
    initial = data / 'init.ply'
    if outcome == 'existing':
        initial.write_bytes(b'prior')
    stats = {'vertex_count': 200_000, 'sh_degree': 3}
    report = {'applied': True, 'method': 'forward', 'near_candidates': 1 if outcome == 'few' else 50}
    profile = {'engine': 'brush', 'max_num_iterations': 30_000, 'max_resolution': 3840, 'cache_mib': 3000}
    task = {'status': 'running', 'details': {
        'orbit_opacity': report, 'output_stats': stats, 'resource_profile': profile,
    }}
    manager = SimpleNamespace(task_lock=threading.Lock(), task_status={'job': task})
    reconstruction_progress.report(manager, 'job', 'export', iteration=30000, iterations=30000)
    monkeypatch.setattr(video.brush_engine, 'find_brush_executable', lambda: 'brush')
    monkeypatch.setattr(video.brush_engine, 'validate_brush_ply', lambda p: {
        **stats, 'vertex_count': 5 if outcome == 'invalid' else stats['vertex_count'],
    })

    def run(manager, task_id, command, **kwargs):
        assert outcome not in ('existing', 'few')
        assert initial.read_bytes() == stable.read_bytes()
        assert command[0] == 'brush' and Path(command[-1]) == data
        for flag, value in [('--max-resolution', '3840'), ('--max-splats', '200000'),
                            ('--total-train-iters', '800'), ('--min-scale-factor', '0'),
                            ('--max-scene-batch-cache-size', '3000MiB'), ('--mean-noise-weight', '0')]:
            assert command[command.index(flag) + 1] == value
        video.append_task_log(manager, task_id, 'Training progress: iteration=100 total=800 elapsed_secs=15')
        video.append_task_log(manager, task_id, 'Training progress: iteration=200 total=800 elapsed_secs=25')
        video.append_task_log(manager, task_id, 'Training progress: iteration=50 total=800 elapsed_secs=26')
        live = reconstruction_progress.public_snapshot(task)
        assert live['iteration'] == 30200 and live['iterations'] == 30800
        assert live['training_remaining_seconds'] == 60 and '_iteration_offset' not in live
        if outcome == 'cancelled':
            return None, [], True
        if outcome == 'oom':
            return 1, ['out of memory'], False
        if outcome != 'missing':
            (tmp_path / 'brush-refit' / 'final.ply').write_bytes(b'refit')
        return 0, [], False

    monkeypatch.setattr(video, 'run_command', run)
    args = manager, 'job', task, tmp_path, tmp_path, stable
    if outcome == 'cancelled':
        with pytest.raises(InterruptedError):
            video.refit_forward_export(*args)
        return
    result = video.refit_forward_export(*args)
    live = reconstruction_progress.public_snapshot(task)
    assert live['phase'] == 'export' and live['iteration'] == live['iterations']
    if outcome == 'success':
        assert Path(result).read_bytes() == b'refit' and report['refit_steps'] == 800
        assert live['iteration'] == 30800
    else:
        assert result == stable and live['iteration'] == 30000
        if outcome == 'existing':
            assert initial.read_bytes() == b'prior'
        elif outcome != 'few':
            assert report['refit_skipped']
    assert stable.read_bytes() == b'training seed'
