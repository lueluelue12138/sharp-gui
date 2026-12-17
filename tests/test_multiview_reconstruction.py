"""多视角与补拍的合成回归。不调用 GPU，不读取工作区外的媒体。"""

import hashlib
import io
import json
import sqlite3
import struct
from contextlib import closing
from pathlib import Path

import numpy as np
import pytest
from PIL import Image
from plyfile import PlyData, PlyElement

from backend.services import (
    brush_engine, model_gallery, multiview_geometry, photo_gallery, reconstruction_matching,
    reconstruction_projects, video_geometry, video_reconstruction,
)
from test_video_pipeline import write_gaussian_ply

ENDPOINT = '/api/video-reconstructions/materials'


def test_orbit_opacity_only_changes_oversized_splats_in_copy(tmp_path, monkeypatch):
    angles = np.arange(24) * np.pi / 12
    poses = []
    for angle in angles:
        x, z = np.sin(angle), np.cos(angle)
        rotation = np.array([[z, 0, -x], [0, 1, 0], [x, 0, z]])
        poses.append((rotation, np.array([0, 0, 2.])))
    camera = {'position': [0, 0, -2], 'target': [0, 0, 1]}
    source = tmp_path / 'raw.ply'
    names = ('x', 'y', 'z', 'scale_0', 'scale_1', 'scale_2', 'opacity', 'f_rest_0')
    vertices = np.zeros(100_000, dtype=[(name, '<f4') for name in names])
    vertices['opacity'] = 1.5
    vertices['f_rest_0'] = .65
    vertices['x'][0] = 100  # 远处小点不受影响
    vertices['scale_1'][1] = np.log(3)
    vertices['scale_2'][2] = np.log(1.9)
    PlyData([PlyElement.describe(vertices, 'vertex')], byte_order='<').write(str(source))
    original = source.read_bytes()
    details = {'resource_profile': {'native_camera': True}, 'viewer_camera': camera}
    task = dict(details=details, quality='extreme', _view_groups=[{}], mode='auto')
    monkeypatch.setattr(brush_engine, 'inspect_colmap_models', lambda _: {
        'model_dir': str(tmp_path), 'model_format': 'bin',
    })
    monkeypatch.setattr(brush_engine, '_read_colmap_poses', lambda *_: poses)
    for overrides in [{'mode': 'environment'}, {'mode': 'object'}, {'retain_project': False}, {'quality': 'high'}]:
        assert video_reconstruction.stabilize_orbit_export({**task, **overrides}, tmp_path, tmp_path, source) == source
    result = video_reconstruction.stabilize_orbit_export(task, tmp_path, tmp_path, source)
    assert source.read_bytes() == original and task['_raw_orbit_ply'] == source
    assert details['orbit_opacity']['candidates'] == 1
    vertices['opacity'][1] = -20
    np.testing.assert_array_equal(PlyData.read(result)['vertex'].data, vertices)
    skip = tmp_path / 'skip.ply'
    for group in [poses[:6], [poses[0]] * 12, [(r, -t) for r, t in poses]]:
        assert not brush_engine.stabilize_orbit_opacity(source, skip, group, camera)['applied']
    vertices['scale_0'][:300] = np.log(10)
    PlyData([PlyElement.describe(vertices, 'vertex')], byte_order='<').write(str(source))
    assert brush_engine.stabilize_orbit_opacity(source, skip, poses, camera)['reason'] == 'too_many_candidates'
    assert not skip.exists()
    vertices['scale_0'][10:300] = np.log(3)
    PlyData([PlyElement.describe(vertices, 'vertex')], byte_order='<').write(str(source))
    limited = brush_engine.stabilize_orbit_opacity(source, skip, poses, camera)
    assert limited['adjusted'] == 9 and limited['scale_limit'] == pytest.approx(4.)
    assert PlyData.read(str(skip))['vertex'].data['opacity'][10] == 1.5

    # 不按数组顺序截断。超预算的近镜候选全部保留，预算内只抑制能遮住镜头的点。
    vertices['x'][10:300] = 50
    vertices['x'][10:13] = 0
    vertices['y'][10] = 4.5
    vertices['z'][11] = 5.5
    vertices['opacity'][12] = -4
    PlyData([PlyElement.describe(vertices, 'vertex')], byte_order='<').write(str(source))
    near = brush_engine.stabilize_orbit_opacity(source, skip, poses, camera)
    assert near['adjusted'] == 10 and near['near_adjusted'] == 1
    assert near['near_scale_limit'] == pytest.approx(2.)
    vertices['opacity'][:11] = -20
    np.testing.assert_array_equal(PlyData.read(str(skip))['vertex'].data, vertices)


