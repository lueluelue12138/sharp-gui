"""采集重建工具确认的进度，仅公开计数、耗时和固定枚举，不向浏览器转发日志。"""

import math
import re
import time

from backend.services import brush_engine

_PHASES = (
    'prepare', 'restore', 'views', 'features', 'retrieve', 'match', 'map', 'dataset',
    'train', 'export', 'project', 'spz', 'done',
)
_NUMBERS = (
    'attempt', 'training_attempt', 'source_width', 'source_height', 'duration_seconds',
    'sampling_fps', 'planned_views', 'prepared_views', 'feature_views', 'new_views',
    'matching_pairs', 'matching_block', 'matching_blocks', 'registered_views',
    'registered_new', 'camera_count', 'sfm_points', 'training_width', 'iterations',
    'iteration', 'splats', 'max_splats', 'steps_per_second', 'training_remaining_seconds',
)
_COUNT = re.compile(r'(Processed file|Processing block) \[(\d+)/(\d+)\]')
_REGISTER = re.compile(r'\bnum_reg_frames=(\d+)\b')
_FRAME = re.compile(r'^frame=\s*(\d+)')
_SPLATS = re.compile(r'\b(?:confirmed_)?splats=(\d+)\b')
_TOOL_TIME = re.compile(r'\belapsed_secs=(\d+(?:\.\d+)?)')
_TERMINAL = frozenset(('completed', 'cancelled', 'failed'))


def _advance(live, phase, now):
    """阶段计时用单调时钟，重试或多个相机组的相同阶段累计时间。"""
    previous = live.get('phase')
    if previous == phase:
        return
    durations = live.setdefault('durations', {})
    if previous:
        durations[previous] = durations.get(previous, 0) + max(0, now - live['since'])
    live.update(phase=phase, since=now, last=now, adjusting=False)


def report(manager, task_id, phase=None, **values):
    """由几何、训练和发布过程记录阶段边界及实际产物信息。"""
    with manager.task_lock:
        task = manager.task_status.get(task_id)
        if not task or task.get('status') in _TERMINAL:
            return
        now = time.monotonic()
        live = task.setdefault('_reconstruction_live', {'start': task.get('_generation_started_monotonic', now)})
        if phase:
            _advance(live, phase, now)
        if phase == 'train' and 'training_attempt' in values:
            for key in ('iteration', 'splats', 'steps_per_second', 'training_remaining_seconds',
                        '_sample', '_iteration_offset'):
                live.pop(key, None)
        if phase == 'train' and '_iteration_offset' in values:
            for key in ('steps_per_second', 'training_remaining_seconds', '_sample'):
                live.pop(key, None)
        if phase == 'features':
            live['_feature_offset'] = values.get('feature_views', 0)
        if phase == 'views':
            live['_view_offset'] = values.get('prepared_views', 0)
        if phase == 'match':
            live.pop('matching_block', None)
            live.pop('matching_blocks', None)
        if phase == 'map':
            live.pop('registered_views', None)
        live.update(values)
        live['last'] = now


def finish(task):
    """在任务锁内冻结终态的时钟。失败、取消保留最后执行阶段。"""
    task.setdefault('_finished_at', time.time())
    live = task.get('_reconstruction_live')
    if not live or 'end' in live:
        return
    live['end'] = time.monotonic()
    if task.get('status') == 'completed':
        _advance(live, 'done', live['end'])


def _speed(live, line, iteration):
    """训练速度按引擎的间隔时间平滑，预估只包含剩余训练，不含导出。"""
    match = _TOOL_TIME.search(line)
    if not match:
        return
    elapsed = float(match[1])
    previous = live.get('_sample')
    if not previous:
        live['_sample'] = (elapsed, iteration)
        return
    seconds, steps = elapsed - previous[0], iteration - previous[1]
    if seconds < 1 or steps <= 0:
        return
    live['_sample'] = (elapsed, iteration)
    speed = steps / seconds
    weight = min(1., seconds / 24)
    speed = live.get('steps_per_second', speed) * (1 - weight) + speed * weight
    if speed > 0 and math.isfinite(speed):
        live['steps_per_second'] = speed
        if elapsed >= 12 and iteration >= 100:
            live['training_remaining_seconds'] = round((live['iterations'] - iteration) / speed)


def observe(task, line):
    """调用方持有任务锁。进度仅从已知机器输出解析，忽略命令参数和异常行。"""
    live = task.get('_reconstruction_live')
    if not live or 'end' in live or task.get('status') in _TERMINAL or line.startswith('$ '):
        return
    phase = live.get('phase')
    live['last'] = time.monotonic()
    if phase == 'views' and (match := _FRAME.match(line)):
        live['prepared_views'] = live.get('_view_offset', 0) + int(match[1])
    elif phase in ('features', 'match') and (match := _COUNT.search(line)):
        current, total = int(match[2]), int(match[3])
        if current > total or not total:
            return
        if match[1] == 'Processed file':
            done = live.get('_feature_offset', 0) + current
            live['feature_views'] = done
            task['progress'] = 23 + int(7 * min(1, done / max(1, live.get('new_views', total))))
        else:
            live.update(matching_block=current, matching_blocks=total)
            # COLMAP 在开始处理块时输出编号，此时前面的块才已完成。
            task['progress'] = 34 + int(7 * (current - 1) / total)
    elif phase == 'map':
        if match := _REGISTER.search(line):
            registered = int(match[1])
            live.update(registered_views=registered, adjusting=False)
            if live.get('prepared_views'):
                task['progress'] = 42 + int(10 * min(1, registered / live['prepared_views']))
        elif 'Global bundle adjustment' in line or 'bundle_adjustment_caspar.cc' in line:
            live['adjusting'] = True
    elif phase == 'train':
        total = live.get('iterations', 0)
        offset = live.get('_iteration_offset', 0)
        parsed = brush_engine.parse_brush_progress(line, total - offset)
        if (parsed and total == offset + parsed['total_steps']
                and live.get('iteration', 0) <= offset + parsed['step'] <= total):
            live['iteration'] = offset + parsed['step']
            _speed(live, line, live['iteration'])
            if 'splat_count' in parsed:
                live['splats'] = parsed['splat_count']
        if match := _SPLATS.search(line):
            live['splats'] = int(match[1])


def public_snapshot(task):
    """每次轮询输出轻量快照，严格过滤路径、内部命令、帧清单与用户元数据。"""
    live = task.get('_reconstruction_live')
    if not live or live.get('phase') not in _PHASES:
        return None
    now = live.get('end', time.monotonic())
    current = live['phase']
    durations = {k: round(v, 2) for k, v in live['durations'].items() if k in _PHASES}
    if current != 'done':
        durations[current] = round(durations.get(current, 0) + max(0, now - live['since']), 2)
    result = {
        'phase': current, 'elapsed_seconds': round(max(0, now - live['start']), 2),
        'quiet_seconds': round(max(0, now - live['last']), 2), 'phase_seconds': durations,
        'adjusting': bool(live.get('adjusting')),
    }
    for key in _NUMBERS:
        value = live.get(key)
        if type(value) in (float, int) and 0 <= value <= 1e14 and math.isfinite(value):
            result[key] = round(value, 2)
    if live.get('solver') in ('caspar', 'ceres', 'ceres-fallback'):
        result['solver'] = live['solver']
    if live.get('initialization') in ('parent', 'joint_rebuild', 'sfm'):
        result['initialization'] = live['initialization']
    if current != 'train' or task.get('status') in _TERMINAL:
        result.pop('training_remaining_seconds', None)
    return result
