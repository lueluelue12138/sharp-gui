import json
import shutil
import subprocess

import pytest

from backend.services import photo_gallery


def test_metadata_uses_video_track_not_embedded_cover(monkeypatch):
    data = {'streams': [
        {'codec_type': 'video', 'codec_name': 'mjpeg', 'width': 320, 'disposition': {'attached_pic': 1}},
        {'codec_type': 'video', 'codec_name': 'h264', 'width': 3840, 'height': 2160},
        {'codec_type': 'audio', 'codec_name': 'dts'},
    ], 'format': {'duration': '7200.10'}}
    monkeypatch.setattr(photo_gallery, 'get_optional_command', lambda name: 'ffprobe')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: subprocess.CompletedProcess([], 0, json.dumps(data)))
    meta = photo_gallery.probe_video_metadata('movie.mkv')
    assert (meta['width'], meta['height'], meta['audio_codec']) == (3840, 2160, 'dts')
    assert meta['duration'] == 7200.1


def test_remux_preserves_video_packets_and_seek_timeline(tmp_path):
    ffmpeg = shutil.which('ffmpeg')
    ffprobe = shutil.which('ffprobe')
    if not ffmpeg or not ffprobe:
        pytest.skip('Requires FFmpeg and ffprobe')
    encoders = subprocess.check_output([ffmpeg, '-hide_banner', '-encoders'])
    if b'libx264 ' not in encoders:
        pytest.skip('Requires libx264')
    options = subprocess.check_output([ffmpeg, '-hide_banner', '-h', 'full'])
    if b'readrate_catchup' not in options:
        pytest.skip('FFmpeg lacks the gallery readrate options')

    source = tmp_path / 'long gop.mkv'
    subprocess.run([
        ffmpeg, '-nostdin', '-v', 'error',
        '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=25',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000',
        '-t', '9', '-c:v', 'libx264', '-g', '100', '-sc_threshold', '0', '-c:a', 'ac3', str(source),
    ], check=True, timeout=15)
    meta = photo_gallery.probe_video_metadata(str(source))
    assert meta['width'] == 320 and meta['audio_codec'] == 'ac3'

    def inspect_media(path, data=None):
        return json.loads(subprocess.check_output([
            ffprobe, '-v', 'error', '-show_data_hash', 'sha256', '-show_entries',
            'stream=codec_name,width,height:packet=stream_index,pts_time,flags,data_hash',
            '-of', 'json', path,
        ], input=data, timeout=10))

    original = inspect_media(str(source))
    packets = [p for p in original['packets'] if p['stream_index'] == 0]
    for start in (6.3, 0):
        command = photo_gallery.build_browser_remux_command(str(source), start)
        remuxed = inspect_media('pipe:0', subprocess.check_output(command, timeout=12))
        assert [s['codec_name'] for s in remuxed['streams']] == ['h264', 'aac']
        video = [p for p in remuxed['packets'] if p['stream_index'] == 0]
        audio = [p for p in remuxed['packets'] if p['stream_index'] == 1]
        assert 'K' in video[0]['flags']
        assert len(video) == (125 if start else 225)
        for old, new in zip(packets[-len(video):], video):
            assert new['data_hash'] == old['data_hash']
            assert float(new['pts_time']) - 1 == pytest.approx(float(old['pts_time']), abs=0.002)
        assert abs(float(video[0]['pts_time']) - float(audio[0]['pts_time'])) < 0.2
        assert abs(float(video[-1]['pts_time']) - float(audio[-1]['pts_time'])) < 0.2