@pytest.mark.parametrize('outcome', ['ok', 'partial', 'unsupported', 'cancelled'])
def test_photo_global_mapper_requires_complete_solution(tmp_path, monkeypatch, outcome):
    names = [f's0001_photo_{i:06}.png' for i in range(32)]
    (tmp_path / 'colmap').mkdir()
    commands = []

    def execute(cmd, *unused):
        commands.append(cmd[1])
        if cmd[1] == 'global_mapper':
            if outcome == 'unsupported':
                raise multiview_geometry.CommandFailed([])
            if outcome == 'cancelled':
                raise InterruptedError
            sparse = Path(cmd[cmd.index('--output_path') + 1]) / '0'
            _write_sparse(sparse, names if outcome == 'ok' else names[:-1])
            # 保留真实相机与图像格式，仅模拟稀疏点数量。
        else:
            _write_sparse(tmp_path / 'colmap' / 'sparse' / '0', names)

    inspect = brush_engine.inspect_colmap_models
    monkeypatch.setattr(brush_engine, 'inspect_colmap_models', lambda path: {**inspect(path), 'sfm_points': 5000})
    monkeypatch.setattr(reconstruction_matching, 'mapper_options', lambda *args, **kwargs: (
        [], {'global_ba': 'ceres', 'verified_matches': 10000},
    ))
    args = (tmp_path, ['colmap', 'mapper'], '', len(names), {}, execute, lambda *args, **kwargs: None)
    if outcome == 'cancelled':
        with pytest.raises(InterruptedError):
            multiview_geometry._map(*args, global_photos=True)
        assert commands == ['global_mapper']
        return
    solver = multiview_geometry._map(*args, global_photos=True)
    assert (solver.get('mapper') == 'global') == (outcome == 'ok')
    assert commands == (['global_mapper'] if outcome == 'ok' else ['global_mapper', 'mapper'])
    assert inspect(tmp_path)['registered_images'] == len(names)


@pytest.mark.parametrize('alternative', [0, 8, 12])
def test_global_photo_retry_keeps_the_better_registration(tmp_path, alternative):
    names = [f's0001_photo_{i:06}.png' for i in range(12)]
    views = {'groups': [{'names': names, 'kind': 'photo'}], 'old_names': [], 'old_groups': [], 'plans': []}
    _write_sparse(tmp_path / 'colmap' / 'sparse' / '0', names[:9])
    model = brush_engine.inspect_colmap_models(tmp_path)
    summary = multiview_geometry._summary(views, model, None, {'strategy': 'exhaustive'}, {}, {})

    def execute(args, *unused):
        assert args[1] == 'global_mapper'
        if not alternative:
            raise multiview_geometry.CommandFailed([])
        _write_sparse(Path(args[args.index('--output_path') + 1]) / '0', names[:alternative])

    result, report = multiview_geometry._retry_photo_mapping(
        tmp_path, 'colmap', views, model, summary, {}, execute, lambda *args, **kwargs: None,
    )
    assert report['registered_frames'] == max(9, alternative)
    assert result['image_names'] == brush_engine.inspect_colmap_models(tmp_path)['image_names']
    assert bool(report.get('incremental_registered')) == (alternative == 12)
    for subset in [dict(views, old_names=names[:2]), dict(views, groups=[{'kind': 'video'}])]:
        assert multiview_geometry._retry_photo_mapping(
            tmp_path, 'colmap', subset, model, summary, {}, None, None,
        ) == (model, summary)


def photo(index, *, size=(64, 36), alpha=False, rotate=False):
    """制作不同的照片字节和相机方向。"""
    image = Image.new('RGBA' if alpha else 'RGB', size, (index, 33, 127, 255) if alpha else (index, 33, 127))
    if alpha:
        image.putpixel((0, 0), (0, 0, 0, 0))
    stream = io.BytesIO()
    exif = Image.Exif()
    if rotate:
        exif[274] = 6
    image.save(stream, 'PNG' if alpha else 'JPEG', exif=exif, quality=100)
    stream.seek(0)
    return stream, f'样片{index}.' + ('png' if alpha else 'jpg')


