"""接收同一场景的照片和视频。浏览器只能提交文件、图库 ID 或生成模型 ID。"""

import hashlib
import json
import os
import re
import shutil
import uuid
from pathlib import Path

from PIL import Image

from backend.services import model_gallery, photo_gallery, reconstruction_projects, video_reconstruction

MAX_MATERIALS = 1200
MAX_TOTAL_BYTES = 10 * 1024 ** 3
MAX_IMAGE_BYTES = 128 * 1024 ** 2
MAX_VIDEO_BYTES = 4 * 1024 ** 3
MAX_IMAGE_PIXELS = 64_000_000
MAX_VIDEOS = 16


class InvalidMaterials(ValueError):
    """可返回给客户端的受控错误，不携带路径。"""

    def __init__(self, message, field='files', status=400, code='video_reconstruction_invalid_materials'):
        super().__init__(message)
        self.payload = {'code': code, 'field': field, 'error': message}
        self.status = status


def _check_photo(path):
    try:
        with Image.open(path, formats=('JPEG', 'PNG', 'WEBP')) as image:
            if (image.width * image.height > MAX_IMAGE_PIXELS or max(image.size) > 16384
                    or min(image.size) < 16 or getattr(image, 'is_animated', False)):
                raise InvalidMaterials('Use still images up to 64 megapixels.')
            image.verify()
    except InvalidMaterials:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise InvalidMaterials('Unable to read one of the selected images.') from exc


def _store(reader, name, folder, items, fingerprints, *, original=False):
    extension = Path(name).suffix.lower()
    if extension in photo_gallery.ALLOWED_IMAGE_EXTENSIONS:
        kind, limit = 'photo', MAX_IMAGE_BYTES
    elif extension in photo_gallery.ALLOWED_VIDEO_EXTENSIONS:
        kind, limit = 'video', MAX_VIDEO_BYTES
        if sum(item['kind'] == 'video' for item in items) >= MAX_VIDEOS:
            raise InvalidMaterials('Too many videos in one project.')
    else:
        raise InvalidMaterials('Unsupported photo or video format.')
    remaining = MAX_TOTAL_BYTES - sum(item['size'] for item in items)
    target = folder / f'material-{len(items):04d}{extension}'
    digest = hashlib.sha256()
    size = 0
    with target.open('xb') as writer:
        while data := reader.read(1024 * 1024):
            size += len(data)
            if size > min(limit, remaining):
                raise InvalidMaterials('Material size limit exceeded.', status=413)
            digest.update(data)
            writer.write(data)
    if not size:
        raise InvalidMaterials('An empty file cannot be used for reconstruction.')
    fingerprint = digest.hexdigest()
    if fingerprint in fingerprints:
        target.unlink()
        return
    fingerprints.add(fingerprint)
    if kind == 'photo':
        _check_photo(target)
    items.append({'path': str(target), 'kind': kind, 'size': size, 'original': original,
                  'name': str(name).replace('\\', '/').rsplit('/', 1)[-1][:200]})


def _album_source(paths, media_id):
    result = photo_gallery.resolve_media_path(paths, media_id, allow_stale=True)
    if not result:
        raise InvalidMaterials('A selected album item is unavailable.', 'media_ids', 404,
                               video_reconstruction.ERROR_SOURCE_UNAVAILABLE)
    return result[1]


def _parent(paths, model_id):
    if not model_id:
        return None, None
    if model_gallery.normalize_model_item_id(model_id) != model_id:
        raise InvalidMaterials('Invalid source model.', 'parent_model_id')
    metadata = model_gallery.read_model_metadata(paths, model_id)
    kind = reconstruction_projects.reshoot_kind(paths, model_id, metadata)
    if kind == 'incremental':
        return metadata['reconstruction_project_id'], None
    if kind == 'rebuild':
        source = model_gallery.resolve_gallery_source_video(paths, model_id)
        if source:
            return None, source['path']
    raise InvalidMaterials('Original reconstruction data is unavailable.', 'parent_model_id', 409,
                           'video_reconstruction_project_unavailable')


def cleanup_materials(paths, task):
    """只移除本任务接收的临时输入，不跟随客户端给出的路径。"""
    token = task.get('_material_upload_id')
    if not token or not re.fullmatch('[0-9a-f]{32}', token):
        return
    folder = Path(model_gallery.get_video_uploads_folder(paths)).resolve() / token
    if folder.resolve() == folder and folder.is_dir():
        shutil.rmtree(folder, ignore_errors=True)


