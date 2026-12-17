from flask import Blueprint, current_app, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from backend.config import get_video_reconstruction_config
from backend.services import reconstruction_materials, video_reconstruction

bp = Blueprint("video_reconstruction", __name__)


def _enqueue(paths, payload):
    try:
        task = current_app.config["TASK_MANAGER"].enqueue_video_reconstruction(payload)
    except Exception:
        video_reconstruction.cleanup_pending_task(paths, payload)
        raise
    return jsonify({"success": True, "task": task})


@bp.route("/api/video-reconstructions/materials", methods=["POST"])
def create_material_reconstruction():
    """同一场景的多图、视频组合或在已有重建上补拍，始终产出新模型。"""
    paths = current_app.config["PATH_CONTEXT"]
    request.max_content_length = reconstruction_materials.MAX_TOTAL_BYTES + 8 * 1024 ** 2
    request.max_form_parts = reconstruction_materials.MAX_MATERIALS + 24
    try:
        payload, error, status = reconstruction_materials.build_task(
            paths, request.form, request.files.getlist('files'),
        )
    except RequestEntityTooLarge:
        return jsonify({'code': 'video_reconstruction_materials_too_large',
                        'error': 'Too many files or upload size limit exceeded.'}), 413
    if error:
        return jsonify(error), status
    return _enqueue(paths, payload)


@bp.route("/api/video-reconstructions", methods=["POST"])
def create_video_reconstruction():
    """从本地视频创建 3DGS 重建任务。"""
    request_data, error_payload, status_code = video_reconstruction.validate_create_request(
        request.get_json(silent=True) or {},
    )
    if error_payload:
        return jsonify(error_payload), status_code

    paths = current_app.config["PATH_CONTEXT"]
    task_payload, build_error, build_status = video_reconstruction.build_video_task(paths, request_data)
    if build_error:
        return jsonify(build_error), build_status

    return _enqueue(paths, task_payload)


@bp.route("/api/video-reconstructions/upload", methods=["POST"])
def upload_video_reconstruction():
    """从拖入的本地视频文件创建 3DGS 重建任务。"""
    uploaded_file = request.files.get("file")
    request_data, error_payload, status_code = video_reconstruction.validate_upload_request(
        request.form,
        uploaded_file,
    )
    if error_payload:
        return jsonify(error_payload), status_code

    paths = current_app.config["PATH_CONTEXT"]
    task_payload, build_error, build_status = video_reconstruction.build_uploaded_video_task(
        paths,
        request_data,
        uploaded_file,
    )
    if build_error:
        return jsonify(build_error), build_status

    return _enqueue(paths, task_payload)


@bp.route("/api/video-reconstructions/status")
def video_reconstruction_status():
    """返回视频重建默认配置和本机依赖诊断。"""
    return jsonify({
        "config": get_video_reconstruction_config(),
        "dependencies": video_reconstruction.get_dependency_status(
            force=request.args.get("refresh") in {"1", "true", "yes"},
        ),
    })
