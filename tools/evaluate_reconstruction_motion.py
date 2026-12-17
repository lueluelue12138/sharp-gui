"""连续视角诊断。输入两边相机已对齐的轨迹，按相同分辨率、焦距和顺序渲染 PLY。"""

import argparse
import json
from collections import deque
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from torch.nn import functional as F

from tools.evaluate_reconstruction import read_splats


def camera_rays(view, device):
    """为像素中心构造针孔射线，轨迹采用无畸变居中内参。"""
    width, height = view['width'], view['height']
    k = torch.tensor(view['K'], device=device, dtype=torch.float32)
    half = k.new_tensor([width / 2, height / 2])
    if not torch.allclose(k[:2, 2], half) or any(view.get('radial', [])) or not (k.diag() > 0).all():
        raise ValueError('Expected centered pinhole intrinsics')
    y, x = torch.meshgrid(torch.arange(height, device=device), torch.arange(width, device=device), indexing='ij')
    rays = torch.stack(((x + .5 - half[0]) / k[0, 0], (y + .5 - half[1]) / k[1, 1], torch.ones_like(x)), -1)
    return rays, k.diag()[:2] / half


def reproject(current, neighbor, rays, focal):
    """从当前预期深度反投影，排除越界、低覆盖和前后深度不一致的采样。"""
    _, depth, _, pose = current
    rgb, other_depth, alpha, other_pose = neighbor
    transform = other_pose @ torch.linalg.inv(pose)
    xyz = (rays * depth[..., None]) @ transform[:3, :3].T + transform[:3, 3]
    z = xyz[..., 2]
    uv = xyz[..., :2] / z[..., None].clamp_min(.01) * focal
    channels = torch.cat((rgb, other_depth[..., None], alpha[..., None]), -1)
    sample = F.grid_sample(channels.permute(2, 0, 1)[None], uv[None], align_corners=False)[0].permute(1, 2, 0)
    valid = ((z > .01) & (sample[..., 4] > .97) & (torch.abs(sample[..., 3] - z) < .025 * z)
             & (uv.abs().amax(2) < .995))
    return sample[..., :3], valid


def residual_fields(previous, current, following, rays, focal):
    """保留逐像素残差和可见性，便于不同模型使用同一组比较像素。"""
    rgb, _, alpha, _ = current
    left, left_ok = reproject(current, previous, rays, focal)
    right, right_ok = reproject(current, following, rays, focal)
    valid = left_ok & right_ok & (alpha > .97)
    residual = (rgb - (left + right) * .5).abs().mean(2) * 255
    luma = (rgb * rgb.new_tensor([.2126, .7152, .0722])).sum(-1)
    window = luma[None, None]
    gradient = F.max_pool2d(window, 3, 1, 1) + F.max_pool2d(-window, 3, 1, 1)
    edge = gradient[0, 0] > .15
    return residual, valid, edge, luma, left_ok & right_ok


def masked_mean(field, mask, factor=1.):
    count = mask.sum()
    return float(field.masked_fill(~mask, 0).sum() / count) * factor if count else None


def frame_metrics(previous, current, following, rays, focal):
    """按双向可见区域比较相邻帧，深度分歧包含正常遮挡，不能解释成缺陷占比。"""
    residual, valid, edge, luma, visible = residual_fields(previous, current, following, rays, focal)
    alpha = current[2]
    core = (rays[..., 0].abs() < .8 / focal[0]) & (rays[..., 1].abs() < .8 / focal[1])

    return {
        'temporal': masked_mean(residual, valid), 'edge': masked_mean(residual, valid & edge),
        'strong': masked_mean(residual > 12, valid, 100), 'valid': 100 * float(valid.float().mean()),
        'coverage_loss': masked_mean(alpha < .9, core, 100), 'depth_disagree': masked_mean(~visible, core, 100),
        'lum': masked_mean(luma, core, 255),
    }


def shared_metrics(reference, candidate):
    """画面内仅比较双方都可靠的像素，分别检查共有边缘以及任意一方检出的边缘。"""
    a, valid_a, edge_a = reference[:3]
    b, valid_b, edge_b = candidate[:3]
    valid = valid_a & valid_b
    regions = {'valid': valid, 'edge': valid & edge_a & edge_b, 'either_edge': valid & (edge_a | edge_b)}
    row = {}
    for key, mask in regions.items():
        row[key + '_pct'] = float(mask.float().mean()) * 100
        row[key + '_ref'] = masked_mean(a, mask)
        row[key + '_candidate'] = masked_mean(b, mask)
    return row


def summarize(rows):
    """记录每个指标的有效样本数和峰值位置，空遮罩不能计为零误差。"""
    summary = {}
    for key in sorted(set().union(*(row.keys() for row in rows)) - {'frame'}):
        pairs = [(row['frame'], row[key]) for row in rows if row.get(key) is not None]
        if pairs:
            frames, data = zip(*pairs)
            summary[key] = {
                'count': len(data), 'mean': float(np.mean(data)), 'median': float(np.median(data)),
                'p95': float(np.quantile(data, .95)), 'max': max(data), 'peak_frame': frames[int(np.argmax(data))],
            }
    return summary


