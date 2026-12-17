"""用同一个渲染器评测留出的新视角。仅供本机基准使用，无需在应用或便携包中安装 LPIPS。"""

import argparse
import json
import math
from pathlib import Path

import numpy as np
import torch
from PIL import Image
from plyfile import PlyData
from torch.nn import functional as F


def read_splats(path, device):
    """加载标准 3DGS PLY，按通道还原球谐系数，不作裁剪、调色或几何修正。"""
    vertices = PlyData.read(str(path))['vertex'].data

    def fields(names):
        values = np.stack([vertices[name] for name in names], axis=-1)
        return torch.as_tensor(values.astype(np.float32, copy=False), device=device)

    means = fields(('x', 'y', 'z'))
    quats = F.normalize(fields(f'rot_{i}' for i in range(4)), dim=1)
    scales = fields(f'scale_{i}' for i in range(3)).exp()
    opacity = fields(['opacity']).sigmoid().flatten()
    dc = fields(f'f_dc_{i}' for i in range(3)).unsqueeze(1)
    extra = sum(field.startswith('f_rest_') for field in vertices.dtype.names)
    degree = math.isqrt(1 + extra // 3) - 1
    if extra != 3 * ((degree + 1) ** 2 - 1) or not len(means):
        raise ValueError('Invalid spherical harmonics or empty model')
    if extra:
        rest = fields(f'f_rest_{i}' for i in range(extra)).reshape(len(means), 3, -1)
        dc = torch.cat((dc, rest.transpose(1, 2)), dim=1)
    return dict(means=means, quats=quats, scales=scales, opacities=opacity, colors=dc, sh_degree=degree)


def undistorted_grid(camera, width, height, radial, device):
    """在原始像素中心求逆向径向畸变，向外扩展渲染边界，防止黑边污染指标。"""
    fx, fy = camera[0][0], camera[1][1]
    cx, cy = camera[0][2], camera[1][2]
    x = (torch.arange(width, device=device, dtype=torch.float32)[None, :] + .5 - cx) / fx
    y = (torch.arange(height, device=device, dtype=torch.float32)[:, None] + .5 - cy) / fy
    rd2 = x.square() + y.square()
    k1, k2 = (list(radial) + [0., 0.])[:2]
    factor = 1.
    for _ in range(10):
        r2 = rd2 * factor * factor
        factor = 1. / (1. + r2 * (k1 + k2 * r2))
    px = x * factor * fx + cx
    py = y * factor * fy + cy
    margin = math.ceil(max(0, -px.min().item(), -py.min().item(),
                           px.max().item() - width, py.max().item() - height)) + 2
    if margin > max(width, height) / 2 or not torch.isfinite(factor).all():
        raise ValueError('Invalid radial distortion')
    gx = 2 * (px + margin) / (width + 2 * margin) - 1
    gy = 2 * (py + margin) / (height + 2 * margin) - 1
    return torch.stack((gx, gy), -1).unsqueeze(0), margin


def render(splats, view, device):
    """在指定的 COLMAP 世界到相机变换下，以参考图片的分辨率渲染。"""
    from gsplat import rasterization

    w, h = view['width'], view['height']
    intrinsic = torch.tensor(view['K'], dtype=torch.float32, device=device)
    extrinsic = torch.tensor(view['view'], dtype=torch.float32, device=device)
    grid, margin = None, 0
    if any(view.get('radial', ())):
        grid, margin = undistorted_grid(view['K'], w, h, view['radial'], device)
        intrinsic[:2, 2] += margin
    pixels, _, _ = rasterization(
        **splats, viewmats=extrinsic[None], Ks=intrinsic[None], width=w + 2 * margin,
        height=h + 2 * margin, packed=True, eps2d=.3, radius_clip=0., rasterize_mode='classic',
    )
    prediction = pixels.permute(0, 3, 1, 2)
    if grid is not None:
        prediction = F.grid_sample(prediction, grid, mode='bicubic', align_corners=False)
    return prediction.clamp(0., 1.)


def ssim(prediction, target):
    """RGB 三通道分别计算 11×11 高斯窗 SSIM，不对边缘进行填充。"""
    x = torch.arange(-5, 6, dtype=prediction.dtype, device=prediction.device)
    kernel = torch.exp(-.5 * (x / 1.5).square())
    kernel = (kernel / kernel.sum()).view(1, 1, 1, 11)

    def mean(value):
        data = value.reshape(-1, 1, *value.shape[-2:])
        return F.conv2d(F.conv2d(data, kernel), kernel.transpose(2, 3))

    a, b = mean(prediction), mean(target)
    var_a = (mean(prediction.square()) - a.square()).clamp_min(0.)
    var_b = (mean(target.square()) - b.square()).clamp_min(0.)
    covariance = mean(prediction * target) - a * b
    luminance = (2 * a * b + .01 ** 2) / (a.square() + b.square() + .01 ** 2)
    contrast = (2 * covariance + .03 ** 2) / (var_a + var_b + .03 ** 2)
    return (luminance * contrast).mean()


def score(prediction, reference, perceptual):
    """在同一 sRGB 范围和原始分辨率评测，不针对评测图微调相机、曝光或白平衡。"""
    with Image.open(reference) as im:
        ref = torch.from_numpy(np.array(im.convert('RGB'), copy=True)).permute(2, 0, 1)[None]
    target = ref.to(device=prediction.device, dtype=prediction.dtype) / 255.
    if target.shape != prediction.shape:
        raise ValueError('Image sizes must match')
    psnr = -10 * torch.log10(F.mse_loss(prediction, target).clamp_min(1.e-12))
    metrics = {'psnr': psnr.item(), 'ssim': ssim(prediction, target).item()}
    if perceptual is not None:
        metrics['lpips'] = perceptual(2 * prediction - 1, 2 * target - 1).item()
    if not all(math.isfinite(value) for value in metrics.values()):
        raise ValueError('Non-finite quality metric')
    return metrics


@torch.inference_mode()
def evaluate(manifest, output_dir, *, save_png=True, lpips=True, training=False, limit=None):
    """保存每个视角及平均值，单独隔离训练视角诊断，缺失样本时直接报错。"""
    data = json.loads(manifest.read_text(encoding='utf-8'))
    views = list(data['training'].values()) if training else data['views']
    views = views[:limit]
    if not views or len({v['file'] for v in views}) != len(views):
        raise ValueError('An empty or duplicate test set cannot be scored')
    device = torch.device('cuda')
    torch.backends.cudnn.allow_tf32 = False
    torch.backends.cuda.matmul.allow_tf32 = False
    splats = read_splats(data['ply'], device)
    perceptual = None
    if lpips:
        from lpips import LPIPS
        perceptual = LPIPS(net='alex', version='0.1', verbose=False).eval().to(device)
    output_dir.mkdir(exist_ok=True, parents=True)
    rows = []
    for index, view in enumerate(views):
        prediction = render(splats, view, device)
        metrics = score(prediction, view['file'], perceptual)
        rows.append({'file': Path(view['file']).name, **metrics})
        print(index + 1, '/', len(views), rows[-1], flush=True)
        if save_png:
            pixels = (prediction[0].permute(1, 2, 0) * 255).round().byte().cpu().numpy()
            Image.fromarray(pixels).save(output_dir / f'{index:03d}.png', compress_level=1)
        del prediction
    report = {
        'name': data['name'], 'scene': data['scene'], 'training': training,
        'count': len(rows), 'points': len(splats['means']), 'degree': splats['sh_degree'],
        'alignment': data.get('stats'), 'views': rows,
        'mean': {k: float(np.mean([row[k] for row in rows])) for k in metrics},
    }
    (output_dir / 'scores.json').write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding='utf-8')
    print('Average', report['mean'], flush=True)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--skip-png', action='store_true')
    parser.add_argument('--skip-lpips', action='store_true')
    parser.add_argument('--training', action='store_true', help='仅用于诊断训练相机')
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    folder = 'training' if args.training else 'renders'
    if args.limit:
        folder += f'-first-{args.limit}'
    evaluate(args.manifest, args.output or args.manifest.parent / folder, save_png=not args.skip_png,
             lpips=not args.skip_lpips, training=args.training, limit=args.limit)


if __name__ == '__main__':
    main()
