import datetime
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
import zipfile
from copy import deepcopy
from urllib.parse import quote

from PIL import Image

from backend.services import model_gallery
from backend.services.model_orientation import (
    VIEWER_ORIENTATION_DEFAULT,
    VIEWER_ORIENTATION_UNKNOWN,
    VIEWER_ORIENTATION_Y_FRONT,
    normalize_source_media_type,
    normalize_viewer_orientation,
    normalize_viewer_camera,
    normalize_viewer_transform,
    resolve_viewer_orientation,
)
from backend.services.static_files import get_relative_files_path, is_real_path_inside, to_url_path

# 资产索引是单一 JSON 文件的 read-modify-write，局域网多设备可能并发导入/编辑，
# 用进程级可重入锁串行化写路径，避免相互覆盖导致记录丢失。
_INDEX_LOCK = threading.RLock()
_DOWNLOAD_LOCK = threading.Lock()
INDEX_VERSION = 6

# 导入资产在索引中的稳定身份字段，编辑封面/资料时需要原样保留。
IMPORTED_IDENTITY_KEYS = ("model_path", "format", "original_name", "imported_at", "created_at")
# 除身份字段外还需要保留的用户编辑字段（封面刷新/上传时不应清空资料）。
IMPORTED_PROFILE_KEYS = IMPORTED_IDENTITY_KEYS + ("display_name", "tags", "note")


def carry_imported_record_fields(existing, record, keys):
    """把已存在导入记录中的指定字段回填到新记录，避免写操作丢失身份或资料。"""
    for key in keys:
        if key in existing:
            record[key] = existing[key]
    return record

SUPPORTED_MODEL_EXTENSIONS = {
    ".ply": "ply",
    ".spz": "spz",
    ".splat": "splat",
    ".rad": "rad",
}
SUPPORTED_MODEL_FORMATS = tuple(sorted(set(SUPPORTED_MODEL_EXTENSIONS.values())))
VIEWER_FORMAT_PRIORITY = ("spz", "ply", "splat", "rad")
SOURCE_ALL = "all"
SOURCE_GENERATED = "generated"
SOURCE_IMPORTED = "imported"
SOURCE_VIDEO = "video"
THUMBNAIL_MANUAL = "manual"
THUMBNAIL_SYSTEM = "system"
THUMBNAIL_MISSING = "missing"
THUMBNAIL_PENDING = "pending"
DEFAULT_BATCH_SIZE = 24
MAX_BATCH_SIZE = 96
MAX_IMPORT_FILES = 64
MAX_IMPORT_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_IMPORT_BATCH_BYTES = 10 * 1024 * 1024 * 1024
MAX_IMPORT_REQUEST_BYTES = MAX_IMPORT_BATCH_BYTES + 64 * 1024 * 1024
MAX_COVER_BYTES = 10 * 1024 * 1024
MAX_COVER_REQUEST_BYTES = MAX_COVER_BYTES + 1024 * 1024
MAX_COVER_PIXELS = 40_000_000
MAX_BATCH_OPERATION_ASSETS = 200
MODEL_ASSET_DOWNLOAD_MAX_AGE_SECONDS = 24 * 60 * 60
MODEL_ASSET_DOWNLOAD_DISK_RESERVE_BYTES = 256 * 1024 * 1024
PLY_HEADER_MAX_BYTES = 512 * 1024
SPLAT_BYTES_PER_POINT = 32
ALLOWED_COVER_EXTENSIONS = {
    ".jpg": "jpg",
    ".jpeg": "jpg",
    ".png": "png",
    ".webp": "webp",
}


class ModelAssetServiceError(RuntimeError):
    """可安全映射到模型资产 API 的稳定服务错误。"""

    def __init__(self, message, code, status_code=500):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class ModelAssetIndexError(ModelAssetServiceError):
    """资产索引不可安全读取或写入。"""


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def file_timestamp(path):
    return datetime.datetime.fromtimestamp(
        os.path.getmtime(path),
        tz=datetime.timezone.utc,
    ).isoformat()


def normalize_format(value):
    fmt = str(value or "").strip().lower().lstrip(".")
    return fmt if fmt in SUPPORTED_MODEL_FORMATS else None


def format_for_path(path):
    return SUPPORTED_MODEL_EXTENSIONS.get(os.path.splitext(path)[1].lower())


def safe_asset_filename(asset_id):
    value = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(asset_id or "")).strip(".-")
    return value or f"asset-{uuid.uuid4().hex[:10]}"


def normalize_upload_filename(filename):
    """Return the user-visible basename without trusting client path segments."""
    return str(filename or "").replace("\\", "/").rsplit("/", 1)[-1].strip()


def empty_asset_index():
    return {"version": INDEX_VERSION, "assets": {}}


def validate_asset_index(data):
    if not isinstance(data, dict):
        raise ModelAssetIndexError(
            "Model asset index schema is invalid",
            "model_asset_index_schema_invalid",
        )

    assets = data.get("assets")
    if not isinstance(assets, dict) or any(
        not isinstance(asset_id, str) or not isinstance(record, dict)
        for asset_id, record in assets.items()
    ):
        raise ModelAssetIndexError(
            "Model asset index assets are invalid",
            "model_asset_index_schema_invalid",
        )

    catalog = data.get("catalog")
    if catalog is not None:
        items = catalog.get("items") if isinstance(catalog, dict) else None
        if not isinstance(items, dict) or any(
            not isinstance(asset_id, str) or not isinstance(asset, dict)
            for asset_id, asset in items.items()
        ):
            raise ModelAssetIndexError(
                "Model asset catalog schema is invalid",
                "model_asset_index_schema_invalid",
            )

    normalized = dict(data)
    defaults = data.get('source_defaults', {})
    if not isinstance(defaults, dict) or any(
        not isinstance(key, str) or not isinstance(value, str) for key, value in defaults.items()
    ):
        raise ModelAssetIndexError('Model source defaults are invalid', 'model_asset_index_schema_invalid')
    if data.get("version") != INDEX_VERSION:
        # Catalog v5 includes editor capability from the actual source header. Preserve user
        # records, but rebuild stale summaries once instead of serving entries
        # that silently drop the new contract on ordinary warm reads.
        normalized.pop("catalog", None)
    normalized["version"] = INDEX_VERSION
    normalized["assets"] = assets
    return normalized


def read_asset_index(paths):
    try:
        with open(paths.model_asset_index_file, "r", encoding="utf-8") as file:
            data = json.load(file)
    except FileNotFoundError:
        return empty_asset_index()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ModelAssetIndexError(
            "Model asset index is corrupt",
            "model_asset_index_corrupt",
        ) from exc
    except OSError as exc:
        raise ModelAssetIndexError(
            "Model asset index cannot be read",
            "model_asset_index_unavailable",
        ) from exc

    return validate_asset_index(data)


def write_asset_index(paths, data):
    os.makedirs(os.path.dirname(paths.model_asset_index_file), exist_ok=True)
    validated = validate_asset_index(data)
    payload = {
        "version": INDEX_VERSION,
        "updated_at": utc_now_iso(),
        "assets": validated["assets"],
        "source_defaults": validated.get('source_defaults', {}),
    }
    if "catalog" in validated:
        payload["catalog"] = validated["catalog"]
    temp_path = f"{paths.model_asset_index_file}.tmp-{uuid.uuid4().hex[:8]}"
    try:
        with open(temp_path, "w", encoding="utf-8") as file:
            json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, paths.model_asset_index_file)
    except OSError as exc:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise ModelAssetIndexError(
            "Model asset index cannot be written",
            "model_asset_index_write_failed",
        ) from exc
    return paths.model_asset_index_file


def is_controlled_root(paths, root):
    """受控根的真实路径必须仍位于当前 workspace 的真实路径内。"""
    return is_real_path_inside(root, paths.workspace_folder)


def is_controlled_path(paths, path, root):
    return bool(
        is_controlled_root(paths, root)
        and is_real_path_inside(path, root)
        and is_real_path_inside(path, paths.workspace_folder)
    )


def require_controlled_root(paths, root, code="model_asset_path_invalid"):
    if not is_controlled_root(paths, root):
        raise ModelAssetServiceError(
            "Model asset storage root is outside the workspace",
            code,
            409,
        )


def workspace_relative_path(paths, path):
    real_path = os.path.realpath(os.path.abspath(path))
    if not is_real_path_inside(real_path, paths.workspace_folder):
        raise ValueError("Path is outside workspace")
    return to_url_path(os.path.relpath(real_path, paths.workspace_folder))


def resolve_workspace_relative_path(paths, relative_path):
    if not isinstance(relative_path, str) or not relative_path:
        return None
    native = relative_path.replace("/", os.sep).replace("\\", os.sep)
    candidate = os.path.realpath(os.path.join(paths.workspace_folder, native))
    if not is_real_path_inside(candidate, paths.workspace_folder):
        return None
    return candidate


def url_for_file(paths, path):
    if not any(
        is_controlled_path(paths, path, root)
        for root in (
            paths.output_folder,
            paths.model_asset_import_folder,
            paths.model_asset_thumbnail_folder,
        )
    ):
        raise ModelAssetServiceError(
            "Model asset file is outside controlled roots",
            "model_asset_path_invalid",
            409,
        )
    return f"/files/{get_relative_files_path(path, paths)}"


