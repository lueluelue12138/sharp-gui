import os
import zipfile
from io import BytesIO
from types import SimpleNamespace
from urllib.parse import quote

from backend.routes import photo_gallery as photo_gallery_routes
from backend.services import model_gallery, photo_gallery
from backend.services.photo_gallery import photo_meta_from_path, save_photo_index

from tests.conftest import make_png_bytes, write_config


def test_core_read_apis_return_expected_shapes(client, app):
    auth = client.get("/api/auth/status")
    assert auth.status_code == 200
    auth_payload = auth.get_json()
    assert auth_payload["authenticated"] is True
    assert auth_payload["is_owner"] is True

    paths = app.config["PATH_CONTEXT"]
    model_path = os.path.join(paths.output_folder, "demo.ply")
    with open(model_path, "wb") as f:
        f.write(b"fake-ply")

    gallery = client.get("/api/gallery")
    assert gallery.status_code == 200
    gallery_payload = gallery.get_json()
    assert gallery_payload[0]["id"] == "demo"
    assert gallery_payload[0]["model_url"].startswith("/files/")

    download = client.get("/api/download/demo?format=ply")
    assert download.status_code == 200
    assert download.data == b"fake-ply"

    albums = client.get("/api/photo-albums")
    assert albums.status_code == 200
    assert albums.get_json()['albums'][0]['system'] == 'model-sources'
    assert albums.get_json()['albums'][0]['media_count'] == 0

    tasks = client.get("/api/tasks")
    assert tasks.status_code == 200
    assert tasks.get_json() == {"tasks": [], "has_active": False}

    settings = client.get("/api/settings")
    assert settings.status_code == 200
    settings_payload = settings.get_json()
    assert settings_payload["model_format"] == "spz"
    assert settings_payload["server_instance_id"] == app.config["SERVER_INSTANCE_ID"]
    assert settings_payload["workspace_folder"] == paths.workspace_folder
    assert settings_payload["video_reconstruction"]["default_quality"] == "extreme"

    video_status = client.get("/api/video-reconstructions/status")
    assert video_status.status_code == 200
    assert "dependencies" in video_status.get_json()


def test_restart_api_returns_current_instance_id(client, app, monkeypatch):
    restart_calls = []
    monkeypatch.setattr(
        "backend.routes.settings.restart_process_later",
        lambda: restart_calls.append(True),
    )

    response = client.post("/api/restart")

    assert response.status_code == 200
    assert response.get_json()["server_instance_id"] == app.config["SERVER_INSTANCE_ID"]
    assert restart_calls == [True]


def test_model_assets_api_lists_imports_edits_covers_and_downloads(client, app):
    paths = app.config["PATH_CONTEXT"]
    model_path = os.path.join(paths.output_folder, "demo.ply")
    spz_path = os.path.join(paths.output_folder, "demo.spz")
    with open(model_path, "wb") as f:
        f.write(b"fake-ply")
    with open(spz_path, "wb") as f:
        f.write(b"fake-spz")

    list_response = client.get("/api/model-assets")
    assert list_response.status_code == 200
    payload = list_response.get_json()
    assert payload["total"] == 1
    assert payload["total_size"] == len(b"fake-ply") + len(b"fake-spz")
    assert payload["items"][0]["id"] == "demo"
    assert payload["items"][0]["formats"] == ["spz", "ply"]
    assert payload["items"][0]["default_open_url"].startswith("/files/")
    assert payload["counts"]["generated"] == 1

    detail = client.get("/api/model-assets/demo")
    assert detail.status_code == 200
    detail_payload = detail.get_json()
    assert detail_payload["files"][0]["format"] == "spz"

    imported = client.post(
        "/api/model-assets/import",
        data={"files": (BytesIO(b"imported-ply"), "../Imported Model.ply")},
        content_type="multipart/form-data",
    )
    assert imported.status_code == 200
    imported_payload = imported.get_json()
    assert imported_payload["success"] is True
    imported_asset = imported_payload["assets"][0]
    assert imported_asset["source_type"] == "imported"
    assert imported_asset["default_open_url"].startswith("/files/workspace/model-assets/imports/")
    assert ".." not in imported_asset["default_open_url"]

    asset_id = imported_asset["id"]
    edited = client.post(
        f"/api/model-assets/{asset_id}",
        json={"display_name": "Imported Meadow", "tags": ["scan", "spz"], "note": "Ready"},
    )
    assert edited.status_code == 200
    edited_payload = edited.get_json()
    assert edited_payload["name"] == "Imported Meadow"
    assert edited_payload["tags"] == ["scan", "spz"]

    cover = client.post(
        f"/api/model-assets/{asset_id}/cover",
        data={"cover": (make_png_bytes(), "cover.png")},
        content_type="multipart/form-data",
    )
    assert cover.status_code == 200
    cover_payload = cover.get_json()
    assert cover_payload["thumbnail_state"] == "ready"
    assert cover_payload["thumb_url"].startswith("/files/workspace/model-assets/thumbnails/")

    refreshed_cover = client.post(f"/api/model-assets/{asset_id}/cover/refresh")
    assert refreshed_cover.status_code == 200
    refreshed_payload = refreshed_cover.get_json()
    assert refreshed_payload["thumbnail_state"] == "pending"
    assert refreshed_payload["thumbnail_kind"] == "system"
    assert refreshed_payload["thumb_url"] is None

    download = client.get(f"/api/model-assets/{asset_id}/download?format=ply")
    assert download.status_code == 200
    assert download.data == b"imported-ply"

    legacy_gallery = client.get("/api/gallery")
    assert legacy_gallery.status_code == 200
    assert legacy_gallery.get_json()[0]["id"] == "demo"


