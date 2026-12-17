"""重建进度从真实工具输出提取，测试不要求本机安装引擎。"""

import json

from backend.services import reconstruction_progress as progress, video_reconstruction as video


def new_task(manager, key, status='processing'):
    task = {'id': key, 'kind': 'video_3dgs', 'filename': 'demo.ply', 'status': status,
            'created_at': len(manager.task_status), 'details': {'logs': [], 'warnings': []}}
    manager.task_status[key] = task
    return task


def test_live_counts_keep_private_paths_out_of_status(app, client):
    manager = app.config['TASK_MANAGER']
    task = new_task(manager, 'live')
    task['materials'] = [{'path': 'private-source-camera'}]
    task['details']['geometry'] = {'private': 'private-geometry'}
    progress.report(manager, 'live', 'views', prepared_views=15, new_views=270, planned_views=285)
    video.append_task_log(manager, 'live', 'frame=  32')
    assert progress.public_snapshot(task)['prepared_views'] == 47
    progress.report(manager, 'live', 'features', feature_views=32)
    video.append_task_log(manager, 'live', 'feature_extraction.cc:270] Processed file [65/238]')
    assert progress.public_snapshot(task)['feature_views'] == 97
    progress.report(manager, 'live', 'match', matching_pairs=2140)
    video.append_task_log(manager, 'live', 'pairing.cc:938] Processing block [2/4]')
    assert progress.public_snapshot(task)['matching_block'] == 2
    progress.report(manager, 'live', 'map', solver='caspar', prepared_views=285)
    video.append_task_log(manager, 'live', 'Registering image #31 (num_reg_frames=171)')
    video.append_task_log(manager, 'live', 'Retriangulation and Global bundle adjustment')
    status = progress.public_snapshot(task)
    assert status['adjusting'] and status['registered_views'] == 171
    progress.report(manager, 'live', 'train', iterations=30000, training_attempt=1, private='private-path')
    for step, elapsed in ((5, 1), (205, 11), (405, 21)):
        video.append_task_log(manager, 'live', f'Training progress: iteration={step} total=30000 '
                              f'elapsed_secs={elapsed}.000 lod=0 splats=1424539')
    video.append_task_log(manager, 'live', 'Training splats: stage=refine iteration=401 confirmed_splats=1450678 target_splats=1512345')
    video.append_task_log(manager, 'live', '$ private-command --image_path private-dir')
    video.append_task_log(manager, 'live', 'Training progress: iteration=100 total=999 elapsed_secs=22')
    snapshot = client.get('/api/tasks').json['tasks'][0]
    assert 'private' not in json.dumps(snapshot) and 'logs' not in snapshot['details']
    live = snapshot['details']['reconstruction']
    assert live['iteration'] == 405 and live['iterations'] == 30000
    assert live['splats'] == 1450678 and live['registered_views'] == 171
    assert live['training_remaining_seconds'] == 1480 and live['steps_per_second'] == 20
    assert not live['adjusting']
    progress.report(manager, 'live', 'train', training_attempt=2, iterations=30000)
    live = progress.public_snapshot(task)
    assert 'iteration' not in live and 'training_remaining_seconds' not in live and 'splats' not in live


def test_phase_clock_stops_and_accumulates_retries(app, monkeypatch):
    manager = app.config['TASK_MANAGER']
    task = new_task(manager, 'live')
    clock = [100.]
    monkeypatch.setattr(progress.time, 'monotonic', lambda: clock[0])
    progress.report(manager, 'live', 'prepare')
    clock[0] += 2
    progress.report(manager, 'live', 'map')
    clock[0] += 12
    progress.report(manager, 'live', 'match')
    clock[0] += 6
    progress.report(manager, 'live', 'map', attempt=2)
    clock[0] += 10
    video.update_task(manager, 'live', status='failed')
    clock[0] += 10
    status = progress.public_snapshot(task)
    assert status['elapsed_seconds'] == 30
    assert status['phase_seconds'] == {'prepare': 2, 'map': 22, 'match': 6}
    assert status['attempt'] == 2 and status['phase'] == 'map'
    assert status['quiet_seconds'] == 10


def test_pending_card_counts_preceding_work_and_finishes(app):
    manager = app.config['TASK_MANAGER']
    task = new_task(manager, 'live')
    new_task(manager, 'image', 'pending')['kind'] = 'image_sharp'
    new_task(manager, 'waiting', 'pending')
    progress.report(manager, 'live', 'spz')
    tasks, _ = manager.list_tasks()
    assert tasks[0]['jobs_ahead'] == 2
    video.update_task(manager, 'live', status='completed', progress=100)
    assert progress.public_snapshot(task)['phase'] == 'done'
    tasks, _ = manager.list_tasks()
    assert tasks[0]['jobs_ahead'] == 1
    assert 'jobs_ahead' not in tasks[1]


def test_long_reconstruction_retains_terminal_details(app):
    manager = app.config['TASK_MANAGER']
    for key in ('slow', 'retry', 'manual'):
        new_task(manager, key)['created_at'] = 1
        progress.report(manager, key, 'train', iterations=30000)
    video.update_task(manager, 'slow', status='completed')
    video.update_task(manager, 'retry', status='failed')
    assert manager.cancel_task('manual')[1] == 200
    finished = [task['_finished_at'] for task in manager.task_status.values()]
    assert manager._expire_tasks(min(finished) - manager.retention_seconds) == 0
    assert len(manager.list_tasks()[0]) == 3
    assert manager._expire_tasks(max(finished) + 1) == 3