def get_user_record(index, asset_id):
    assets = index.get("assets", {})
    record = assets.get(asset_id) if isinstance(assets, dict) else None
    return record if isinstance(record, dict) else {}


def collect_supported_files(folder, stem):
    result = {}
    normalized_stem = model_gallery.normalize_model_item_id(stem)
    if not normalized_stem or not os.path.isdir(folder):
        return result

    for extension, fmt in SUPPORTED_MODEL_EXTENSIONS.items():
        candidate = os.path.join(folder, normalized_stem + extension)
        path = os.path.realpath(candidate)
        if is_real_path_inside(path, folder) and os.path.isfile(path):
            result[fmt] = path
    return result


def collect_generated_file_groups(paths):
    groups = {}
    if not is_controlled_root(paths, paths.output_folder):
        return groups
    if not os.path.isdir(paths.output_folder):
        return groups

    for filename in os.listdir(paths.output_folder):
        path = os.path.realpath(os.path.join(paths.output_folder, filename))
        if not is_controlled_path(paths, path, paths.output_folder) or not os.path.isfile(path):
            continue
        fmt = format_for_path(filename)
        if not fmt:
            continue
        stem = model_gallery.normalize_model_item_id(filename)
        if not stem:
            continue
        groups.setdefault(stem, {})[fmt] = path
    return groups


def build_file_descriptor(paths, path, fmt=None, primary=False):
    resolved_format = fmt or format_for_path(path)
    if not resolved_format:
        return None
    try:
        filename = os.path.basename(path)
        return {
            "format": resolved_format,
            "filename": filename,
            "size": os.path.getsize(path),
            "url": url_for_file(paths, path),
            "download_url": None,
            "modified_at": file_timestamp(path),
            "primary": primary,
        }
    except (OSError, ModelAssetServiceError):
        return None


def model_source_fingerprint(path):
    """源文件修订标识，同时用于编辑打开和覆盖时的并发检查。"""
    stat = os.stat(path)
    return hashlib.sha256(f'{os.path.realpath(path)}:{stat.st_size}:{stat.st_mtime_ns}'.encode()).hexdigest()


def apply_model_revision(descriptor, record):
    """覆盖后的文件 URL 使用新修订号，避免浏览器和渲染器复用旧模型。"""
    revision = record.get('model_revision')
    if descriptor and isinstance(revision, str) and revision:
        descriptor['url'] += '?v=' + quote(revision, safe='')


def select_primary_format(files):
    for fmt in VIEWER_FORMAT_PRIORITY:
        if fmt in files:
            return fmt
    return next(iter(files.keys()), None)


def first_present(*values):
    for value in values:
        if value is not None and value != "":
            return value
    return None


def compression_for_format(fmt):
    if fmt == "spz":
        return "spz"
    if fmt in ("ply", "splat", "rad"):
        return "none"
    return None


def parse_ply_header_metadata(path):
    try:
        with open(path, "rb") as file:
            header = file.read(PLY_HEADER_MAX_BYTES)
    except OSError:
        return {}

    marker = re.search(rb'(?m)^[ \t]*end_header[ \t]*\r?(?:\n|$)', header)
    if marker is None:
        return {}

    text = header[:marker.end()].decode("ascii", errors="ignore")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines or lines[0] != "ply":
        return {}

    metadata = {
        "derived_format": "ply",
        "derived_from": os.path.basename(path),
        "ply_vertex_properties": [],
        "ply_vertex_property_types": [],
        "ply_elements": [],
        "ply_element_properties": {},
        "ply_header_bytes": marker.end(),
    }
    result = {
        "compression": "none",
        "metadata": metadata,
    }
    current_element = None

    for line in lines[1:]:
        parts = line.split()
        if not parts:
            continue
        keyword = parts[0]
        if keyword == "format" and len(parts) >= 3:
            metadata["ply_header_format"] = parts[1]
            result["version"] = parts[2]
        elif keyword == "element" and len(parts) >= 3:
            current_element = parts[1]
            metadata["ply_elements"].append(parts[1:])
            if current_element == "vertex":
                try:
                    result["point_count"] = int(parts[2])
                except ValueError:
                    pass
        elif keyword == "property" and current_element and len(parts) >= 3:
            metadata["ply_element_properties"].setdefault(current_element, []).append(parts[1:])
            if current_element == "vertex":
                metadata["ply_vertex_properties"].append(parts[-1])
                metadata["ply_vertex_property_types"].append(parts[1])

    properties = metadata.get("ply_vertex_properties") or []
    if properties:
        result["attributes"] = properties
    return result


def is_ml_sharp_ply_metadata(parsed):
    """只识别上游 save_ply 的完整八元素结构，不凭文件名或几何形状猜来源。"""
    metadata = parsed.get('metadata', {})
    elements = metadata.get('ply_elements', [])
    properties = metadata.get('ply_element_properties', {})
    supplement = [
        ('extrinsic', 16, 'float'), ('intrinsic', 9, 'float'),
        ('image_size', 2, 'uint'), ('frame', 2, 'int'),
        ('disparity', 2, 'float'), ('color_space', 1, 'uchar'), ('version', 3, 'uchar'),
    ]
    if (parsed.get('version') != '1.0' or
            metadata.get('ply_header_format') not in ('ascii', 'binary_little_endian', 'binary_big_endian') or
            len(elements) != 8 or
            elements[0] != ['vertex', str(parsed.get('point_count'))] or
            not isinstance(parsed.get('point_count'), int) or parsed['point_count'] < 1):
        return False
    if elements[1:] != [[name, str(count)] for name, count, _ in supplement]:
        return False
    for name, _, scalar_type in supplement:
        if properties.get(name) != [[scalar_type, name]]:
            return False
    vertex_properties = properties.get('vertex', [])
    required = ['x', 'y', 'z', 'f_dc_0', 'f_dc_1', 'f_dc_2', 'opacity',
                'scale_0', 'scale_1', 'scale_2', 'rot_0', 'rot_1', 'rot_2', 'rot_3']
    return all(['float', name] in vertex_properties for name in required)


def resolve_imported_preview(record, derived):
    """保留已校准的预览；只有未知导入使用结构识别及通用取景默认值。"""
    source = normalize_source_media_type(record.get('source_media_type'))
    orientation = normalize_viewer_orientation(record.get('viewer_orientation'))
    if orientation != VIEWER_ORIENTATION_UNKNOWN:
        return source, orientation
    if source:
        return source, resolve_viewer_orientation(source_media_type=source)
    if is_ml_sharp_ply_metadata(derived):
        return 'image', VIEWER_ORIENTATION_DEFAULT
    return None, VIEWER_ORIENTATION_Y_FRONT


def derive_model_metadata(files):
    if not isinstance(files, dict) or not files:
        return {}

    ply_path = files.get("ply")
    if ply_path and os.path.isfile(ply_path):
        parsed = parse_ply_header_metadata(ply_path)
        if parsed:
            parsed.setdefault("metadata", {})
            parsed["metadata"]["available_formats"] = sorted(files.keys())
            return parsed

    splat_path = files.get("splat")
    if splat_path and os.path.isfile(splat_path):
        size = os.path.getsize(splat_path)
        result = {
            "compression": "none",
            "attributes": ["position", "scale", "rotation", "color", "opacity"],
            "metadata": {
                "derived_format": "splat",
                "derived_from": os.path.basename(splat_path),
                "available_formats": sorted(files.keys()),
                "splat_record_bytes": SPLAT_BYTES_PER_POINT,
            },
        }
        if size > 0 and size % SPLAT_BYTES_PER_POINT == 0:
            result["point_count"] = size // SPLAT_BYTES_PER_POINT
        return result

    spz_path = files.get("spz")
    if spz_path and os.path.isfile(spz_path):
        return {
            "compression": "spz",
            "metadata": {
                "derived_format": "spz",
                "derived_from": os.path.basename(spz_path),
                "available_formats": sorted(files.keys()),
                "spz_size_bytes": os.path.getsize(spz_path),
            },
        }

    return {}


def cover_variant_paths(paths, asset_id):
    base = safe_asset_filename(asset_id)
    return [
        os.path.join(paths.model_asset_thumbnail_folder, f"{base}.{extension}")
        for extension in ("jpg", "png", "webp")
    ]


def cover_from_record(paths, asset_id, record):
    if not is_controlled_root(paths, paths.model_asset_thumbnail_folder):
        return {
            "thumb_url": None,
            "thumb_version": None,
            "thumbnail_state": THUMBNAIL_MISSING,
            "thumbnail_kind": THUMBNAIL_MISSING,
        }
    cover_path = resolve_workspace_relative_path(paths, record.get("cover_path"))
    if cover_path and is_controlled_path(paths, cover_path, paths.model_asset_thumbnail_folder) and os.path.isfile(cover_path):
        return {
            "thumb_url": url_for_file(paths, cover_path),
            "thumb_version": int(os.path.getmtime(cover_path) * 1000),
            "thumbnail_state": "ready",
            "thumbnail_kind": record.get("cover_kind") or THUMBNAIL_MANUAL,
        }

    for candidate in cover_variant_paths(paths, asset_id):
        generated_path = os.path.realpath(candidate)
        if is_controlled_path(paths, generated_path, paths.model_asset_thumbnail_folder) and os.path.isfile(generated_path):
            return {
                "thumb_url": url_for_file(paths, generated_path),
                "thumb_version": int(os.path.getmtime(generated_path) * 1000),
                "thumbnail_state": "ready",
                "thumbnail_kind": record.get("cover_kind") or THUMBNAIL_SYSTEM,
            }

    return {
        "thumb_url": None,
        "thumb_version": None,
        "thumbnail_state": record.get("cover_status") or THUMBNAIL_MISSING,
        "thumbnail_kind": record.get("cover_kind") or THUMBNAIL_MISSING,
    }


