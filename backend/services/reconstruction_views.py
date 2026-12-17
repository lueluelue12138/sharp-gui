"""将单视频、多照片和混合输入转换成可追踪、按相机分组的训练视角。"""

import json
import os
import re
import shutil
from pathlib import Path

from PIL import Image, ImageOps

from backend.services import video_geometry

MAX_VIEWS = 2400


def _photo(item, folder, prefix, profile, alpha_pixels):
    """未调整的 JPEG 保持原码流；旋转、缩放和透明图片以无损 PNG 存储。"""
    source = Path(item['path'])
    try:
        with Image.open(source) as raw:
            exif = raw.getexif()
            lens = exif.get_ifd(34665) if 34665 in exif else {}
            camera = tuple(str(x or '') for x in (
                exif.get(271), exif.get(272), lens.get(42036), lens.get(37386), lens.get(41989),
            ))
            original = raw.format == 'JPEG' and raw.mode in ('RGB', 'L') and exif.get(274, 1) == 1
            if original and max(raw.size) <= profile['max_resolution']:
                name = prefix + '.jpg'
                shutil.copyfile(source, folder / name)
                return name, raw.size, camera
            photo = ImageOps.exif_transpose(raw)
            transparent = 'A' in photo.getbands() or 'transparency' in photo.info
            photo = photo.convert('RGBA' if transparent else 'RGB')
            if max(photo.size) > profile['max_resolution']:
                photo.thumbnail((profile['max_resolution'],) * 2, Image.Resampling.LANCZOS)
            name = prefix + '.png'
            if transparent:
                alpha = photo.getchannel('A')
                if alpha.getextrema()[0] < 255:
                    mask = alpha.point([0] * 128 + [255] * 128)
                    foreground = mask.histogram()[255]
                    if not foreground:
                        raise video_geometry.InvalidVideoError('A photo is entirely transparent.')
                    alpha_pixels[name] = foreground
                    masks = folder.parent / 'masks'
                    masks.mkdir(exist_ok=True)
                    mask.save(masks / (name + '.png'))
                else:
                    photo = photo.convert('RGB')
            photo.info.clear()
            photo.save(folder / name, compress_level=2)
            return name, photo.size, camera
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise video_geometry.InvalidVideoError('A selected photo could not be decoded.') from exc


def _natural_key(item):
    return [int(part) if part.isdigit() else part for part in re.split(r'(\d+)', item['name'].casefold())]


def _video(item, root, prefix, plan, execute):
    """抽帧序号与源帧编号一一对应，同一视频始终共享内参。"""
    frames = root / 'frames'
    frames.mkdir(exist_ok=True)
    if plan.get('selected_frame_indices'):
        (root / 'frame-selection.filter').write_text(video_geometry.extraction_filter(plan), encoding='utf-8')
    command = video_geometry.build_extract_command(item['path'], frames, plan)
    command[1:1] = ['-nostats', '-progress', 'pipe:1']
    if '-vsync' in command:
        command[command.index('-vsync') + 1] = '0'
    execute(command, 'video_extract_frames', 12)
    indices = plan.get('selected_frame_indices')
    names = []
    for index, frame in enumerate(sorted(frames.glob('frame_*.jpg'))):
        number = indices[index] if indices else index
        name = f'{prefix}_frame_{number:010d}.jpg'
        os.replace(frame, root / 'images' / name)
        names.append(name)
    if not names:
        raise video_geometry.InvalidVideoError('The video contained no usable frames.')
    return names


def prepare_views(task, root, profile, env, execute, cancelled, *, parent=None, denser=False, report=None):
    """不同镜头、焦距和工作尺寸各自估计内参，跨相机的照片仍一起检索。"""
    materials = task.get('materials') or [{'path': task['source_video_path'], 'kind': 'video'}]
    videos = [item for item in materials if item['kind'] == 'video']
    photos = [item for item in materials if item['kind'] == 'photo']
    old_groups = parent['groups'] if parent else []
    old_names = [name for group in old_groups for name in group['names']]
    alpha_pixels = dict(parent.get('alpha_pixels') or {}) if parent else {}
    video_meta = [video_geometry.probe_video(item['path'], env) for item in videos]
    if task['quality'] == 'extreme':
        # 不把手机原图再压到视频预设长边。按实际注册视角调整点数预算。
        edges = [max(item['width'], item['height']) for item in video_meta]
        for item in photos:
            with Image.open(item['path']) as photo:
                edges.append(max(photo.size))
        edges += [max(group['size']) for group in old_groups]
        profile['max_resolution'] = max(edges)
    plans = [video_geometry.frame_plan(meta, profile, rescue=denser) for meta in video_meta]
    if len(photos) + sum(plan['target_frames'] for plan in plans) > MAX_VIEWS:
        raise video_geometry.InvalidVideoError('Too many views in one reconstruction. Use fewer clips.')
    if len(old_names) + len(photos) + sum(plan['target_frames'] for plan in plans) > 10000:
        raise video_geometry.InvalidVideoError('This project has too many views.')
    groups, cameras = [], {}
    first_id = len(old_groups)
    planned = len(old_names) + len(photos) + sum(plan['target_frames'] for plan in plans)
    prepared = len(old_names)
    if report:
        source = video_meta[0] if len(videos) == 1 else {}
        report('views', planned_views=planned, prepared_views=prepared, new_views=planned - len(old_names),
               source_width=source.get('width'), source_height=source.get('height'),
               duration_seconds=source.get('duration_seconds'),
               sampling_fps=plans[0]['sampling_fps'] if len(plans) == 1 else None)
    for index, (item, plan) in enumerate(zip(videos, plans)):
        prefix = f's{first_id + index:04d}'
        names = _video(item, root, prefix, plan, execute)
        prepared += len(names)
        if report:
            report('views', prepared_views=prepared)
        size = (plan['working_width'], plan['working_height'])
        groups.append({'names': names, 'kind': 'video', 'size': size, 'sequential': True,
                       'original': item.get('original', False),
                       'exhaustive': profile.get('matching_method') == 'exhaustive'})
        cameras[(size, prefix)] = names
    order = task.get('image_order', 'auto')
    if photos:
        if order == 'sequential':
            photos.sort(key=_natural_key)
        prefix = f's{first_id + len(videos):04d}'
        names, largest_size = [], (0, 0)
        for index, item in enumerate(photos):
            if cancelled():
                raise InterruptedError
            name, size, camera = _photo(item, root / 'images', f'{prefix}_photo_{index:06d}', profile, alpha_pixels)
            if max(size) > max(largest_size):
                largest_size = size
            names.append(name)
            cameras.setdefault((size, camera), []).append(name)
            if report and ((index + 1) % 5 == 0 or index == len(photos) - 1):
                report('views', prepared_views=prepared + index + 1)
        groups.append({'names': names, 'kind': 'photo', 'size': largest_size,
                       'sequential': order == 'sequential', 'exhaustive': order == 'exhaustive'})
    (root / 'frame-plan.json').write_text(json.dumps(plans, indent=2), encoding='utf-8')
    return {
        'groups': groups, 'old_groups': old_groups, 'old_names': old_names, 'cameras': cameras,
        'alpha_pixels': alpha_pixels, 'plans': plans, 'source': video_meta[0] if len(materials) == 1 and videos
        else {'photos': len(photos), 'videos': len(videos), 'video_sources': video_meta},
    }