def _prepare(paths, form, files, options, folder):
    try:
        media_ids = json.loads(form.get('media_ids') or '[]')
    except (ValueError, TypeError) as exc:
        raise InvalidMaterials('Invalid album selection.', 'media_ids') from exc
    if (not isinstance(media_ids, list)
            or any(not isinstance(key, str) or not 0 < len(key) <= 512 for key in media_ids)):
        raise InvalidMaterials('Invalid album selection.', 'media_ids')
    if not 1 <= len(files) + len(media_ids) <= MAX_MATERIALS:
        raise InvalidMaterials('Choose up to 1200 photos or videos.')
    parent_id = form.get('parent_model_id') or None
    if parent_id and (not isinstance(parent_id, str) or len(parent_id) > 240):
        raise InvalidMaterials('Invalid source model.', 'parent_model_id')
    order = form.get('image_order', 'auto')
    relation = form.get('camera_relation', 'auto')
    if order not in ('auto', 'sequential', 'exhaustive'):
        raise InvalidMaterials('Invalid image order.', 'image_order')
    if relation not in ('auto', 'same', 'different'):
        raise InvalidMaterials('Invalid camera relation.', 'camera_relation')
    parent_project, old_video = _parent(paths, parent_id)
    album_sources = [_album_source(paths, key) for key in dict.fromkeys(media_ids)]
    dependencies = video_reconstruction.check_dependencies()
    if dependencies.get('summary', {}).get('checking'):
        raise InvalidMaterials('Checking reconstruction dependencies.', 'dependencies', 409,
                               video_reconstruction.ERROR_DEPENDENCIES_CHECKING)
    engine, error = video_reconstruction.resolve_engine_strategy(options['engine'], dependencies)
    if error or not video_reconstruction.has_native_camera_support(dependencies):
        raise InvalidMaterials('Install the current OOOBrush and COLMAP runtime.', 'dependencies', 409,
                               error or video_reconstruction.ERROR_BRUSH_UNAVAILABLE)
    items, fingerprints = [], set()
    if parent_project:
        try:
            fingerprints = reconstruction_projects.source_fingerprints(paths, parent_id, parent_project)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise InvalidMaterials('Original reconstruction data is unavailable.', 'parent_model_id', 409,
                                   'video_reconstruction_project_unavailable') from exc
    folder.mkdir(parents=True, exist_ok=False)
    if old_video:
        with open(old_video, 'rb') as reader:
            _store(reader, old_video, folder, items, fingerprints, original=True)
    for source in album_sources:
        with open(source, 'rb') as reader:
            _store(reader, source, folder, items, fingerprints)
    for file in files:
        if not file or not file.filename:
            raise InvalidMaterials('Missing filename.')
        _store(file.stream, file.filename, folder, items, fingerprints)
    additions = [item for item in items if not item['original']]
    if not additions or (not parent_id and len(items) < 2 and items[0]['kind'] == 'photo'):
        raise InvalidMaterials('Choose different viewpoints of the same scene.')
    photo_count = sum(item['kind'] == 'photo' for item in items)
    if order == 'exhaustive' and photo_count > 450:
        raise InvalidMaterials('Exhaustive matching is limited to 450 photos.', 'image_order')
    first_name = additions[0]['name']
    fallback = f'{parent_id}-reshoot' if parent_id else f'{os.path.splitext(first_name)[0]}-3d'
    task = {
        **options, 'kind': video_reconstruction.TASK_KIND_VIDEO_3DGS,
        'source_media_type': 'multiview', 'source_name': first_name,
        'source_count': len(items), 'materials': items, 'resolved_engine': engine,
        '_source_fingerprints': sorted(fingerprints),
        'image_order': order, 'camera_relation': relation, '_material_upload_id': folder.name,
        'parent_model_id': parent_id, 'parent_project_id': parent_project,
        'details': {'warnings': [], 'logs': [], 'dependencies': dependencies},
    }
    video_reconstruction.reserve_output(paths, task, fallback)
    return task


def build_task(paths, form, files):
    """先校验再入队，失败时回收这个请求已写入的文件。"""
    options, error, status = video_reconstruction.validate_reconstruction_options(dict(form))
    if error:
        return None, error, status
    folder = Path(model_gallery.get_video_uploads_folder(paths)) / uuid.uuid4().hex
    try:
        task = _prepare(paths, form, files, options, folder)
        return task, None, 200
    except InvalidMaterials as exc:
        error, status = exc.payload, exc.status
    except OSError:
        error, status = {'code': video_reconstruction.ERROR_SOURCE_UNAVAILABLE,
                         'error': 'Could not read or stage the input files.'}, 409
    except Exception:
        cleanup_materials(paths, {'_material_upload_id': folder.name})
        raise
    cleanup_materials(paths, {'_material_upload_id': folder.name})
    return None, error, status