def build_generated_asset(paths, asset_id, files, record=None, include_details=False):
    from backend.services.model_editor import get_editor_capability
    from backend.services.reconstruction_projects import reshoot_kind

    record = record or {}
    primary_format = select_primary_format(files)
    primary_path = files.get(primary_format) if primary_format else None
    if not primary_path:
        return None

    metadata = model_gallery.read_model_metadata(paths, asset_id)
    metadata_path = model_gallery.get_model_metadata_path(paths, asset_id)
    source_media_type = normalize_source_media_type(metadata.get("source_media_type"))
    source_type = SOURCE_VIDEO if source_media_type == "video" else SOURCE_GENERATED
    viewer_orientation = resolve_viewer_orientation(
        metadata.get("viewer_orientation"),
        source_media_type=source_media_type,
        source_type=source_type,
    )
    file_timestamps = [os.path.getmtime(path) for path in files.values()]
    if os.path.isfile(metadata_path):
        file_timestamps.append(os.path.getmtime(metadata_path))

    original_filename, original_path = model_gallery.find_original_image(paths, asset_id)
    if original_path:
        file_timestamps.append(os.path.getmtime(original_path))

    cover = cover_from_record(paths, asset_id, record)
    if not cover["thumb_url"]:
        thumb_path = model_gallery.get_thumbnail_path(paths, asset_id)
        if os.path.isfile(thumb_path):
            cover = {
                "thumb_url": f"/api/thumbnail/{quote(asset_id, safe='')}",
                "thumb_version": model_gallery.get_file_version(thumb_path),
                "thumbnail_state": "ready",
                "thumbnail_kind": THUMBNAIL_SYSTEM,
            }
            file_timestamps.append(os.path.getmtime(thumb_path))

    descriptors = []
    for fmt, path in sorted(files.items(), key=lambda entry: VIEWER_FORMAT_PRIORITY.index(entry[0])):
        descriptor = build_file_descriptor(paths, path, fmt, primary=fmt == primary_format)
        if descriptor:
            apply_model_revision(descriptor, record)
            descriptor["download_url"] = f"/api/model-assets/{quote(asset_id, safe='')}/download?format={fmt}"
            descriptor["source_media_type"] = source_media_type
            descriptor["viewer_orientation"] = viewer_orientation
            descriptors.append(descriptor)

    total_size = sum(descriptor["size"] for descriptor in descriptors)
    primary_descriptor = next((item for item in descriptors if item["primary"]), descriptors[0])
    source_video_url = None
    if source_type == SOURCE_VIDEO:
        source_video_url = f"/api/gallery/{quote(asset_id, safe='')}/source-video"
    derived = derive_model_metadata(files) if include_details else {}
    derived_metadata = derived.get("metadata") if isinstance(derived.get("metadata"), dict) else {}
    detail_metadata = {}
    if include_details:
        detail_metadata = {
            **derived_metadata,
            **{key: value for key, value in metadata.items()
               if key not in ('source_video_path', 'reconstruction_project_id')},
            "source_media_type": source_media_type,
            "viewer_orientation": viewer_orientation,
        }

    file_updated_at = datetime.datetime.fromtimestamp(max(file_timestamps), tz=datetime.timezone.utc).isoformat()
    asset = {
        "id": asset_id,
        "name": record.get("display_name") or metadata.get("display_name") or asset_id,
        "source_type": source_type,
        "source_label": source_type,
        "primary_format": primary_format,
        "formats": [descriptor["format"] for descriptor in descriptors],
        "files": descriptors,
        "size": total_size,
        "primary_size": primary_descriptor["size"],
        "created_at": record.get('created_at') or file_timestamp(primary_path),
        "updated_at": max(file_updated_at, str(record.get("updated_at") or "")),
        "default_open_url": primary_descriptor["url"],
        "default_open_format": primary_format,
        "download_url": f"/api/model-assets/{quote(asset_id, safe='')}/download?format={primary_format}",
        "available": True,
        **get_editor_capability(files),
        "tags": record.get("tags") if isinstance(record.get("tags"), list) else [],
        "note": record.get("note") or "",
        "is_generated": True,
        "is_imported": False,
        "source_media_type": source_media_type,
        "viewer_orientation": viewer_orientation,
        'viewer_camera': normalize_viewer_camera(metadata.get('viewer_camera')),
        'viewer_transform': normalize_viewer_transform(metadata.get('viewer_transform')),
        "source_media_id": metadata.get("source_media_id"),
        "source_identity": metadata.get('source_identity'),
        "source_provenance_unverified": metadata.get('recovered_from') == 'gallery-video-stem',
        "source_media_version": metadata.get('source_media_version'),
        "source_parent_asset_id": (metadata.get('editing') or {}).get('source_asset_id'),
        "reshoot_kind": reshoot_kind(paths, asset_id, metadata),
        "reconstruction_parent_id": metadata.get("reconstruction_parent_id"),
        "source_count": metadata.get("source_count"),
        "source_generation_kind": 'edited' if metadata.get('editing') else 'reconstruction',
        "quality": metadata.get('quality'),
        "generation": metadata.get('generation') if isinstance(metadata.get('generation'), dict) else None,
        "source_name": metadata.get("source_name") or original_filename,
        "source_video_url": source_video_url,
        "image_url": f"/api/original/{quote(asset_id, safe='')}" if original_filename else None,
        "point_count": first_present(metadata.get("point_count"), metadata.get("gaussian_points"), derived.get("point_count")),
        "bounding_box": first_present(metadata.get("bounding_box"), derived.get("bounding_box")),
        "coordinate_system": first_present(metadata.get("coordinate_system"), derived.get("coordinate_system")),
        "attributes": first_present(metadata.get("attributes"), derived.get("attributes")),
        "compression": first_present(metadata.get("compression"), derived.get("compression"), compression_for_format(primary_format)),
        "version": first_present(metadata.get("version"), derived.get("version")),
        "metadata": detail_metadata,
        **cover,
    }
    return asset


def build_imported_asset(paths, asset_id, record, include_details=False):
    from backend.services.model_editor import get_editor_capability

    relative_path = record.get("model_path")
    model_path = resolve_workspace_relative_path(paths, relative_path)
    fmt = normalize_format(record.get("format")) or (format_for_path(model_path) if model_path else None)
    available = bool(
        model_path
        and fmt
        and is_controlled_path(paths, model_path, paths.model_asset_import_folder)
        and os.path.isfile(model_path)
    )

    files = {fmt: model_path} if available and fmt and model_path else {}
    needs_detection = (normalize_viewer_orientation(record.get('viewer_orientation')) == VIEWER_ORIENTATION_UNKNOWN
                       and not normalize_source_media_type(record.get('source_media_type')))
    derived = derive_model_metadata(files) if include_details or needs_detection else {}
    source_media_type, viewer_orientation = resolve_imported_preview(record, derived)

    descriptors = []
    if available:
        descriptor = build_file_descriptor(paths, model_path, fmt, primary=True)
        apply_model_revision(descriptor, record)
        descriptor["download_url"] = f"/api/model-assets/{quote(asset_id, safe='')}/download?format={fmt}"
        descriptor["source_media_type"] = source_media_type
        descriptor["viewer_orientation"] = viewer_orientation
        descriptors.append(descriptor)

    cover = cover_from_record(paths, asset_id, record)
    size = descriptors[0]["size"] if descriptors else 0
    created_at = record.get("created_at") or record.get("imported_at") or utc_now_iso()
    modified_at = descriptors[0]["modified_at"] if descriptors else record.get("updated_at") or created_at
    derived_metadata = derived.get("metadata") if isinstance(derived.get("metadata"), dict) else {}
    record_metadata = record.get("metadata", {}) if isinstance(record.get("metadata"), dict) else {}
    detail_metadata = {}
    if include_details:
        detail_metadata = {
            **derived_metadata,
            **record_metadata,
            "source_media_type": source_media_type,
            "viewer_orientation": viewer_orientation,
        }

    return {
        "id": asset_id,
        "name": record.get("display_name") or os.path.splitext(record.get("original_name") or asset_id)[0],
        "source_type": SOURCE_IMPORTED,
        "source_label": SOURCE_IMPORTED,
        "primary_format": fmt if available else None,
        "formats": [fmt] if available and fmt else [],
        "files": descriptors,
        "size": size,
        "primary_size": size,
        "created_at": created_at,
        "updated_at": record.get("updated_at") or modified_at,
        "default_open_url": descriptors[0]["url"] if descriptors else None,
        "default_open_format": fmt if available else None,
        "download_url": f"/api/model-assets/{quote(asset_id, safe='')}/download?format={fmt}" if available and fmt else None,
        "available": available,
        "tags": record.get("tags") if isinstance(record.get("tags"), list) else [],
        "note": record.get("note") or "",
        "is_generated": False,
        "is_imported": True,
        "source_media_type": source_media_type,
        "viewer_orientation": viewer_orientation,
        'viewer_camera': normalize_viewer_camera(record.get('viewer_camera')),
        'viewer_transform': normalize_viewer_transform(record.get('viewer_transform')),
        "source_media_id": None,
        "source_name": record.get("original_name"),
        "source_video_url": None,
        "image_url": None,
        "point_count": first_present(record.get("point_count"), record_metadata.get("point_count"), derived.get("point_count")),
        "bounding_box": first_present(record.get("bounding_box"), record_metadata.get("bounding_box"), derived.get("bounding_box")),
        "coordinate_system": first_present(record.get("coordinate_system"), record_metadata.get("coordinate_system"), derived.get("coordinate_system")),
        "attributes": first_present(record.get("attributes"), record_metadata.get("attributes"), derived.get("attributes")),
        "compression": first_present(record.get("compression"), record_metadata.get("compression"), derived.get("compression"), compression_for_format(fmt if available else None)),
        "version": first_present(record.get("version"), record_metadata.get("version"), derived.get("version")),
        "metadata": detail_metadata,
        **cover,
        **get_editor_capability(files),
    }