def render_frame(splats, view, first, k):
    from gsplat import rasterization

    width, height = first['width'] * 2, first['height'] * 2
    if any(view.get(key) != first.get(key) for key in ('width', 'height', 'K', 'radial')):
        raise ValueError('The intrinsics must remain fixed throughout the trajectory')
    pose = torch.tensor(view['view'], device=k.device, dtype=torch.float32)
    kwargs = dict(viewmats=pose[None], Ks=k[None], width=width, height=height, packed=True)
    raw, alpha, _ = rasterization(**splats, **kwargs, render_mode='RGB+ED')
    packed = F.avg_pool2d(torch.cat((raw, alpha), -1).permute(0, 3, 1, 2), 2)[0].permute(1, 2, 0)
    rgb = packed[..., :3].clamp(0, 1)
    return (rgb, packed[..., 3], packed[..., 4], pose), raw, alpha, kwargs


@torch.inference_mode()
def evaluate_pair(reference_ply, views, candidate_ply, candidate_views, output):
    """同步渲染两条对齐的轨迹，每个模型仅保留连续三帧用于双向重投影。"""
    if len(views) < 3 or len(views) != len(candidate_views):
        raise ValueError('Need equal track lengths of at least three frames')
    device = torch.device('cuda')
    first = views[0]
    rays, focal = camera_rays(first, device)
    k = torch.tensor(first['K'], device=device, dtype=torch.float32)
    k[:2] *= 2
    models = [read_splats(path, device) for path in (reference_ply, candidate_ply)]
    buffers = [deque(maxlen=3), deque(maxlen=3)]
    rows = []
    for i, pair in enumerate(zip(views, candidate_views)):
        for model, buffer, view in zip(models, buffers, pair):
            buffer.append(render_frame(model, view, first, k)[0])
        if i >= 2:
            fields = [residual_fields(*buffer, rays, focal) for buffer in buffers]
            rows.append({'frame': i - 1, **shared_metrics(*fields)})
    report = {'reference': str(reference_ply), 'candidate': str(candidate_ply),
              'n': len(views), 'rows': rows, 'metrics': summarize(rows)}
    output.mkdir(parents=True, exist_ok=True)
    (output / 'shared.json').write_text(json.dumps(report, indent=2, allow_nan=False), encoding='utf-8')
    return report


@torch.inference_mode()
def evaluate(ply, views, output, *, near_probe=None, save_png=False):
    """2 倍超采样后按帧比较，任何近裁面探测只用于诊断，不参与主画面与评分。"""
    from gsplat import rasterization

    if len(views) < 3 or (near_probe is not None and near_probe <= .01):
        raise ValueError('Need at least three views and a positive probe distance above the near plane')
    output.mkdir(parents=True, exist_ok=True)
    device = torch.device('cuda')
    splats = read_splats(ply, device)
    first = views[0]
    rays, focal = camera_rays(first, device)
    k = torch.tensor(first['K'], device=device, dtype=torch.float32)
    k[:2] *= 2
    width, height = first['width'] * 2, first['height'] * 2
    buffer = deque(maxlen=3)
    rows, layers = [], []
    for i, view in enumerate(views):
        frame, raw, alpha, kwargs = render_frame(splats, view, first, k)
        buffer.append(frame)
        if len(buffer) == 3:
            rows.append({'frame': i - 1, **frame_metrics(*buffer, rays, focal)})
        if save_png:
            Image.fromarray((frame[0] * 255).round().byte().cpu().numpy()).save(output / f'{i:04}.png', compress_level=1)
        if near_probe:
            clipped, _, _ = rasterization(**splats, **kwargs, near_plane=near_probe)
            crop = np.s_[0, height // 10:height - height // 10, width // 10:width - width // 10, :3]
            delta = (raw[crop].clamp(0, 1) - clipped[crop].clamp(0, 1)).abs().mean(-1) * 255
            layers.append({'frame': i, 'near_delta': float(delta.mean()),
                           'near_pct': float((delta > 8).float().mean() * 100),
                           'hole': float((alpha[crop] < .5).float().mean() * 100)})
    for i in range(1, len(rows) - 1):
        rows[i]['lum_jump'] = abs(rows[i]['lum'] - (rows[i - 1]['lum'] + rows[i + 1]['lum']) / 2)
    report = {'n': len(views), 'rows': rows, 'metrics': summarize(rows),
              'near_probe': near_probe, 'layers': layers, 'layer_metrics': summarize(layers)}
    (output / 'temporal.json').write_text(json.dumps(report, indent=2, allow_nan=False), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('ply', type=Path)
    parser.add_argument('track', type=Path, help='同一轨迹在各模型坐标系内的逐帧 K、view、width 和 height')
    parser.add_argument('key', help='轨迹文件中对应当前模型的相机数组名')
    parser.add_argument('output', type=Path)
    parser.add_argument('--near-probe', type=float, help='按坐标系比例换算的近裁面探测距离')
    parser.add_argument('--save-png', action='store_true')
    parser.add_argument('--compare-ply', type=Path, help='在共同可见区域评测的第二个模型')
    parser.add_argument('--compare-key', help='第二个模型对应的轨迹键')
    args = parser.parse_args()
    track = json.loads(args.track.read_text(encoding='utf-8'))
    views = track[args.key]
    if args.compare_ply or args.compare_key:
        if not (args.compare_ply and args.compare_key) or args.save_png or args.near_probe is not None:
            parser.error('Use --compare-ply and --compare-key together, without --save-png or --near-probe')
        print(evaluate_pair(args.ply, views, args.compare_ply, track[args.compare_key], args.output)['metrics'])
        return
    report = evaluate(args.ply, views, args.output, near_probe=args.near_probe, save_png=args.save_png)
    print(report['metrics'], report['layer_metrics'])


if __name__ == '__main__':
    main()
