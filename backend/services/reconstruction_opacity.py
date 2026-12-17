"""近镜遮挡诊断。只在有充分移动视差的同向拍摄中估算相机附近的空域。"""

import math
import mmap
import shutil
from pathlib import Path


def write_opacity_copy(source, destination, vertices, indices, opacity):
    """仅修改副本中指定的不透明度参数，不重排顶点或重新编码球谐。"""
    import numpy as np

    if not isinstance(vertices, np.memmap):
        raise ValueError('Expected a memory-mapped Brush export')
    if Path(source).resolve() == Path(destination).resolve():
        raise ValueError('Expected a separate export path')
    shutil.copyfile(source, destination)
    with open(destination, 'r+b') as stream, mmap.mmap(stream.fileno(), 0) as data:
        output = np.ndarray(vertices.shape, vertices.dtype, buffer=data, offset=vertices.offset)
        output['opacity'][indices] = opacity
        del output
        data.flush()


def _forward_track(poses, viewer_camera):
    """拒绝相机基本不动、直线移动、转头和相机分布无法给出可靠尺度的情况。"""
    import numpy as np

    if len(poses) < 48:
        return None
    centers = np.stack([-rotation.T @ translation for rotation, translation in poses])
    center = np.median(centers, axis=0)
    offsets = centers - center
    radius = float(np.median(np.linalg.norm(offsets, axis=1)))
    depth = float(np.linalg.norm(np.subtract(viewer_camera['target'], viewer_camera['position'])))
    if not (math.isfinite(radius) and 3 * radius < depth <= 10 * radius):
        return None
    directions = np.stack([rotation[2] for rotation, _ in poses])
    forward = directions.mean(axis=0)
    length = np.linalg.norm(forward)
    if not (length >= .93 and np.min(directions @ forward) > .7):
        return None
    if np.max(np.linalg.norm(offsets, axis=1)) > 5 * radius:
        return None
    spread = np.linalg.svd(offsets / radius, compute_uv=False)
    if spread[1] < .2 * spread[0]:
        return None
    return centers, center, radius, forward / length


def _outside_views(xyz, poses, camera, fraction):
    """检查高斯中心是否始终在取景框指定比例以外，比例大于 1 时保护画面边缘。"""
    import numpy as np

    fx, fy = camera['params'][0], camera['fy']
    half_width = .5 * fraction * camera['width'] / fx
    half_height = .5 * fraction * camera['height'] / fy
    outside = np.ones(len(xyz), dtype=bool)
    for rotation, translation in poses:
        x, y, z = (xyz @ rotation.T + translation).T
        outside &= (z <= 0) | (abs(x) >= half_width * z) | (abs(y) >= half_height * z)
    return outside


def stabilize_forward_opacity(source, destination, poses, viewer_camera, camera):
    """沿实拍轨迹抑制近镜弱点和偏离所有画面中心的大高斯，保护有实体前景的场景。"""
    import numpy as np
    from plyfile import PlyData
    from scipy.spatial import cKDTree

    track = _forward_track(poses, viewer_camera)
    if track is None:
        return {'applied': False, 'reason': 'uncertain_extent'}
    centers, center, radius, axis = track
    start = 1 if camera['model'] in (0, 2, 3) else 2
    cx, cy, *distortion = camera['params'][start:]
    if (camera['model'] not in (0, 1, 2, 3) or abs(cx / camera['width'] - .5) > .01
            or abs(cy / camera['height'] - .5) > .01 or any(abs(k) > .1 for k in distortion)):
        return {'applied': False, 'reason': 'unsupported_camera'}

    vertices = PlyData.read(str(source), mmap='r')['vertex'].data
    if len(vertices) < 100_000:
        return {'applied': False, 'reason': 'small_model'}
    xyz = np.column_stack([vertices[k] for k in 'xyz'])
    sigma = np.exp(np.maximum.reduce([vertices[f'scale_{j}'] for j in range(3)]))
    distance = cKDTree(centers).query(xyz, distance_upper_bound=4 * radius)[0]
    near = distance < .24 * radius
    budget = len(vertices) // 500
    # 真实近景优先保留。紧凑、高覆盖或成群的强点都可能是实体。
    strong = (distance < .5 * radius) & (vertices['opacity'] > math.log(.2 / .8))
    opaque = vertices['opacity'] >= math.log(.7 / .3)
    if (np.any(strong & ((sigma <= .05 * radius) | opaque))
            or np.count_nonzero(strong) > budget // 100):
        return {'applied': False, 'reason': 'foreground_present'}
    # 单个巨大的偏轴高斯也可能贴着相机。只放行中心从未进入过任何训练
    # 画面的大点，保护弱畸变及取景框边缘，避免仅因半径阈值误判整段视频。
    close_strong = strong & near
    if close_strong.any() and not _outside_views(xyz[close_strong], poses, camera, 1.1).all():
        return {'applied': False, 'reason': 'foreground_present'}
    # 大点若从未进入任何相机中央，但其投影尾部扫过相机，容易形成半透明遮挡。
    wide = np.flatnonzero((sigma > .05 * radius) & (distance < 4 * sigma)
                          & ((xyz - center) @ axis < 1.2 * radius)
                          & ~opaque)
    if np.count_nonzero(near) > budget or len(wide) > 4 * budget:
        return {'applied': False, 'reason': 'too_many_candidates'}
    wide = wide[_outside_views(xyz[wide], poses, camera, .75)]
    indices = np.union1d(np.flatnonzero(near), wide)
    if not len(indices) or len(indices) > budget:
        return {'applied': False, 'reason': 'too_many_candidates' if len(indices) else 'no_outliers'}

    keep = np.clip((distance[indices] / radius - .16) / .08, 0., 1.)
    keep[np.searchsorted(indices, wide)] = 0.
    opacity = vertices['opacity'][indices]
    alpha = keep / (1. + np.exp(-np.clip(opacity, -20., 20.)))
    adjusted = np.maximum(-20., np.log(np.maximum(alpha, 1.e-10) / (1. - alpha)))
    write_opacity_copy(source, destination, vertices, indices, np.minimum(opacity, adjusted))
    return {'applied': True, 'method': 'forward', 'adjusted': len(indices),
            'near_candidates': int(near.sum()), 'peripheral_candidates': len(wide)}