def build_unavailable_generated_asset(paths, asset_id, record=None, previous=None):
    """保留生成资产身份和用户资料，但清除所有不存在文件的操作 URL。"""
    record = record or {}
    asset = deepcopy(previous) if isinstance(previous, dict) else {}
    asset.update({
        "id": asset_id,
        "name": record.get("display_name") or asset.get("name") or asset_id,
        "source_type": asset.get("source_type") or record.get("source_type") or SOURCE_GENERATED,
        "source_label": asset.get("source_type") or record.get("source_type") or SOURCE_GENERATED,
        "primary_format": None,
        "formats": [],
        "files": [],
        "editor_supported": False,
        "editor_error": "model_asset_not_found",
        "size": 0,
        "primary_size": 0,
        "default_open_url": None,
        "default_open_format": None,
        "download_url": None,
        "available": False,
        "tags": record.get("tags") if isinstance(record.get("tags"), list) else asset.get("tags", []),
        "note": record.get("note") or asset.get("note") or "",
        "is_generated": True,
        "is_imported": False,
        "updated_at": record.get("updated_at") or asset.get("updated_at") or utc_now_iso(),
    })
    asset["source_media_type"] = normalize_source_media_type(asset.get("source_media_type"))
    asset["viewer_orientation"] = resolve_viewer_orientation(
        asset.get("viewer_orientation"),
        source_media_type=asset.get("source_media_type"),
        source_type=asset.get("source_type"),
    )
    asset.update(cover_from_record(paths, asset_id, record))
    return asset


def build_asset_catalog(paths, index):
    """在冷启动或显式刷新时重建摘要；普通列表请求只读持久化结果。"""
    previous_items = index.get("catalog", {}).get("items", {})
    items = {}
    generated_groups = collect_generated_file_groups(paths)

    for asset_id, files in generated_groups.items():
        if not model_gallery.read_model_metadata(paths, asset_id):
            model_gallery.backfill_legacy_video_metadata(paths, asset_id)
        record = get_user_record(index, asset_id)
        try:
            asset = build_generated_asset(paths, asset_id, files, record, include_details=False)
        except OSError:
            asset = None
        if asset:
            items[asset_id] = asset

    for asset_id, record in index.get("assets", {}).items():
        if record.get("source_type") == SOURCE_IMPORTED:
            try:
                items[asset_id] = build_imported_asset(paths, asset_id, record, include_details=False)
            except OSError:
                unavailable = dict(record)
                unavailable["model_path"] = None
                items[asset_id] = build_imported_asset(paths, asset_id, unavailable, include_details=False)
            continue

        if asset_id not in items:
            items[asset_id] = build_unavailable_generated_asset(
                paths,
                asset_id,
                record,
                previous_items.get(asset_id),
            )

    for asset_id, previous in previous_items.items():
        if asset_id in items or previous.get("source_type") == SOURCE_IMPORTED:
            continue
        items[asset_id] = build_unavailable_generated_asset(
            paths,
            asset_id,
            get_user_record(index, asset_id),
            previous,
        )

    return {
        "refreshed_at": utc_now_iso(),
        "items": items,
    }


def refresh_model_asset_catalog(paths):
    with _INDEX_LOCK:
        index = read_asset_index(paths)
        index["catalog"] = build_asset_catalog(paths, index)
        write_asset_index(paths, index)
        return list(index["catalog"]["items"].values())


def sync_generated_model_asset(paths, asset_id):
    """Incrementally publish one completed generated asset without scanning the library."""
    normalized_id = model_gallery.normalize_model_item_id(asset_id)
    if not normalized_id:
        raise ModelAssetServiceError(
            "Generated model asset id is invalid",
            "model_asset_path_invalid",
            409,
        )
    require_controlled_root(paths, paths.output_folder, "model_asset_path_invalid")

    with _INDEX_LOCK:
        index = read_asset_index(paths)
        if "catalog" not in index:
            index["catalog"] = build_asset_catalog(paths, index)
        record = get_user_record(index, normalized_id)
        files = collect_supported_files(paths.output_folder, normalized_id)
        previous = index.get("catalog", {}).get("items", {}).get(normalized_id)
        if files:
            asset = build_generated_asset(
                paths,
                normalized_id,
                files,
                record,
                include_details=False,
            )
            update_catalog_asset(index, asset)
        elif record or previous:
            asset = build_unavailable_generated_asset(
                paths,
                normalized_id,
                record,
                previous,
            )
            update_catalog_asset(index, asset)
        else:
            asset = None
            remove_catalog_asset(index, normalized_id)
        write_asset_index(paths, index)
        return deepcopy(asset)


def replace_edited_model_asset(paths, asset_id, staged_files, metadata, source_path, fingerprint):
    """用已转换的文件覆盖受控模型，保留资产身份；索引写入失败时恢复旧文件。"""
    with _INDEX_LOCK:
        index = read_asset_index(paths)
        asset = get_model_asset(paths, asset_id, include_details=False)
        if not asset or not asset.get('available'):
            raise ModelAssetServiceError('Source model has changed', 'model_editor_source_changed', 409)
        original_files = resolve_asset_source_files(paths, asset_id)
        if source_path not in original_files.values() or model_source_fingerprint(source_path) != fingerprint:
            raise ModelAssetServiceError('Source model has changed', 'model_editor_source_changed', 409)
        imported = asset.get('is_imported')
        root = paths.model_asset_import_folder if imported else paths.output_folder
        require_controlled_root(paths, root)
        record = dict(get_user_record(index, asset_id))
        record.update({
            'asset_id': asset_id, 'display_name': metadata['display_name'],
            'updated_at': utc_now_iso(), 'model_revision': uuid.uuid4().hex,
        })
        record.setdefault('created_at', asset['created_at'])
        if 'catalog' not in index:
            index['catalog'] = build_asset_catalog(paths, index)
        if imported:
            fmt = normalize_format(record.get('format')) or asset['primary_format']
            if fmt not in original_files or fmt not in staged_files:
                raise ModelAssetServiceError('Source model has changed', 'model_editor_source_changed', 409)
            replacements = {original_files[fmt]: staged_files[fmt]}
            record.update({
                'metadata': metadata, 'point_count': metadata['point_count'],
                'viewer_orientation': metadata['viewer_orientation'],
                'viewer_camera': metadata['viewer_camera'],
                'viewer_transform': metadata['viewer_transform'],
            })
            for key in ('bounding_box', 'coordinate_system', 'attributes', 'compression', 'version'):
                record.pop(key, None)
        else:
            record.setdefault('source_type', SOURCE_GENERATED)
            replacements = {os.path.join(root, asset_id + '.' + fmt): staged
                            for fmt, staged in staged_files.items()}
            previous_metadata = model_gallery.read_model_metadata(paths, asset_id)
            for key in ('bounding_box', 'gaussian_points', 'coordinate_system', 'attributes', 'compression', 'version'):
                previous_metadata.pop(key, None)
            metadata = {**previous_metadata, **metadata, 'id': asset_id, 'updated_at': record['updated_at']}
            meta_target = model_gallery.get_model_metadata_path(paths, asset_id)
            meta_staging = os.path.join(os.path.dirname(staged_files['ply']), 'metadata.json')
            with open(meta_staging, 'w', encoding='utf-8') as file:
                json.dump(metadata, file, ensure_ascii=False, indent=2, sort_keys=True)
            replacements[meta_target] = meta_staging
        original_paths = set(original_files.values()) | set(replacements)
        for path in original_paths:
            if not is_controlled_path(paths, path, root) or os.path.islink(path):
                raise ModelAssetServiceError('Invalid model edit path', 'model_asset_path_invalid', 403)
        for staged in replacements.values():
            if not is_controlled_path(paths, staged, root) or os.path.islink(staged) or not os.path.isfile(staged):
                raise ModelAssetServiceError('Invalid model edit staging file', 'model_asset_path_invalid', 403)
        # 备份在暂存目录之外；恢复意外失败时不会被编辑器清理掉。
        backups = []
        installed = []
        try:
            for target in sorted(original_paths):
                if os.path.lexists(target):
                    backup = target + '.model-edit-backup-' + uuid.uuid4().hex
                    os.replace(target, backup)
                    backups.append((target, backup))
            for target, staged in replacements.items():
                os.replace(staged, target)
                installed.append(target)
            index.setdefault('assets', {})[asset_id] = record
            updated = (build_imported_asset(paths, asset_id, record, include_details=False) if imported
                       else build_generated_asset(paths, asset_id, collect_supported_files(root, asset_id), record, include_details=False))
            if not updated or not updated['available']:
                raise ModelAssetServiceError('Model edit could not be published', 'model_editor_save_failed', 500)
            update_catalog_asset(index, updated)
            write_asset_index(paths, index)
        except Exception:
            for target in reversed(installed):
                os.remove(target)
            for target, backup in reversed(backups):
                os.replace(backup, target)
            raise
        for _, backup in backups:
            try:
                os.remove(backup)
            except OSError:
                pass
        return deepcopy(updated)