@pytest.fixture
def ready(monkeypatch):
    monkeypatch.setattr(video_reconstruction, 'check_dependencies', lambda: {
        'required': {'available': True, 'tools': []},
        'brush': {'available': True, 'tools': [{'name': 'brush', 'native_camera': True}]},
        'summary': {'available': True, 'brush_available': True},
    })
    monkeypatch.setattr(video_reconstruction, 'gpu_memory_mib', lambda: 12227)
    monkeypatch.setattr(brush_engine, 'find_brush_executable', lambda: 'brush-test')
    monkeypatch.setattr(video_geometry, 'colmap_option_names', lambda env: ('FeatureExtraction', 'FeatureMatching'))
    monkeypatch.setattr(multiview_geometry, '_mapper_help', lambda env:
                        'bd1fcf6 --Mapper.ba_global_backend --Mapper.fix_existing_frames --Mapper.constant_camera_list_path')


def enqueue(client, manager, files, **fields):
    response = client.post(ENDPOINT, data={'files': files, 'output_name': 'capture', **fields},
                           content_type='multipart/form-data')
    assert response.status_code == 200, response.json
    assert str(manager.paths.workspace_folder) not in response.get_data(as_text=True)
    assert not {'materials', 'parent_project_id', 'source_video_path', 'reconstruction_project_id'} & response.json['task'].keys()
    task = manager.task_status[response.json['task']['id']]
    assert task['kind'] == 'video_3dgs'
    return task


@pytest.mark.parametrize('values,code', [
    ({}, 400), ({'media_ids': '[1]'}, 400), ({'media_ids': '{"path":"/"}'}, 400),
    ({'media_ids': '["fake-id"]'}, 404), ({'image_order': 'fake'}, 400),
    ({'camera_relation': 'fake'}, 400), ({'parent_model_id': '../not-a-model'}, 400),
    ({'parent_model_id': 'not-a-model'}, 409), ({'quality': 'invalid'}, 400),
])
def test_rejects_bad_material_input_without_staging(client, workspace, values, code):
    data = values if not values or 'media_ids' in values else {'files': [photo(20), photo(50)], **values}
    response = client.post(ENDPOINT, data=data, content_type='multipart/form-data')
    assert response.status_code == code
    assert response.json['code'].startswith('video_reconstruction_')
    assert not list(workspace.rglob('material-*'))


@pytest.mark.parametrize('case', ['only-one', 'unsupported', 'invalid-image', 'duplicate'])
def test_one_view_bad_media_and_duplicates_leave_no_files(client, workspace, case, ready):
    files = [photo(20)]
    if case == 'unsupported':
        files.append((io.BytesIO(b'xyz'), 'via.ply'))
    if case == 'invalid-image':
        files.append((io.BytesIO(b'xyz'), 'a.png'))
    if case == 'duplicate':
        files.append(photo(20))
    response = client.post(ENDPOINT, data={'files': files}, content_type='multipart/form-data')
    assert response.status_code == 400
    assert not list(workspace.rglob('material-*'))
    assert not list(workspace.rglob('*.meta.json'))


def test_incompatible_engine_does_not_stage_materials(client, workspace, monkeypatch):
    monkeypatch.setattr(video_reconstruction, 'check_dependencies', lambda: {
        'required': {'available': True}, 'brush': {'available': True, 'tools': [{'name': 'brush'}]},
    })
    response = client.post(ENDPOINT, data={'files': [photo(10), photo(20)]})
    assert response.status_code == 409
    assert response.json['code'] == video_reconstruction.ERROR_BRUSH_UNAVAILABLE
    assert not list(workspace.rglob('material-*'))