def test_model_asset_batch_download_and_delete_report_partial_results(client, app):
    paths = app.config["PATH_CONTEXT"]
    with open(os.path.join(paths.output_folder, "first.ply"), "wb") as file:
        file.write(b"first-model")
    with open(os.path.join(paths.output_folder, "second.ply"), "wb") as file:
        file.write(b"second-model")
    model_gallery.write_model_metadata(paths, "first", {"display_name": "Shared Name"})
    model_gallery.write_model_metadata(paths, "second", {"display_name": "Shared Name"})

    prepared = client.post(
        "/api/model-asset-downloads",
        json={
            "asset_ids": ["first", "second", "missing", "first"],
            "preferred_format": "spz",
        },
    )

    assert prepared.status_code == 200
    payload = prepared.get_json()
    assert payload["downloaded"] == 2
    assert payload["failed"] == [{"id": "missing", "code": "model_asset_file_not_found"}]

    download = client.get(payload["download_url"])
    assert download.status_code == 200
    assert download.mimetype == "application/zip"
    with zipfile.ZipFile(BytesIO(download.data)) as archive:
        assert archive.namelist() == ["Shared Name.ply", "Shared Name-2.ply"]
        assert archive.read("Shared Name.ply") == b"first-model"
        assert archive.read("Shared Name-2.ply") == b"second-model"
        assert all(info.compress_type == zipfile.ZIP_STORED for info in archive.infolist())
    download.close()
    assert client.get(payload["download_url"]).status_code == 404

    deleted = client.post(
        "/api/model-asset-deletions",
        json={"asset_ids": ["first", "missing"]},
    )
    assert deleted.status_code == 200
    delete_payload = deleted.get_json()
    assert delete_payload == {
        "success": False,
        "deleted_ids": ["first"],
        "failed": [{"id": "missing", "code": "model_asset_not_found"}],
    }
    assert not os.path.exists(os.path.join(paths.output_folder, "first.ply"))
    assert os.path.exists(os.path.join(paths.output_folder, "second.ply"))