def get_catalog_items(paths, refresh=False):
    with _INDEX_LOCK:
        index = read_asset_index(paths)
        if refresh or "catalog" not in index:
            index["catalog"] = build_asset_catalog(paths, index)
            write_asset_index(paths, index)
        return deepcopy(index["catalog"]["items"]), index


def update_catalog_asset(index, asset):
    if not asset:
        return
    catalog = index.setdefault("catalog", {"refreshed_at": utc_now_iso(), "items": {}})
    catalog.setdefault("items", {})[asset["id"]] = asset
    catalog["updated_at"] = utc_now_iso()


def remove_catalog_asset(index, asset_id):
    catalog = index.get("catalog")
    if isinstance(catalog, dict) and isinstance(catalog.get("items"), dict):
        catalog["items"].pop(asset_id, None)
        catalog["updated_at"] = utc_now_iso()


def parse_positive_int(value, fallback, minimum=0, maximum=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return fallback
    parsed = max(minimum, parsed)
    if maximum is not None:
        parsed = min(maximum, parsed)
    return parsed


def sort_assets(assets, sort):
    reverse = True
    key_name = "updated_at"
    if sort == "modified_asc":
        reverse = False
    elif sort == "created_desc":
        key_name = "created_at"
    elif sort == "created_asc":
        key_name = "created_at"
        reverse = False
    elif sort == "name_asc":
        key_name = "name"
        reverse = False
    elif sort == "name_desc":
        key_name = "name"
    elif sort == "size_desc":
        key_name = "size"
    elif sort == "size_asc":
        key_name = "size"
        reverse = False

    def get_key(asset):
        value = asset.get(key_name)
        if key_name == "name":
            return str(value or "").lower()
        if key_name == "size":
            return int(value or 0)
        return str(value or "")

    return sorted(assets, key=get_key, reverse=reverse)


def filter_assets(assets, source=SOURCE_ALL, fmt="all", tag=None):
    filtered = assets
    if source and source != SOURCE_ALL:
        filtered = [asset for asset in filtered if asset.get("source_type") == source]

    normalized_format = normalize_format(fmt)
    if normalized_format:
        filtered = [asset for asset in filtered if normalized_format in asset.get("formats", [])]

    if tag:
        filtered = [asset for asset in filtered if tag in asset.get("tags", [])]

    return filtered


def build_asset_counts(assets):
    counts = {
        SOURCE_ALL: len(assets),
        SOURCE_GENERATED: 0,
        SOURCE_IMPORTED: 0,
        SOURCE_VIDEO: 0,
    }
    format_counts = {fmt: 0 for fmt in SUPPORTED_MODEL_FORMATS}
    tags = set()

    for asset in assets:
        source_type = asset.get("source_type")
        if source_type in counts:
            counts[source_type] += 1
        for fmt in asset.get("formats", []):
            if fmt in format_counts:
                format_counts[fmt] += 1
        for tag in asset.get("tags", []):
            if isinstance(tag, str) and tag:
                tags.add(tag)

    return counts, format_counts, sorted(tags, key=str.lower)


def list_model_assets(paths, args):
    refresh = str(args.get("refresh", "")).strip().lower() in {"1", "true", "yes"}
    catalog_items, _ = get_catalog_items(paths, refresh=refresh)
    all_assets = list(catalog_items.values())
    counts, format_counts, tags = build_asset_counts(all_assets)
    source = args.get("source", SOURCE_ALL)
    fmt = args.get("format", "all")
    tag = args.get("tag")
    sort = args.get("sort", "created_desc")
    limit = parse_positive_int(args.get("limit"), DEFAULT_BATCH_SIZE, minimum=1, maximum=MAX_BATCH_SIZE)
    cursor = parse_positive_int(args.get("cursor"), 0, minimum=0)

    filtered = filter_assets(all_assets, source=source, fmt=fmt, tag=tag)
    filtered = sort_assets(filtered, sort)
    total = len(filtered)
    total_size = sum(int(asset.get("size") or asset.get("primary_size") or 0) for asset in filtered)
    page_items = filtered[cursor:cursor + limit]
    next_cursor = cursor + limit if cursor + limit < total else None

    return {
        "items": page_items,
        "total": total,
        "total_size": total_size,
        "next_cursor": str(next_cursor) if next_cursor is not None else None,
        "cursor": str(cursor),
        "limit": limit,
        "counts": counts,
        "format_counts": format_counts,
        "available_tags": tags,
        "sort": sort,
        "source": source,
        "format": fmt,
        "tag": tag,
    }


def get_model_asset(paths, asset_id, include_details=True):
    index = read_asset_index(paths)
    record = get_user_record(index, asset_id)
    if record.get("source_type") == SOURCE_IMPORTED:
        return build_imported_asset(paths, asset_id, record, include_details=include_details)

    generated_asset_id = model_gallery.normalize_model_item_id(asset_id)
    if not generated_asset_id:
        return None

    record = get_user_record(index, generated_asset_id)
    if not is_controlled_root(paths, paths.output_folder):
        generated_files = {}
    else:
        generated_files = collect_supported_files(paths.output_folder, generated_asset_id)
    if generated_files:
        return build_generated_asset(
            paths,
            generated_asset_id,
            generated_files,
            record,
            include_details=include_details,
        )

    previous = index.get("catalog", {}).get("items", {}).get(generated_asset_id)
    if record or previous:
        return build_unavailable_generated_asset(paths, generated_asset_id, record, previous)
    return None


def normalize_tags(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Tags must be an array")
    tags = []
    for raw in value[:24]:
        if not isinstance(raw, str):
            continue
        tag = raw.strip()
        if tag and tag not in tags:
            tags.append(tag[:40])
    return tags


def update_model_asset_profile(paths, asset_id, payload):
    with _INDEX_LOCK:
        index = read_asset_index(paths)
        asset = get_model_asset(paths, asset_id, include_details=False)
        if not asset:
            return None
        asset_id = asset["id"]
        assets = index.setdefault("assets", {})
        existing = get_user_record(index, asset_id)
        if asset.get("is_imported") and existing.get("source_type") != SOURCE_IMPORTED:
            return None
        record = dict(existing)
        record.setdefault("source_type", SOURCE_IMPORTED if asset.get("is_imported") else SOURCE_GENERATED)
        record["asset_id"] = asset_id
        record["display_name"] = str(payload.get("display_name") or payload.get("name") or asset["name"]).strip()[:120]
        record["tags"] = normalize_tags(payload.get("tags", asset.get("tags", [])))
        record["note"] = str(payload.get("note") or "").strip()[:2000]
        record["updated_at"] = utc_now_iso()
        # 编辑资料时只保留导入模型的身份字段，display_name/tags/note 以本次编辑为准。
        if asset.get("is_imported"):
            carry_imported_record_fields(existing, record, IMPORTED_IDENTITY_KEYS)
        assets[asset_id] = record
        if asset.get("is_imported"):
            updated_asset = build_imported_asset(paths, asset_id, record, include_details=False)
        else:
            files = collect_supported_files(paths.output_folder, asset_id) if is_controlled_root(paths, paths.output_folder) else {}
            updated_asset = (
                build_generated_asset(paths, asset_id, files, record, include_details=False)
                if files
                else build_unavailable_generated_asset(paths, asset_id, record, asset)
            )
        update_catalog_asset(index, updated_asset)
        write_asset_index(paths, index)
    return get_model_asset(paths, asset_id, include_details=True)


def unique_import_target(paths, filename, extension):
    """分配与展示名无关的随机安全物理名，天然避免并发同名竞争。"""
    if extension not in SUPPORTED_MODEL_EXTENSIONS:
        raise ValueError("Unsupported model format")
    del filename
    return f"model-{uuid.uuid4().hex}{extension}"


def save_file_storage(file_storage, target_path, max_bytes):
    temp_path = f"{target_path}.tmp-{uuid.uuid4().hex[:8]}"
    total = 0
    try:
        with open(temp_path, "wb") as output:
            while True:
                chunk = file_storage.stream.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("File is too large")
                output.write(chunk)
        os.replace(temp_path, target_path)
        return total
    except Exception:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass
        raise


def find_matching_preview(paths, items, path, fmt):
    """导入时只核对同格式、同大小的库内候选。文件名和大小不能证明相机匹配。"""
    if not path or not is_controlled_path(paths, path, paths.model_asset_import_folder):
        return None
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if not size:
        return None
    for asset in items:
        # The editor bakes its calibration into the file. Its separate view
        # belongs to that edit session, not to a bare reconstruction copy.
        if asset.get('viewer_orientation') != VIEWER_ORIENTATION_Y_FRONT or asset.get('viewer_transform'):
            continue
        camera = normalize_viewer_camera(asset.get('viewer_camera'))
        if not camera or not asset.get('available'):
            continue
        for descriptor in asset.get('files') or []:
            if descriptor.get('format') != fmt or descriptor.get('size') != size:
                continue
            filename = descriptor.get('filename')
            if not filename or filename != os.path.basename(filename):
                continue
            root = paths.model_asset_import_folder if asset.get('is_imported') else paths.output_folder
            candidate = os.path.join(root, filename)
            if not is_controlled_path(paths, candidate, root):
                continue
            try:
                with open(path, 'rb') as incoming, open(candidate, 'rb') as existing:
                    while True:
                        block = incoming.read(1024 * 1024)
                        if block != existing.read(1024 * 1024):
                            break
                        if not block:
                            return camera
            except OSError:
                continue
    return None


def import_model_assets(paths, files):
    if len(files) > MAX_IMPORT_FILES:
        return {
            "success": False,
            "error": "Too many files in one batch",
            "code": "too_many_files",
            "assets": [],
            "failed": [{"filename": "", "code": "too_many_files", "error": "Too many files in one batch"}],
        }

    try:
        os.makedirs(paths.model_asset_import_folder, exist_ok=True)
        require_controlled_root(paths, paths.model_asset_import_folder, "model_asset_import_root_invalid")
    except OSError as exc:
        raise ModelAssetServiceError(
            "Model asset import directory is unavailable",
            "model_asset_import_root_unavailable",
            409,
        ) from exc

    failed = []
    new_records = {}
    saved_paths = []
    batch_bytes = 0

    for file_storage in files:
        original_name = normalize_upload_filename(file_storage.filename)
        if not original_name:
            failed.append({
                "filename": "",
                "code": "invalid_filename",
                "error": "Model filename is invalid",
            })
            continue
        extension = os.path.splitext(original_name)[1].lower()
        fmt = SUPPORTED_MODEL_EXTENSIONS.get(extension)
        if not fmt:
            failed.append({
                "filename": original_name,
                "code": "unsupported_format",
                "error": "Unsupported model format",
            })
            continue

        target_filename = unique_import_target(paths, original_name, extension)
        target_path = os.path.realpath(os.path.join(paths.model_asset_import_folder, target_filename))
        if not is_controlled_path(paths, target_path, paths.model_asset_import_folder):
            failed.append({
                "filename": original_name,
                "code": "invalid_target",
                "error": "Import target is outside the controlled model asset directory",
            })
            continue

        try:
            size = save_file_storage(file_storage, target_path, MAX_IMPORT_FILE_BYTES)
        except ValueError as exc:
            failed.append({"filename": original_name, "code": "file_too_large", "error": str(exc)})
            continue
        except Exception as exc:
            failed.append({"filename": original_name, "code": "save_failed", "error": str(exc)})
            continue

        batch_bytes += size
        if batch_bytes > MAX_IMPORT_BATCH_BYTES:
            batch_bytes -= size
            try:
                os.remove(target_path)
            except OSError:
                pass
            failed.append({
                "filename": original_name,
                "code": "batch_too_large",
                "error": "Import batch is too large",
            })
            continue

        saved_paths.append(target_path)

        asset_id = f"imported-{uuid.uuid4().hex[:12]}"
        source_media_type, viewer_orientation = resolve_imported_preview({}, derive_model_metadata({fmt: target_path}))
        record = {
            "asset_id": asset_id,
            "source_type": SOURCE_IMPORTED,
            "source_media_type": source_media_type,
            "viewer_orientation": viewer_orientation,
            "model_path": workspace_relative_path(paths, target_path),
            "format": fmt,
            "original_name": original_name,
            "display_name": os.path.splitext(os.path.basename(original_name))[0] or os.path.splitext(target_filename)[0],
            "tags": [],
            "note": "",
            "cover_status": THUMBNAIL_PENDING,
            "cover_kind": THUMBNAIL_SYSTEM,
            "imported_at": utc_now_iso(),
            "created_at": file_timestamp(target_path),
            "updated_at": file_timestamp(target_path),
        }
        new_records[asset_id] = record

    imported = []
    if new_records:
        try:
            # No bulk file I/O under the catalog lock or during ordinary previews.
            candidates = None
            for record in new_records.values():
                if record['source_media_type'] == 'image' or record['format'] not in ('ply', 'spz'):
                    continue
                if candidates is None:
                    items, _ = get_catalog_items(paths)
                    candidates = items.values()
                path = resolve_workspace_relative_path(paths, record['model_path'])
                camera = find_matching_preview(paths, candidates, path, record['format'])
                if camera:
                    record['viewer_camera'] = camera
            with _INDEX_LOCK:
                index = read_asset_index(paths)
                if "catalog" not in index:
                    index["catalog"] = build_asset_catalog(paths, index)
                index.setdefault("assets", {}).update(new_records)
                for asset_id, record in new_records.items():
                    asset = build_imported_asset(paths, asset_id, record, include_details=False)
                    update_catalog_asset(index, asset)
                write_asset_index(paths, index)
            imported = [
                build_imported_asset(paths, asset_id, record, include_details=True)
                for asset_id, record in new_records.items()
            ]
        except ModelAssetServiceError as exc:
            for path in saved_paths:
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except OSError:
                    pass
            failed.extend({
                "filename": record.get("original_name") or "",
                "code": exc.code,
                "error": str(exc),
            } for record in new_records.values())
            new_records.clear()
        except Exception as exc:
            for path in saved_paths:
                try:
                    if os.path.isfile(path):
                        os.remove(path)
                except OSError:
                    pass
            failed.extend({
                "filename": record.get("original_name") or "",
                "code": "model_asset_index_write_failed",
                "error": "Model asset index could not be updated",
            } for record in new_records.values())
            new_records.clear()

    payload = {
        "success": bool(imported),
        "assets": imported,
        "failed": failed,
    }
    if not imported:
        payload["error"] = "No model files were imported"
        payload["code"] = failed[0]["code"] if failed else "model_asset_import_failed"
    return payload


def validate_cover_image(path, expected_extension=None):
    with Image.open(path) as image:
        actual_extension = {
            "JPEG": "jpg",
            "PNG": "png",
            "WEBP": "webp",
        }.get(str(image.format or "").upper())
        width, height = image.size
        if not actual_extension or width <= 0 or height <= 0 or width * height > MAX_COVER_PIXELS:
            raise ValueError("Invalid cover image dimensions or format")
        if expected_extension and actual_extension != expected_extension:
            raise ValueError("Cover image content does not match its extension")
        image.verify()
    return actual_extension


def save_model_asset_cover(paths, asset_id, file_storage, kind=THUMBNAIL_MANUAL):
    original_name = file_storage.filename or ""
    extension = os.path.splitext(original_name)[1].lower()
    normalized_extension = ALLOWED_COVER_EXTENSIONS.get(extension)
    if not normalized_extension:
        return None, {"error": "Unsupported cover image type", "code": "unsupported_cover_type"}, 400

    try:
        os.makedirs(paths.model_asset_thumbnail_folder, exist_ok=True)
        require_controlled_root(paths, paths.model_asset_thumbnail_folder, "invalid_cover_target")
    except (OSError, ModelAssetServiceError):
        return None, {"error": "Cover storage is unavailable", "code": "invalid_cover_target"}, 409

    staging_name = f".cover-upload-{uuid.uuid4().hex}.{normalized_extension}"
    staging_path = os.path.abspath(os.path.join(paths.model_asset_thumbnail_folder, staging_name))
    if not is_controlled_path(paths, staging_path, paths.model_asset_thumbnail_folder):
        return None, {"error": "Invalid cover target", "code": "invalid_cover_target"}, 400

    try:
        save_file_storage(file_storage, staging_path, MAX_COVER_BYTES)
        validate_cover_image(staging_path, normalized_extension)
    except ValueError as exc:
        try:
            if os.path.isfile(staging_path):
                os.remove(staging_path)
        except OSError:
            pass
        code = "cover_too_large" if "large" in str(exc).lower() else "invalid_cover_image"
        status = 413 if code == "cover_too_large" else 400
        return None, {"error": str(exc), "code": code}, status
    except Exception:
        try:
            if os.path.isfile(staging_path):
                os.remove(staging_path)
        except OSError:
            pass
        return None, {"error": "Invalid cover image", "code": "invalid_cover_image"}, 400

    backups = []
    target_path = None
    try:
        with _INDEX_LOCK:
            index = read_asset_index(paths)
            asset = get_model_asset(paths, asset_id, include_details=False)
            if not asset:
                raise ModelAssetServiceError("Model asset not found", "model_asset_not_found", 404)
            asset_id = asset["id"]
            existing = get_user_record(index, asset_id)
            if asset.get("is_imported") and existing.get("source_type") != SOURCE_IMPORTED:
                raise ModelAssetServiceError("Model asset not found", "model_asset_not_found", 404)

            target_path = os.path.abspath(os.path.join(
                paths.model_asset_thumbnail_folder,
                f"{safe_asset_filename(asset_id)}.{normalized_extension}",
            ))
            if not is_controlled_path(paths, target_path, paths.model_asset_thumbnail_folder):
                raise ModelAssetServiceError("Invalid cover target", "invalid_cover_target", 400)

            for candidate in cover_variant_paths(paths, asset_id):
                if os.path.lexists(candidate):
                    real_candidate = os.path.realpath(candidate)
                    if not is_controlled_path(paths, real_candidate, paths.model_asset_thumbnail_folder):
                        raise ModelAssetServiceError("Invalid existing cover path", "invalid_cover_target", 409)
                    backup = f"{candidate}.backup-{uuid.uuid4().hex}"
                    os.replace(candidate, backup)
                    backups.append((candidate, backup))

            os.replace(staging_path, target_path)
            assets = index.setdefault("assets", {})
            record = dict(existing)
            record.setdefault("source_type", SOURCE_IMPORTED if asset.get("is_imported") else SOURCE_GENERATED)
            if asset.get("is_imported"):
                carry_imported_record_fields(existing, record, IMPORTED_PROFILE_KEYS)
            record["asset_id"] = asset_id
            record["cover_path"] = workspace_relative_path(paths, target_path)
            record["cover_kind"] = kind
            record["cover_status"] = "ready"
            record["updated_at"] = utc_now_iso()
            assets[asset_id] = record
            if asset.get("is_imported"):
                updated_asset = build_imported_asset(paths, asset_id, record, include_details=False)
            else:
                files = collect_supported_files(paths.output_folder, asset_id) if is_controlled_root(paths, paths.output_folder) else {}
                updated_asset = (
                    build_generated_asset(paths, asset_id, files, record, include_details=False)
                    if files
                    else build_unavailable_generated_asset(paths, asset_id, record, asset)
                )
            update_catalog_asset(index, updated_asset)
            write_asset_index(paths, index)
    except ModelAssetServiceError as exc:
        if target_path:
            try:
                if os.path.isfile(target_path):
                    os.remove(target_path)
            except OSError:
                pass
        for original, backup in reversed(backups):
            try:
                if os.path.exists(backup):
                    os.replace(backup, original)
            except OSError:
                pass
        try:
            if os.path.isfile(staging_path):
                os.remove(staging_path)
        except OSError:
            pass
        return None, {"error": str(exc), "code": exc.code}, exc.status_code
    except Exception:
        if target_path:
            try:
                if os.path.isfile(target_path):
                    os.remove(target_path)
            except OSError:
                pass
        for original, backup in reversed(backups):
            try:
                if os.path.exists(backup):
                    os.replace(backup, original)
            except OSError:
                pass
        try:
            if os.path.isfile(staging_path):
                os.remove(staging_path)
        except OSError:
            pass
        return None, {"error": "Cover could not be saved", "code": "cover_write_failed"}, 500

    for _, backup in backups:
        try:
            if os.path.isfile(backup):
                os.remove(backup)
        except OSError:
            pass
    return get_model_asset(paths, asset_id, include_details=True), None, 200


def refresh_model_asset_cover(paths, asset_id):
    backups = []
    try:
        with _INDEX_LOCK:
            index = read_asset_index(paths)
            asset = get_model_asset(paths, asset_id, include_details=False)
            if not asset:
                return None
            asset_id = asset["id"]
            assets = index.setdefault("assets", {})
            existing = get_user_record(index, asset_id)
            if asset.get("is_imported") and existing.get("source_type") != SOURCE_IMPORTED:
                return None
            require_controlled_root(paths, paths.model_asset_thumbnail_folder, "invalid_cover_target")

            candidates = set(cover_variant_paths(paths, asset_id))
            record_cover = resolve_workspace_relative_path(paths, existing.get("cover_path"))
            if record_cover:
                candidates.add(record_cover)
            for candidate in candidates:
                if not os.path.lexists(candidate):
                    continue
                real_candidate = os.path.realpath(candidate)
                if not is_controlled_path(paths, real_candidate, paths.model_asset_thumbnail_folder):
                    raise ModelAssetServiceError("Invalid existing cover path", "invalid_cover_target", 409)
                backup = f"{candidate}.backup-{uuid.uuid4().hex}"
                os.replace(candidate, backup)
                backups.append((candidate, backup))

            record = dict(existing)
            record.pop("cover_path", None)
            record.setdefault("source_type", SOURCE_IMPORTED if asset.get("is_imported") else SOURCE_GENERATED)
            if asset.get("is_imported"):
                carry_imported_record_fields(existing, record, IMPORTED_PROFILE_KEYS)
            record["asset_id"] = asset_id
            record["cover_status"] = THUMBNAIL_PENDING
            record["cover_kind"] = THUMBNAIL_SYSTEM
            record["updated_at"] = utc_now_iso()
            assets[asset_id] = record
            if asset.get("is_imported"):
                updated_asset = build_imported_asset(paths, asset_id, record, include_details=False)
            else:
                files = collect_supported_files(paths.output_folder, asset_id) if is_controlled_root(paths, paths.output_folder) else {}
                updated_asset = (
                    build_generated_asset(paths, asset_id, files, record, include_details=False)
                    if files
                    else build_unavailable_generated_asset(paths, asset_id, record, asset)
                )
            update_catalog_asset(index, updated_asset)
            write_asset_index(paths, index)
    except ModelAssetServiceError:
        for original, backup in reversed(backups):
            try:
                if os.path.exists(backup):
                    os.replace(backup, original)
            except OSError:
                pass
        raise
    except Exception as exc:
        for original, backup in reversed(backups):
            try:
                if os.path.exists(backup):
                    os.replace(backup, original)
            except OSError:
                pass
        raise ModelAssetServiceError(
            "Cover could not be refreshed",
            "cover_write_failed",
        ) from exc

    for _, backup in backups:
        try:
            if os.path.isfile(backup):
                os.remove(backup)
        except OSError:
            pass
    return get_model_asset(paths, asset_id, include_details=True)


def delete_model_asset(paths, asset_id):
    with _INDEX_LOCK:
        index = read_asset_index(paths)
        asset = get_model_asset(paths, asset_id, include_details=True)
        if not asset:
            return False
        asset_id = asset["id"]
        record = get_user_record(index, asset_id)
        if asset.get("is_imported"):
            if record.get("source_type") != SOURCE_IMPORTED:
                return False
            model_path = resolve_workspace_relative_path(paths, record.get("model_path"))
            if model_path and not is_controlled_path(paths, model_path, paths.model_asset_import_folder):
                raise ModelAssetServiceError(
                    "Imported model path is outside the controlled directory",
                    "model_asset_path_invalid",
                    409,
                )

            delete_paths = []
            if model_path and os.path.lexists(model_path):
                delete_paths.append(model_path)
            cover_path = resolve_workspace_relative_path(paths, record.get("cover_path"))
            if cover_path:
                delete_paths.append(cover_path)
            delete_paths.extend(cover_variant_paths(paths, asset_id))
            seen = set()
            for path in delete_paths:
                normalized = os.path.normcase(os.path.abspath(path))
                if normalized in seen or not os.path.lexists(path):
                    continue
                seen.add(normalized)
                if path == model_path:
                    valid = is_controlled_path(paths, os.path.realpath(path), paths.model_asset_import_folder)
                else:
                    valid = is_controlled_path(paths, os.path.realpath(path), paths.model_asset_thumbnail_folder)
                if not valid:
                    raise ModelAssetServiceError(
                        "Model asset delete path is outside controlled roots",
                        "model_asset_path_invalid",
                        409,
                    )
                try:
                    os.remove(path)
                except OSError as exc:
                    raise ModelAssetServiceError(
                        "Model asset file could not be deleted",
                        "model_asset_delete_failed",
                        409,
                    ) from exc
            index.get("assets", {}).pop(asset_id, None)
            remove_catalog_asset(index, asset_id)
            write_asset_index(paths, index)
            return True

        require_controlled_root(paths, paths.output_folder, "model_asset_path_invalid")
        for extension in SUPPORTED_MODEL_EXTENSIONS:
            candidate = os.path.join(paths.output_folder, asset_id + extension)
            if os.path.lexists(candidate) and not is_controlled_path(
                paths,
                os.path.realpath(candidate),
                paths.output_folder,
            ):
                raise ModelAssetServiceError(
                    "Generated model path is outside the controlled output directory",
                    "model_asset_path_invalid",
                    409,
                )
        for cover_path in cover_variant_paths(paths, asset_id):
            if not os.path.lexists(cover_path):
                continue
            if not is_controlled_path(paths, os.path.realpath(cover_path), paths.model_asset_thumbnail_folder):
                raise ModelAssetServiceError(
                    "Generated model cover path is outside the controlled directory",
                    "model_asset_path_invalid",
                    409,
                )
            try:
                os.remove(cover_path)
            except OSError as exc:
                raise ModelAssetServiceError(
                    "Generated model cover could not be deleted",
                    "model_asset_delete_failed",
                    409,
                ) from exc
        try:
            model_gallery.delete_gallery_item(paths, asset_id)
        except (OSError, ValueError) as exc:
            raise ModelAssetServiceError(
                "Generated model could not be deleted",
                "model_asset_delete_failed",
                409,
            ) from exc
        if asset_id in index.get("assets", {}):
            index["assets"].pop(asset_id, None)
        remove_catalog_asset(index, asset_id)
        write_asset_index(paths, index)
    return True


def resolve_asset_source_files(paths, asset_id):
    """从受控目录直接反查资产的真实模型文件，避免从对外 URL 逆向拼路径。"""
    index = read_asset_index(paths)
    record = get_user_record(index, asset_id)
    if record.get("source_type") == SOURCE_IMPORTED:
        if not is_controlled_root(paths, paths.model_asset_import_folder):
            return {}
        model_path = resolve_workspace_relative_path(paths, record.get("model_path"))
        asset_format = normalize_format(record.get("format")) or (
            format_for_path(model_path) if model_path else None
        )
        if (
            model_path
            and asset_format
            and is_controlled_path(paths, model_path, paths.model_asset_import_folder)
            and os.path.isfile(model_path)
        ):
            return {asset_format: model_path}
        return {}

    generated_asset_id = model_gallery.normalize_model_item_id(asset_id)
    if not generated_asset_id or not is_controlled_root(paths, paths.output_folder):
        return {}
    return collect_supported_files(paths.output_folder, generated_asset_id)


def resolve_download_file(paths, asset_id, fmt=None):
    asset = get_model_asset(paths, asset_id, include_details=False)
    if not asset:
        return None

    files = resolve_asset_source_files(paths, asset["id"])
    if not files:
        return None

    requested_format = normalize_format(fmt) or select_primary_format(files)
    path = files.get(requested_format) or files.get(select_primary_format(files))
    expected_root = paths.model_asset_import_folder if asset.get("is_imported") else paths.output_folder
    if (
        not path
        or not is_controlled_path(paths, path, expected_root)
        or not os.path.isfile(path)
    ):
        return None

    extension = os.path.splitext(path)[1].lower()
    display_name = str(asset.get("name") or "").strip()
    metadata = {"display_name": display_name} if display_name else None
    download_name = model_gallery.make_model_download_name(
        paths,
        asset["id"],
        extension,
        metadata=metadata,
    )
    return path, download_name


def normalize_batch_asset_ids(asset_ids):
    """校验、去重并限制模型资产批量操作 ID。"""
    if not isinstance(asset_ids, list):
        raise ModelAssetServiceError(
            "asset_ids must be an array",
            "invalid_model_asset_ids",
            400,
        )

    normalized = []
    seen = set()
    for raw_asset_id in asset_ids:
        asset_id = str(raw_asset_id or "").strip()
        if not asset_id or asset_id in seen:
            continue
        seen.add(asset_id)
        normalized.append(asset_id)

    if not normalized:
        raise ModelAssetServiceError(
            "asset_ids is required",
            "invalid_model_asset_ids",
            400,
        )
    if len(normalized) > MAX_BATCH_OPERATION_ASSETS:
        raise ModelAssetServiceError(
            f"At most {MAX_BATCH_OPERATION_ASSETS} model assets can be processed at once",
            "model_asset_batch_too_large",
            400,
        )
    return normalized


def get_model_asset_download_folder(paths):
    """返回 workspace 内受控的临时模型下载目录。"""
    folder = os.path.realpath(os.path.join(os.path.dirname(paths.model_asset_index_file), "downloads"))
    if not is_real_path_inside(folder, paths.workspace_folder):
        raise ModelAssetServiceError(
            "Model asset download directory is outside the workspace",
            "model_asset_download_path_invalid",
            409,
        )
    return folder


def cleanup_expired_model_asset_downloads(paths, max_age_seconds=MODEL_ASSET_DOWNLOAD_MAX_AGE_SECONDS):
    """清理中断请求遗留的过期模型下载归档。"""
    folder = get_model_asset_download_folder(paths)
    if not os.path.isdir(folder):
        return

    cutoff = datetime.datetime.now().timestamp() - max_age_seconds
    try:
        entries = os.listdir(folder)
    except OSError:
        return

    for filename in entries:
        is_prepared = re.fullmatch(r"model-assets-[0-9a-f]{32}\.zip", filename)
        is_incomplete = filename.startswith("model-assets-temp-") and filename.endswith(".zip")
        if not is_prepared and not is_incomplete:
            continue
        path = os.path.realpath(os.path.join(folder, filename))
        if not is_real_path_inside(path, folder):
            continue
        try:
            if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                os.remove(path)
        except OSError:
            pass


def make_unique_model_archive_name(filename, used_names):
    """为 ZIP 内模型文件生成无路径且不覆盖的名称。"""
    basename = os.path.basename(str(filename or "").replace("\\", "/")) or "model"
    stem, extension = os.path.splitext(basename)
    candidate = basename
    suffix = 2
    while candidate.casefold() in used_names:
        candidate = f"{stem}-{suffix}{extension}"
        suffix += 1
    used_names.add(candidate.casefold())
    return candidate


def _prepare_model_asset_download(paths, asset_ids, preferred_format=None):
    normalized_ids = normalize_batch_asset_ids(asset_ids)
    folder = get_model_asset_download_folder(paths)
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise ModelAssetServiceError(
            "Model asset download directory is unavailable",
            "model_asset_download_unavailable",
            409,
        ) from exc
    cleanup_expired_model_asset_downloads(paths)

    resolved_files = []
    failed = []
    total_bytes = 0
    for asset_id in normalized_ids:
        try:
            resolved = resolve_download_file(paths, asset_id, preferred_format)
            if not resolved:
                failed.append({"id": asset_id, "code": "model_asset_file_not_found"})
                continue
            path, filename = resolved
            size = os.path.getsize(path)
            resolved_files.append((asset_id, path, filename))
            total_bytes += size
        except (OSError, ModelAssetServiceError) as exc:
            failed.append({
                "id": asset_id,
                "code": getattr(exc, "code", "model_asset_download_failed"),
            })

    if not resolved_files:
        raise ModelAssetServiceError(
            "No downloadable model assets found",
            "model_asset_download_empty",
            404,
        )

    try:
        free_bytes = shutil.disk_usage(folder).free
    except OSError as exc:
        raise ModelAssetServiceError(
            "Model asset download storage cannot be inspected",
            "model_asset_download_unavailable",
            409,
        ) from exc
    if total_bytes + MODEL_ASSET_DOWNLOAD_DISK_RESERVE_BYTES > free_bytes:
        raise ModelAssetServiceError(
            "There is not enough free space to prepare the model download",
            "model_asset_download_insufficient_space",
            507,
        )

    download_id = uuid.uuid4().hex
    fd, zip_path = tempfile.mkstemp(prefix="model-assets-temp-", suffix=".zip", dir=folder)
    os.close(fd)
    final_path = os.path.join(folder, f"model-assets-{download_id}.zip")
    added_count = 0
    used_names = set()

    try:
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for asset_id, path, filename in resolved_files:
                try:
                    archive_name = make_unique_model_archive_name(filename, used_names)
                    archive.write(path, archive_name)
                    added_count += 1
                except (OSError, ModelAssetServiceError) as exc:
                    failed.append({
                        "id": asset_id,
                        "code": getattr(exc, "code", "model_asset_download_failed"),
                    })

        if added_count == 0:
            raise ModelAssetServiceError(
                "No downloadable model assets found",
                "model_asset_download_empty",
                404,
            )
        os.replace(zip_path, final_path)
    except ModelAssetServiceError:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except OSError:
            pass
        raise
    except Exception as exc:
        try:
            if os.path.exists(zip_path):
                os.remove(zip_path)
        except OSError:
            pass
        raise ModelAssetServiceError(
            "Model asset archive could not be created",
            "model_asset_download_failed",
        ) from exc

    timestamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    return {
        "download_id": download_id,
        "download_url": f"/api/model-asset-downloads/{download_id}",
        "download_name": f"sharp-gui-models-{timestamp}.zip",
        "downloaded": added_count,
        "failed": failed,
    }


def prepare_model_asset_download(paths, asset_ids, preferred_format=None):
    """串行准备可原生流式下载的临时模型 ZIP，避免并发占满磁盘。"""
    with _DOWNLOAD_LOCK:
        return _prepare_model_asset_download(paths, asset_ids, preferred_format)


def resolve_prepared_model_asset_download(paths, download_id):
    """仅在受控临时目录内解析一次性模型下载归档。"""
    if not re.fullmatch(r"[0-9a-f]{32}", str(download_id or "")):
        return None
    folder = get_model_asset_download_folder(paths)
    path = os.path.realpath(os.path.join(folder, f"model-assets-{download_id}.zip"))
    if not is_real_path_inside(path, folder) or not os.path.isfile(path):
        return None
    return path


def delete_model_assets(paths, asset_ids):
    """批量删除模型资产并返回逐项成功与失败结果。"""
    normalized_ids = normalize_batch_asset_ids(asset_ids)
    deleted_ids = []
    failed = []

    for asset_id in normalized_ids:
        try:
            if delete_model_asset(paths, asset_id):
                deleted_ids.append(asset_id)
            else:
                failed.append({"id": asset_id, "code": "model_asset_not_found"})
        except ModelAssetServiceError as exc:
            failed.append({"id": asset_id, "code": exc.code})

    return {
        "success": not failed,
        "deleted_ids": deleted_ids,
        "failed": failed,
    }