def test_album_and_upload_queue_cancel_and_name_reservation(client, app, config_file, workspace, ready):
    album = workspace / 'album'
    album.mkdir()
    config = json.loads(config_file.read_text(encoding='utf-8'))
    config['photo_gallery_roots_by_workspace'] = {
        photo_gallery.normalize_workspace_key(str(workspace)): [
            {'id': 'album1', 'path': str(album), 'name': 'test', 'enabled': True},
        ],
    }
    config_file.write_text(json.dumps(config), encoding='utf-8')
    source = album / 'example.jpg'
    data = photo(80)[0].getvalue()
    source.write_bytes(data)
    manager = app.config['TASK_MANAGER']
    info = photo_gallery.photo_meta_from_path({'id': 'album1', 'path': str(album)}, str(source))
    photo_gallery.save_photo_index(manager.paths, {'photos': {info['id']: info}})
    first = enqueue(client, manager, [photo(20), photo(20)], media_ids=json.dumps([info['id'], info['id']]))
    second = enqueue(client, manager, [(io.BytesIO(b'fake-video'), '../../clip.mp4'), photo(23)])
    assert first['source_count'] == second['source_count'] == 2
    assert first['output_name'] == 'capture' and second['output_name'] == 'capture-2'
    assert first['quality'] == 'extreme'
    assert all(Path(item['path']).is_relative_to(workspace / '.video-reconstruction' / 'uploads')
               for item in first['materials'] + second['materials'])
    assert client.get('/files/workspace/outputs/capture.meta.json').status_code in (403, 404)
    for task in [first, second]:
        assert manager.cancel_task(task['id'])[1] == 200
    assert source.read_bytes() == data
    assert not list(workspace.rglob('material-*'))
    assert not list(workspace.rglob('*.meta.json'))


def _write_sparse(directory, names):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'cameras.bin').write_bytes(struct.pack('<QiiQQ4d', 1, 1, 2, 64, 36, 50., 32., 18., .012))
    with (directory / 'images.bin').open('wb') as writer:
        writer.write(struct.pack('<Q', len(names)))
        for i, name in enumerate(names, 1):
            writer.write(struct.pack('<i7di', i, 1., 0., 0., 0., i * .05, 0., 0., 1))
            writer.write(name.encode() + b'\0')
            writer.write(struct.pack('<Qddq', 1, 1., 2., 1))
    with (directory / 'points3D.bin').open('wb') as writer:
        writer.write(struct.pack('<QQ3d3BdQ', 1, 1, .5, .1, 4., 80, 90, 100, .1, len(names) + 3))
        for i in range(len(names)):
            writer.write(struct.pack('<II', i + 1, 0))
        # 同一相机、越界特征和不存在的相机均不能增大平均轨迹长度。
        writer.write(struct.pack('<IIIIII', 1, 0, 1, 10, 999, 0))


class GeometryStub:
    """仅替代外部可执行文件，真实执行队列、配对、坐标转换、快照和 SPZ。"""

    def __init__(self, *, exclude_new=False, shift=False):
        self.commands, self.training = [], []
        self.exclude_new = exclude_new
        self.shift = shift

    def __call__(self, manager, task_id, cmd, **kwargs):
        def arg(key):
            return cmd[cmd.index(key) + 1]

        self.commands.append(cmd)
        if cmd[0] == 'brush-test':
            dataset = Path(cmd[-1])
            init = dataset / 'init.ply'
            self.training.append(init.read_bytes() if init.is_file() else None)
            assert arg('--geometry-supervision') == 'off'
            assert arg('--max-scene-batch-cache-size').endswith('MiB')
            write_gaussian_ply(Path(arg('--export-path')) / 'final.ply', marker=len(self.training) * .1)
        elif cmd[1] == 'feature_extractor':
            with closing(sqlite3.connect(arg('--database_path'))) as db, db:
                db.executescript('''
                    CREATE TABLE IF NOT EXISTS keypoints (rows INTEGER);
                    CREATE TABLE IF NOT EXISTS two_view_geometries (rows INTEGER);
                    CREATE TABLE IF NOT EXISTS cameras (camera_id INTEGER PRIMARY KEY, params BLOB,
                        width INTEGER, height INTEGER, model INTEGER, prior_focal_length INTEGER);
                    INSERT OR IGNORE INTO cameras VALUES (1,NULL,64,36,2,0);
                    INSERT INTO keypoints VALUES (3000000);
                    INSERT INTO two_view_geometries VALUES (4000000);
                ''')
        elif cmd[1] == 'mapper':
            names = sorted(path.name for path in Path(arg('--image_path')).iterdir())
            if self.exclude_new:
                names = [name for name in names if name.startswith('s0000_')]
            sparse = Path(arg('--output_path')) / '0'
            _write_sparse(sparse, names)
            if self.shift:
                with (sparse / 'images.bin').open('r+b') as file:
                    file.seek(44)
                    file.write(struct.pack('<d', 0.8))
        return 0, [], False


def run(manager, task, monkeypatch, stub):
    monkeypatch.setattr(video_reconstruction, 'run_command', stub)
    video_reconstruction.run_video_reconstruction_task(manager, task['id'], task)