def test_model_asset_download_uses_unicode_name_and_rejects_generated_traversal(client, app):
    paths = app.config["PATH_CONTEXT"]
    model_id = "img-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    with open(os.path.join(paths.output_folder, f"{model_id}.ply"), "wb") as file:
        file.write(b"generated-ply")
    model_gallery.write_model_metadata(
        paths,
        model_id,
        {
            "display_name": "测试图片",
            "source_media_type": "image",
            "source_name": "测试图片.jpg",
        },
    )

    generated = client.get(f"/api/model-assets/{model_id}/download?format=ply")

    assert generated.status_code == 200
    assert generated.data == b"generated-ply"
    assert f"filename*=UTF-8''{quote('测试图片.ply')}" in generated.headers["Content-Disposition"]

    imported = client.post(
        "/api/model-assets/import",
        data={"files": (BytesIO(b"imported-ply"), r"..\导入模型.PLY")},
        content_type="multipart/form-data",
    )
    assert imported.status_code == 200
    imported_asset = imported.get_json()["assets"][0]
    assert imported_asset["name"] == "导入模型"
    assert imported_asset["source_name"] == "导入模型.PLY"
    assert imported_asset["files"][0]["filename"].endswith(".ply")

    imported_download = client.get(
        f"/api/model-assets/{imported_asset['id']}/download?format=ply",
    )
    assert imported_download.status_code == 200
    assert f"filename*=UTF-8''{quote('导入模型.ply')}" in (
        imported_download.headers["Content-Disposition"]
    )

    edited = client.patch(
        f"/api/model-assets/{imported_asset['id']}",
        json={"display_name": "收藏 模型"},
    )
    assert edited.status_code == 200
    edited_download = client.get(
        f"/api/model-assets/{imported_asset['id']}/download?format=ply",
    )
    assert f"filename*=UTF-8''{quote('收藏 模型.ply')}" in (
        edited_download.headers["Content-Disposition"]
    )

    with open(os.path.join(paths.workspace_folder, "outside.ply"), "wb") as file:
        file.write(b"outside-ply")
    escaped = client.get("/api/model-assets/..%5Coutside/download?format=ply")
    assert escaped.status_code == 404
    assert escaped.get_json()["code"] == "model_asset_file_not_found"