def initial_model(client, app, monkeypatch):
    manager = app.config['TASK_MANAGER']
    task = enqueue(client, manager, [photo(10), photo(20), photo(30)])
    stub = GeometryStub()
    run(manager, task, monkeypatch, stub)
    assert task['status'] == 'completed', task.get('error')
    assert stub.training == [None]
    assert not any(cmd[1] == 'image_undistorter' for cmd in stub.commands)
    profile = task['details']['resource_profile']
    assert profile['valid_observations'] == 3
    assert profile['effective_pixels'] == 3 * 64 * 36
    assert profile['brush_max_splats'] == round((2462476 * .063362106 * 64 * 36) ** .5 * .4)
    assert task['details']['geometry']['solver']['global_ba'] == 'caspar'
    assert Path(task['spz_path']).is_file()
    return manager, task


def test_archive_failure_restores_original_ply_and_statistics(client, app, ready, monkeypatch):
    original = {}

    def stabilize(task, train_dir, export_dir, raw):
        original['data'] = Path(raw).read_bytes()
        task['_raw_orbit_ply'] = raw
        task['details']['orbit_opacity'] = {'applied': True, 'refit_steps': 800}
        copy = Path(export_dir) / 'stable.ply'
        write_gaussian_ply(copy, marker=.5)
        # 额外的合法头部注释令副本与主训练的字节数不同。
        copy.write_bytes(copy.read_bytes().replace(b'end_header', b'comment stable\nend_header', 1))
        return str(copy)

    def fail(*args):
        raise OSError('disk full')

    monkeypatch.setattr(video_reconstruction, 'stabilize_orbit_export', stabilize)
    monkeypatch.setattr(reconstruction_projects, 'save_project', fail)
    _, task = initial_model(client, app, monkeypatch)
    assert Path(task['output_path']).read_bytes() == original['data']
    assert task['details']['output_stats']['file_size'] == len(original['data'])
    assert task['details']['orbit_opacity'] == {'applied': False, 'reason': 'archive_unavailable'}


def test_incremental_camera_and_ply_reuse_survives_deletion_of_original(client, app, ready, monkeypatch, workspace):
    manager, source = initial_model(client, app, monkeypatch)
    original = Path(source['output_path']).read_bytes()
    project = workspace / '.video-reconstruction' / 'projects' / source['reconstruction_project_id']
    db_hash = hashlib.sha256((project / 'database.db').read_bytes()).digest()
    assert not list((workspace / '.video-reconstruction' / 'jobs').iterdir())
    detail = client.get('/api/model-assets/capture')
    assert detail.status_code == 200 and detail.json['reshoot_kind'] == 'incremental'
    phases = detail.json['generation']['phase_durations']
    assert set(phases) >= {'features', 'match', 'map', 'train', 'export', 'project', 'spz'}
    assert 'reconstruction_project_id' not in detail.get_data(as_text=True)
    assert not detail.json['source_video_url']
    assert detail.json['source_media_type'] == 'multiview'
    assert detail.json['viewer_orientation'] == 'y-front'
    assert client.get('/files/workspace/.video-reconstruction/projects/' + project.name + '/manifest.json').status_code in (403, 404)
    duplicate = client.post(ENDPOINT, data={'files': [photo(10)], 'parent_model_id': 'capture'})
    assert duplicate.status_code == 400
    child = enqueue(client, manager, [photo(10), photo(80)], parent_model_id='capture', camera_relation='same')
    assert len(child['materials']) == 1
    stub = GeometryStub()
    run(manager, child, monkeypatch, stub)
    assert child['status'] == 'completed', child.get('error')
    assert stub.training == [original]
    assert child['source_count'] == 4
    assert child['details']['geometry']['added_registered'] == 1
    assert child['details']['geometry']['previous_registered'] == 3
    assert child['details']['up_alignment']['method'] == 'parent'
    mapper = next(cmd for cmd in stub.commands if cmd[1] == 'mapper')
    assert '--Mapper.fix_existing_frames' in mapper and '--Mapper.constant_camera_list_path' in mapper
    assert '--ImageReader.existing_camera_id' in next(cmd for cmd in stub.commands if cmd[1] == 'feature_extractor')
    assert Path(source['output_path']).read_bytes() == original
    assert hashlib.sha256((project / 'database.db').read_bytes()).digest() == db_hash
    assert not reconstruction_projects.delete_project(manager.paths, 'other', source)
    model_gallery.delete_gallery_item(manager.paths, 'capture')
    assert not project.exists()
    assert Path(child['output_path']).is_file()
    grandchild = enqueue(client, manager, [photo(10), photo(80), photo(100)], parent_model_id='capture-2')
    assert len(grandchild['materials']) == 1
    run(manager, grandchild, monkeypatch, GeometryStub())
    assert grandchild['status'] == 'completed'
    assert grandchild['source_count'] == 5


@pytest.mark.parametrize('case', ['disconnected', 'moved', 'changed-ply', 'tampered-file', 'unsafe-name'])
def test_failure_cannot_publish_a_copy_or_modify_original(client, app, ready, monkeypatch, workspace, case):
    manager, source = initial_model(client, app, monkeypatch)
    task = enqueue(client, manager, [photo(90)], parent_model_id='capture')
    project = workspace / '.video-reconstruction' / 'projects' / source['reconstruction_project_id']
    if case == 'changed-ply':
        ply = Path(source['output_path'])
        ply.write_bytes(ply.read_bytes()[:-1] + b'\0')
    if case == 'tampered-file':
        (project / 'database.db').write_bytes(b'changed')
    if case == 'unsafe-name':
        file = project / 'manifest.json'
        meta = json.loads(file.read_text(encoding='utf-8'))
        meta['groups'][0]['names'][0] = '../outside.jpg'
        file.write_text(json.dumps(meta), encoding='utf-8')
    original = Path(source['output_path']).read_bytes()
    stub = GeometryStub(exclude_new=case == 'disconnected', shift=case == 'moved')
    run(manager, task, monkeypatch, stub)
    assert task['status'] == 'failed'
    assert task['error_code'] == ('video_reconstruction_geometry_insufficient' if case == 'disconnected'
                                  else 'video_reconstruction_project_unavailable')
    assert not stub.training
    assert not Path(task['output_path']).exists()
    assert not list(workspace.rglob('material-*'))
    assert project.exists() and Path(source['output_path']).read_bytes() == original


def test_mixed_camera_grouping_alpha_and_opt_out(client, app, ready, monkeypatch, workspace):
    manager = app.config['TASK_MANAGER']
    task = enqueue(client, manager, [photo(30, rotate=True), photo(40, alpha=True), photo(50)], retain_project='false')
    stub = GeometryStub()
    run(manager, task, monkeypatch, stub)
    assert task['status'] == 'completed'
    commands = [cmd for cmd in stub.commands if cmd[1] == 'feature_extractor']
    assert len(commands) == 2
    assert any('--ImageReader.mask_path' in cmd for cmd in commands)
    assert task['details']['resource_profile']['effective_pixels'] == 3 * 64 * 36 - 1
    assert not (workspace / '.video-reconstruction' / 'projects').exists()
    assert client.get('/api/model-assets/capture').json['reshoot_kind'] is None


def test_large_scene_retrieval_is_bounded_reproducible_and_cancellable(tmp_path):
    names = [f'view{i:04d}.jpg' for i in range(260)]
    (tmp_path / 'colmap').mkdir()
    with closing(sqlite3.connect(tmp_path / 'colmap' / 'database.db')) as db, db:
        db.executescript('CREATE TABLE images (image_id INTEGER, name TEXT); '
                         'CREATE TABLE descriptors (image_id INTEGER, cols INTEGER, data BLOB);')
        for i, name in enumerate(names):
            db.execute('INSERT INTO images VALUES (?, ?)', (i, name))
            descriptor = np.random.default_rng(i % 111).integers(0, 256, (45, 128), dtype=np.uint8).tobytes()
            db.execute('INSERT INTO descriptors VALUES (?, 128, ?)', (i, descriptor))
    groups = [{'names': names[160:], 'sequential': False}]
    def match():
        return reconstruction_matching.write_pairs(tmp_path, groups, old_names=names[:160])
    result = match()
    assert result['strategy'] == 'sift-vlad'
    assert result['candidate_pairs'] < 10000
    pairs = (tmp_path / 'nonlocal-pairs.txt').read_text().splitlines()
    assert all(pair.split(' ')[1] >= names[160] for pair in pairs)
    assert f'{names[49]} {names[160]}' in pairs
    assert match() == result
    assert (tmp_path / 'nonlocal-pairs.txt').read_text().splitlines() == pairs
    with pytest.raises(InterruptedError):
        reconstruction_matching.write_pairs(tmp_path, groups, old_names=names[:160], cancelled=lambda: True)