def test_model_asset_import_rejects_oversized_request_before_parsing(client, monkeypatch):
    monkeypatch.setattr(
        "backend.services.model_assets.MAX_IMPORT_REQUEST_BYTES",
        1,
    )

    response = client.post(
        "/api/model-assets/import",
        data={"files": (BytesIO(b"model"), "scan.ply")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 413
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["code"] == "import_request_too_large"
    assert payload["assets"] == []
    assert payload["failed"][0]["code"] == "import_request_too_large"


def test_model_asset_all_failed_import_has_stable_top_level_error(client):
    response = client.post(
        "/api/model-assets/import",
        data={"files": (BytesIO(b"text"), "notes.txt")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 400
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["assets"] == []
    assert payload["code"] == "unsupported_format"
    assert payload["error"]
    assert payload["failed"] == [{
        "filename": "notes.txt",
        "code": "unsupported_format",
        "error": "Unsupported model format",
    }]


def test_model_asset_cover_rejects_oversized_request_before_parsing(client, monkeypatch):
    monkeypatch.setattr(
        "backend.services.model_assets.MAX_COVER_REQUEST_BYTES",
        1,
    )

    response = client.post(
        "/api/model-assets/missing/cover",
        data={"cover": (BytesIO(b"image"), "cover.png")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 413
    assert response.get_json() == {
        "error": "Cover image is too large",
        "code": "cover_too_large",
    }


def test_export_missing_model_returns_json_error(client):
    response = client.get("/api/export/missing")
    assert response.status_code == 404
    assert response.get_json() == {"error": "Model not found"}


def test_photo_album_media_api_lists_videos_and_supports_range(client, app, config_file, workspace):
    album_dir = workspace / "album"
    album_dir.mkdir()
    video_path = album_dir / "小米办公Pro20260212-180739.mkv"
    video_path.write_bytes(b"0123456789")
    write_config(
        config_file,
        {
            "workspace_folder": str(workspace),
            "model_format": "spz",
            "access_control": {
                "enabled": False,
                "password_hash": "",
                "session_secret": "test-secret",
                "session_days": 30,
                "allow_localhost_bypass": True,
                "allow_remote_generation": False,
                "session_version": 1,
                "lan_bind_enabled": True,
            },
            "video_reconstruction": {
                "default_quality": "high",
                "default_engine": "auto",
                "vram_budget": "8gb",
                "keep_intermediate_files": False,
            },
            "photo_gallery_roots": [{"id": "album1", "name": "Album", "path": str(album_dir), "enabled": True}],
        },
    )

    albums = client.get("/api/photo-albums")
    assert albums.status_code == 200
    album_payload = albums.get_json()["albums"][1]
    assert album_payload["scan_status"] in {"needs_index", "idle"}

    scan = client.post("/api/photo-albums/album1/scan")
    assert scan.status_code == 200
    assert scan.get_json()["success"] is True

    albums = client.get("/api/photo-albums")
    assert albums.status_code == 200
    album_payload = albums.get_json()["albums"][1]
    assert album_payload["media_count"] == 1
    assert album_payload["video_count"] == 1
    assert album_payload["photo_count"] == 0
    assert album_payload["cover_thumb_url"].startswith("/api/video-poster/")

    list_response = client.get("/api/photo-albums/album1/photos?type=video")
    assert list_response.status_code == 200
    payload = list_response.get_json()
    assert payload["total"] == 1
    assert payload["media_counts"] == {"all": 1, "image": 0, "photo": 0, "video": 1}
    item = payload["items"][0]
    assert item["media_type"] == "video"
    assert item["name"] == "小米办公Pro20260212-180739.mkv"
    assert item["poster_url"].startswith("/api/video-poster/")
    assert item["playback_url"].startswith("/api/video-play/")
    assert item["playback_url"].endswith("%E5%B0%8F%E7%B1%B3%E5%8A%9E%E5%85%ACPro20260212-180739.mkv")
    assert item["download_url"].endswith("?download=1")
    assert item["mime_type"] == "video/x-matroska"

    poster = client.get(item["poster_url"])
    assert poster.status_code == 404
    assert poster.get_json() == {"error": "Video poster not available"}

    range_response = client.get(item["playback_url"], headers={"Range": "bytes=0-3"})
    assert range_response.status_code == 206
    assert range_response.data == b"0123"
    assert range_response.headers["Content-Type"].startswith("video/x-matroska")
    assert range_response.headers["Accept-Ranges"] == "bytes"
    assert client.get(item["playback_url"], headers={"Range": "bytes=-2"}).data == b"89"
    assert client.get(item["playback_url"], headers={"Range": "bytes=10-"}).status_code == 416
    stale = client.get(item["playback_url"], headers={"Range": "bytes=2-", "If-Range": '"stale"'})
    assert stale.status_code == 200 and stale.data == video_path.read_bytes()

    download = client.get(item["download_url"])
    assert download.status_code == 200
    assert "attachment" in download.headers["Content-Disposition"]


def test_mkv_eac3_preview_streams_aac_audio_without_cache(
    client,
    app,
    config_file,
    workspace,
    monkeypatch,
):
    album_dir = workspace / "album"
    album_dir.mkdir()
    video_path = album_dir / "movie.mkv"
    video_path.write_bytes(b"original-mkv")
    write_config(
        config_file,
        {
            "workspace_folder": str(workspace),
            "access_control": {
                "enabled": False,
                "password_hash": "",
                "session_secret": "test-secret",
                "session_days": 30,
                "allow_localhost_bypass": True,
                "allow_remote_generation": False,
                "session_version": 1,
                "lan_bind_enabled": True,
            },
            "photo_gallery_roots": [
                {
                    "id": "album1",
                    "name": "Album",
                    "path": str(album_dir),
                    "enabled": True,
                },
            ],
        },
    )
    paths = app.config["PATH_CONTEXT"]
    meta = photo_meta_from_path({"id": "album1", "path": str(album_dir)}, str(video_path))
    meta.update({
        "duration": 60.0,
        "width": 1920,
        "height": 1080,
        "video_codec": "hevc",
        "audio_codec": "eac3",
    })
    save_photo_index(paths, {"photos": {meta["id"]: meta}})

    commands = []

    class FakeProcess:
        def __init__(self):
            self.stdout = BytesIO(b"aac-stream")

        def poll(self):
            return 0

    def fake_popen(command, **_kwargs):
        commands.append(command)
        return FakeProcess()

    monkeypatch.setattr(photo_gallery, "get_optional_command", lambda _name: "ffmpeg")
    monkeypatch.setattr(
        photo_gallery_routes,
        "subprocess",
        SimpleNamespace(
            Popen=fake_popen,
            PIPE=object(),
            DEVNULL=object(),
            CREATE_NO_WINDOW=0,
        ),
    )

    item = photo_gallery.build_photo_item(paths, meta)
    assert item["playback_url"].endswith("/movie.mkv")
    assert item["audio_stream_url"].endswith("/movie.aac?audio=1")
    assert item["mime_type"] == "video/x-matroska"

    response = client.get(f"{item['audio_stream_url']}&start=12.5")
    assert response.status_code == 200
    assert response.data == b"aac-stream"
    assert response.headers["Content-Type"].startswith("audio/aac")
    assert "no-store" in response.headers["Cache-Control"]
    assert len(commands) == 1
    assert commands[0][commands[0].index("-c:a") + 1] == "aac"
    assert commands[0][commands[0].index("-ss") + 1] == "12.500"
    assert "-re" not in commands[0]
    assert commands[0][commands[0].index("-readrate") + 1] == "1.1"
    assert commands[0][commands[0].index("-readrate_initial_burst") + 1] == "12"
    assert commands[0][commands[0].index("-readrate_catchup") + 1] == "1.5"
    assert commands[0][commands[0].index("-flush_packets") + 1] == "1"
    assert commands[0][commands[0].index("-f") + 1] == "adts"
    assert commands[0][-1] == "pipe:1"
    assert video_path.read_bytes() == b"original-mkv"


def test_gallery_remux_is_only_for_compatible_video_and_releases_cancelled_stream(
    client, app, config_file, workspace, monkeypatch,
):
    album = {"id": "stream", "path": str(workspace)}
    write_config(config_file, {"workspace_folder": str(workspace), "photo_gallery_roots": [album]})
    path = workspace / "movie.mkv"
    path.write_bytes(b"original")
    meta = photo_meta_from_path(album, str(path))
    meta.update(duration=500.1, width=1920, height=1080, video_codec="h264", audio_codec="dts")
    paths = app.config["PATH_CONTEXT"]
    save_photo_index(paths, {"photos": {meta["id"]: meta}})
    item = photo_gallery.build_photo_item(paths, meta)
    url = item["remux_url"]
    assert url == item["playback_url"] + "?remux=1"
    assert "remux_url" not in photo_gallery.build_photo_item(paths, dict(meta, audio_codec="aac"))
    assert "remux_url" not in photo_gallery.build_photo_item(paths, dict(meta, name="movie.mp4"))
    assert client.get(item["download_url"] + "&remux=1").data == b"original"
    assert client.get(item["playback_url"], headers={"Range": "bytes=3-"}).data == b"ginal"
    for start in ("-1", "nan", "inf", "abc", "500.1"):
        assert client.get(url + "&start=" + start).status_code == 400

    commands = []
    terminated = []

    def spawn(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(
            stdout=BytesIO(b"x" * 100_000), poll=lambda: None,
            terminate=lambda: terminated.append(True), wait=lambda timeout: 0,
        )

    monkeypatch.setattr(photo_gallery, "get_optional_command", lambda name: "ffmpeg")
    monkeypatch.setattr(photo_gallery_routes.subprocess, "Popen", spawn)
    assert client.head(url).status_code == 200 and not commands
    for _ in range(5):
        response = client.get(url + "&start=125.5", buffered=False)
        assert response.mimetype == "video/mp4" and "no-store" in response.headers["Cache-Control"]
        command = commands[-1]
        assert command[command.index("-ss") + 1] == "125.500"
        assert command[command.index("-c:v") + 1] == "copy"
        assert command[command.index("-c:a") + 1] == "aac"
        assert next(response.response) == b"x" * 65536
        response.close()
    assert len(terminated) == 5
    path.unlink()
    assert client.get(url).status_code == 404


def test_video_reconstruction_api_rejects_invalid_and_missing_dependencies(client, app, config_file, workspace, monkeypatch):
    album_dir = workspace / "album"
    album_dir.mkdir()
    image_path = album_dir / "image.jpg"
    video_path = album_dir / "clip.mp4"
    image_path.write_bytes(b"fake-image")
    video_path.write_bytes(b"fake-video")
    write_config(
        config_file,
        {
            "workspace_folder": str(workspace),
            "model_format": "spz",
            "access_control": {
                "enabled": False,
                "password_hash": "",
                "session_secret": "test-secret",
                "session_days": 30,
                "allow_localhost_bypass": True,
                "allow_remote_generation": False,
                "session_version": 1,
                "lan_bind_enabled": True,
            },
            "video_reconstruction": {
                "default_quality": "high",
                "default_engine": "auto",
                "vram_budget": "8gb",
                "keep_intermediate_files": False,
            },
            "photo_gallery_roots": [{"id": "album1", "name": "Album", "path": str(album_dir), "enabled": True}],
        },
    )
    paths = app.config["PATH_CONTEXT"]
    image_meta = photo_meta_from_path({"id": "album1", "path": str(album_dir)}, str(image_path))
    video_meta = photo_meta_from_path({"id": "album1", "path": str(album_dir)}, str(video_path))
    save_photo_index(paths, {"photos": {image_meta["id"]: image_meta, video_meta["id"]: video_meta}})

    photo_response = client.post("/api/video-reconstructions", json={"video_id": image_meta["id"]})
    assert photo_response.status_code == 404
    assert photo_response.get_json()["code"] == "video_reconstruction_source_unavailable"

    monkeypatch.setattr("backend.services.video_reconstruction.check_dependencies", lambda: {
        "required": {"available": False, "tools": [], "message": "missing"},
        "brush": {"available": False, "tools": [], "message": "missing"},
        "summary": {
            "available": False,
            "brush_available": False,
        },
    })
    missing_response = client.post("/api/video-reconstructions", json={"video_id": video_meta["id"]})
    assert missing_response.status_code == 409
    assert missing_response.get_json()["code"] == "video_reconstruction_dependency_missing"


def test_video_reconstruction_api_queues_without_exposing_paths(client, app, config_file, workspace, monkeypatch):
    album_dir = workspace / "album"
    album_dir.mkdir()
    video_path = album_dir / "clip.mp4"
    video_path.write_bytes(b"fake-video")
    write_config(
        config_file,
        {
            "workspace_folder": str(workspace),
            "model_format": "spz",
            "access_control": {
                "enabled": False,
                "password_hash": "",
                "session_secret": "test-secret",
                "session_days": 30,
                "allow_localhost_bypass": True,
                "allow_remote_generation": False,
                "session_version": 1,
                "lan_bind_enabled": True,
            },
            "video_reconstruction": {
                "default_quality": "high",
                "default_engine": "auto",
                "vram_budget": "8gb",
                "keep_intermediate_files": False,
            },
            "photo_gallery_roots": [{"id": "album1", "name": "Album", "path": str(album_dir), "enabled": True}],
        },
    )
    paths = app.config["PATH_CONTEXT"]
    video_meta = photo_meta_from_path({"id": "album1", "path": str(album_dir)}, str(video_path))
    save_photo_index(paths, {"photos": {video_meta["id"]: video_meta}})
    monkeypatch.setattr("backend.services.video_reconstruction.check_dependencies", lambda: {
        "required": {"available": True, "tools": [], "message": None},
        "brush": {"available": True, "tools": [], "message": None},
        "summary": {
            "available": True,
            "brush_available": True,
        },
    })

    response = client.post("/api/video-reconstructions", json={
        "video_id": video_meta["id"],
        "mode": "object",
        "quality": "custom",
        "custom_options": {
            "frame_count": 600,
            "max_num_iterations": 35000,
            "max_resolution": 1920,
            "matching_method": "sequential",
        },
        "engine": "auto",
        "output_name": "clip",
    })

    assert response.status_code == 200
    task = response.get_json()["task"]
    assert task["kind"] == "video_3dgs"
    assert task["source_media_id"] == video_meta["id"]
    assert task["mode"] == "object"
    assert task["quality"] == "custom"
    assert task["custom_options"]["frame_count"] == 600
    assert task["custom_options"]["matching_method"] == "sequential"
    assert task["resolved_engine"] == "brush"
    assert task["vram_budget"] == "8gb"
    assert "source_video_path" not in task
    assert "output_path" not in task

    tasks = client.get("/api/tasks").get_json()["tasks"]
    assert tasks[0]["id"] == task["id"]
    assert "source_video_path" not in tasks[0]


def test_video_reconstruction_upload_queues_same_name_without_exposing_paths(client, app, monkeypatch):
    monkeypatch.setattr("backend.services.video_reconstruction.check_dependencies", lambda: {
        "required": {"available": True, "tools": [], "message": None},
        "brush": {"available": True, "tools": [], "message": None},
        "summary": {
            "available": True,
            "brush_available": True,
        },
    })

    response = client.post(
        "/api/video-reconstructions/upload",
        data={
            "file": (BytesIO(b"video"), "clip.mkv"),
            "mode": "auto",
            "quality": "high",
            "engine": "auto",
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 200
    task = response.get_json()["task"]
    assert task["kind"] == "video_3dgs"
    assert task["filename"] == "clip.ply"
    assert task["output_name"] == "clip"
    assert task["source_name"] == "clip.mkv"
    assert "source_media_id" not in task
    assert "source_video_path" not in task
    stored_task = app.config["TASK_MANAGER"].task_status[task["id"]]
    assert stored_task["source_mime_type"] == "video/x-matroska"
