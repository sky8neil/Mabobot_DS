import io
import json
import logging
import shutil
import subprocess
import types
from pathlib import Path

import httpx
import pytest
from PIL import Image

from app.services import video_generation_service as service

CONFIG = {
    "base_url": "https://api.example.test/v1",
    "model": "video-model",
    "api_key": "test-key",
}


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe not available")
    root = tmp_path_factory.mktemp("video-media")

    landscape = root / "landscape.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=red:s=320x240:d=0.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(landscape),
        ],
        check=True,
    )
    portrait = root / "portrait.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=blue:s=240x320:d=0.2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-y",
            str(portrait),
        ],
        check=True,
    )
    audio = root / "audio.mp4"
    subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.2",
            "-c:a",
            "aac",
            "-y",
            str(audio),
        ],
        check=True,
    )
    return {
        "ffmpeg": ffmpeg,
        "ffprobe": ffprobe,
        "landscape": landscape.read_bytes(),
        "portrait": portrait.read_bytes(),
        "audio": audio.read_bytes(),
    }


@pytest.fixture(autouse=True)
def media_tools(monkeypatch):
    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        pytest.skip("ffmpeg/ffprobe not available")
    monkeypatch.setattr(service, "_resolve_media_tools", lambda: (ffmpeg, ffprobe))


class FakeClock:
    def __init__(self, start=1000.0):
        self.now = start
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds

    def advance(self, seconds):
        self.now += seconds


def use_fake_clock(monkeypatch, clock):
    monkeypatch.setattr(
        service,
        "time",
        types.SimpleNamespace(monotonic=clock.monotonic, sleep=clock.sleep),
    )


def install_transport(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_client = httpx.Client

    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(service.httpx, "Client", factory)


def make_api_handler(
    *,
    video_bytes=b"",
    post_hook=None,
    poll_hook=None,
    download_hook=None,
):
    state = {"posts": 0, "polls": 0, "downloads": 0, "requests": []}

    def handler(request):
        state["requests"].append(request)
        if request.method == "POST" and request.url.path.endswith("/videos"):
            state["posts"] += 1
            if post_hook is not None:
                return post_hook(request, state)
            return httpx.Response(200, json={"id": "job-1", "status": "queued"})
        if request.method == "GET" and request.url.path.endswith("/videos/job-1"):
            state["polls"] += 1
            if poll_hook is not None:
                return poll_hook(request, state)
            return httpx.Response(
                200,
                json={
                    "id": "job-1",
                    "status": "completed",
                    "result": {
                        "url": "https://cdn.example.test/video.mp4",
                        "filename": "video.mp4",
                    },
                },
            )
        if request.method == "GET" and request.url.path.endswith("/video.mp4"):
            state["downloads"] += 1
            if download_hook is not None:
                return download_hook(request, state)
            return httpx.Response(
                200,
                headers={"content-type": "video/mp4"},
                content=video_bytes,
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    return handler, state


def make_request(**overrides):
    values = {
        "prompt": "一只猫",
        "seconds": 4,
        "size": "320x240",
        "timeout": 1200,
    }
    values.update(overrides)
    return service.VideoRequest(**values)


def probe_dimensions(ffprobe, path):
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height",
            "-of",
            "json",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    for stream in json.loads(result.stdout)["streams"]:
        if stream.get("codec_type") == "video":
            return stream["width"], stream["height"]
    raise AssertionError("no video stream")


def test_text_to_video_full_chain(monkeypatch, tmp_path, media):
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    notices = []
    out = tmp_path / "out"

    path = service.generate_video(
        CONFIG,
        make_request(on_notice=notices.append),
        out,
    )

    assert path == out / "video.mp4"
    assert path.read_bytes() == media["landscape"]
    assert state["posts"] == 1
    assert state["polls"] == 1
    assert state["downloads"] == 1
    post, poll, download = state["requests"]
    assert post.headers["content-type"].startswith("application/json")
    assert json.loads(post.content) == {
        "model": "video-model",
        "prompt": "一只猫",
        "seconds": "4",
        "size": "320x240",
    }
    assert post.extensions["timeout"]["read"] == 60.0
    assert poll.extensions["timeout"]["read"] == 60.0
    assert download.extensions["timeout"]["read"] == 300.0
    assert notices == []
    assert list(out.glob("*.part")) == []


@pytest.mark.parametrize(
    "fmt,filename,mime",
    [
        ("JPEG", "reference.jpg", "image/jpeg"),
        ("PNG", "reference.png", "image/png"),
        ("WEBP", "reference.webp", "image/webp"),
        ("GIF", "reference.gif", "image/gif"),
    ],
)
def test_reference_image_multipart(monkeypatch, tmp_path, media, fmt, filename, mime):
    buffer = io.BytesIO()
    Image.new("RGB", (12, 10), (10, 20, 30)).save(buffer, fmt)
    image_bytes = buffer.getvalue()
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)

    path = service.generate_video(
        CONFIG,
        make_request(image=image_bytes, image_name="wrong-name.bmp"),
        tmp_path / "out",
    )

    assert path.exists()
    assert state["posts"] == 1
    post = state["requests"][0]
    assert post.headers["content-type"].startswith("multipart/form-data")
    body = post.content
    assert b'name="input_reference"' in body
    assert filename.encode() in body
    assert mime.encode() in body
    assert image_bytes in body
    assert b"wrong-name.bmp" not in body
    assert b'name="model"' in body
    assert b'name="prompt"' in body


def test_bad_reference_images_do_not_post(monkeypatch, tmp_path, media):
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (1, 2, 3)).save(buffer, "BMP")
    bad_images = [
        b"",
        b"<html>not an image</html>",
        b"\x89PNG\r\n\x1a\nbroken",
        buffer.getvalue(),
    ]
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)

    for index, data in enumerate(bad_images):
        with pytest.raises(service.VideoGenerationError) as exc:
            service.generate_video(
                CONFIG,
                make_request(image=data, image_name="reference.png"),
                tmp_path / f"out-{index}",
            )
        assert "图片" in str(exc.value)
        assert state["posts"] == 0


@pytest.mark.parametrize(
    "kind",
    ["text_header", "json_header", "empty", "fake_html", "audio", "truncated"],
)
def test_invalid_download_leaves_no_residue(monkeypatch, tmp_path, media, kind):
    if kind == "text_header":
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "text/html"}, content=b"<html>bad</html>"
        )
    elif kind == "json_header":
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "application/json"}, content=b'{"error": "bad"}'
        )
    elif kind == "empty":
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "video/mp4"}, content=b""
        )
    elif kind == "fake_html":
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "video/mp4"}, content=b"<html>bad</html>"
        )
    elif kind == "audio":
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "video/mp4"}, content=media["audio"]
        )
    else:
        truncated = media["landscape"][: len(media["landscape"]) // 2]
        download_hook = lambda request, state: httpx.Response(
            200, headers={"content-type": "video/mp4"}, content=truncated
        )
    handler, state = make_api_handler(download_hook=download_hook)
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError):
        service.generate_video(CONFIG, make_request(), out)

    assert state["posts"] == 1
    assert list(out.iterdir()) == []


def test_faststart_truncated_half_is_rejected(monkeypatch, tmp_path, media):
    source = tmp_path / "faststart.mp4"
    subprocess.run(
        [
            media["ffmpeg"],
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=s=320x240:d=2",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-y",
            str(source),
        ],
        check=True,
    )
    data = source.read_bytes()
    truncated = data[: len(data) // 2]
    download_hook = lambda request, state: httpx.Response(
        200, headers={"content-type": "video/mp4"}, content=truncated
    )
    handler, state = make_api_handler(download_hook=download_hook)
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError):
        service.generate_video(CONFIG, make_request(), out)

    assert state["posts"] == 1
    assert list(out.iterdir()) == []


def test_disguised_png_is_rejected(monkeypatch, tmp_path):
    buffer = io.BytesIO()
    Image.new("RGB", (320, 240), (255, 0, 0)).save(buffer, "PNG")
    download_hook = lambda request, state: httpx.Response(
        200,
        headers={"content-type": "video/mp4"},
        content=buffer.getvalue(),
    )
    handler, state = make_api_handler(download_hook=download_hook)
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(), out)

    assert "视频" in str(exc.value)
    assert state["posts"] == 1
    assert list(out.iterdir()) == []


def test_interrupted_download_leaves_no_part(monkeypatch, tmp_path, media):
    def download_hook(request, state):
        def stream():
            yield media["landscape"][:100]
            raise httpx.ReadError("connection reset")

        return httpx.Response(
            200,
            headers={"content-type": "video/mp4"},
            content=stream(),
        )

    handler, state = make_api_handler(download_hook=download_hook)
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError):
        service.generate_video(CONFIG, make_request(), out)

    assert state["posts"] == 1
    assert list(out.iterdir()) == []


def test_successful_downscale_replaces_with_probed_temp(monkeypatch, tmp_path, media):
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    notices = []
    out = tmp_path / "out"

    path = service.generate_video(
        CONFIG,
        make_request(size="160x120", on_notice=notices.append),
        out,
    )

    assert path.exists()
    assert probe_dimensions(media["ffprobe"], path) == (160, 120)
    assert path.read_bytes() != media["landscape"]
    assert notices == []
    assert list(out.glob("*.part")) == []
    assert list(out.glob("*.downscale*")) == []


def test_does_not_upscale(monkeypatch, tmp_path, media):
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    notices = []

    path = service.generate_video(
        CONFIG,
        make_request(size="640x480", on_notice=notices.append),
        tmp_path / "out",
    )

    assert path.read_bytes() == media["landscape"]
    assert notices == []


def test_downscale_failure_keeps_original_and_notifies(monkeypatch, tmp_path, media):
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    original_run = service._run_command

    def fake_run(command, *, timeout):
        if Path(command[0]).name.lower().startswith("ffmpeg"):
            return subprocess.CompletedProcess(command, 1, "", "simulated encoder failure")
        return original_run(command, timeout=timeout)

    monkeypatch.setattr(service, "_run_command", fake_run)
    notices = []
    out = tmp_path / "out"

    path = service.generate_video(
        CONFIG,
        make_request(size="160x120", on_notice=notices.append),
        out,
    )

    assert path.read_bytes() == media["landscape"]
    assert len(notices) == 1
    assert "320x240" in notices[0]
    assert "缩放" in notices[0]
    assert list(out.glob("*.part")) == []
    assert list(out.glob("*.downscale*")) == []


def test_missing_ffmpeg_encoder_notifies_and_keeps_original(
    monkeypatch, tmp_path, media
):
    def missing_tools():
        raise FileNotFoundError("ffmpeg missing")

    monkeypatch.setattr(service, "_resolve_media_tools", missing_tools)
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: media["ffprobe"] if name == "ffprobe" else None,
    )
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    notices = []
    out = tmp_path / "out"

    path = service.generate_video(
        CONFIG,
        make_request(size="160x120", on_notice=notices.append),
        out,
    )

    assert path.read_bytes() == media["landscape"]
    assert len(notices) == 1
    assert "320x240" in notices[0]
    assert "ffmpeg" in notices[0]
    assert list(out.glob("*.downscale*")) == []


def test_only_missing_ffmpeg_can_probe_with_path_ffprobe(
    monkeypatch, tmp_path, media
):
    def missing_tools():
        raise FileNotFoundError("ffmpeg missing")

    monkeypatch.setattr(service, "_resolve_media_tools", missing_tools)
    monkeypatch.setattr(
        service.shutil,
        "which",
        lambda name: media["ffprobe"] if name == "ffprobe" else None,
    )
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)

    path = service.generate_video(CONFIG, make_request(), tmp_path / "out")

    assert path.read_bytes() == media["landscape"]


def test_missing_ffprobe_is_clear_error(monkeypatch, tmp_path, media):
    def missing_tools():
        raise FileNotFoundError("ffprobe missing")

    monkeypatch.setattr(service, "_resolve_media_tools", missing_tools)
    monkeypatch.setattr(service.shutil, "which", lambda name: None)
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(), out)

    assert "ffprobe" in str(exc.value)
    assert list(out.iterdir()) == []


def test_aspect_mismatch_notifies_once_and_logs_without_callback(
    monkeypatch, tmp_path, media, caplog
):
    handler, state = make_api_handler(video_bytes=media["portrait"])
    install_transport(monkeypatch, handler)
    notices = []

    path = service.generate_video(
        CONFIG,
        make_request(size="320x240", on_notice=notices.append),
        tmp_path / "out1",
    )

    assert path.read_bytes() == media["portrait"]
    assert len(notices) == 1
    assert "240x320" in notices[0]
    assert "画幅" in notices[0]

    with caplog.at_level(logging.WARNING):
        service.generate_video(
            CONFIG,
            make_request(size="320x240"),
            tmp_path / "out2",
        )
    assert "240x320" in caplog.text

    tolerant_notices = []
    service.generate_video(
        CONFIG,
        make_request(size="241x322", on_notice=tolerant_notices.append),
        tmp_path / "out3",
    )
    assert tolerant_notices == []


def test_deadline_zero_does_not_post(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(deadline=0), tmp_path / "out")

    message = str(exc.value)
    assert "超时" in message
    assert "取消" not in message
    assert state["posts"] == 0


def test_post_timeout_retains_job_id_and_posts_once(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)
    seen_timeout = {}

    def post_hook(request, state):
        seen_timeout.update(request.extensions["timeout"])
        clock.advance(10)
        return httpx.Response(200, json={"id": "job-xyz", "status": "queued"})

    handler, state = make_api_handler(video_bytes=media["landscape"], post_hook=post_hook)
    install_transport(monkeypatch, handler)

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(
            CONFIG,
            make_request(deadline=clock.now + 5),
            tmp_path / "out",
        )

    message = str(exc.value)
    assert "超时" in message
    assert "job-xyz" in message
    assert "取消" not in message
    assert state["posts"] == 1
    assert state["polls"] == 0
    assert seen_timeout["read"] <= 5.0


def test_poll_timeout_checks_deadline_and_budget(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)
    poll_timeouts = []

    def poll_hook(request, state):
        poll_timeouts.append(request.extensions["timeout"])
        if state["polls"] == 1:
            return httpx.Response(200, json={"id": "job-1", "status": "running"})
        clock.advance(2)
        return httpx.Response(
            200,
            json={
                "id": "job-1",
                "status": "completed",
                "result": {
                    "url": "https://cdn.example.test/video.mp4",
                    "filename": "video.mp4",
                },
            },
        )

    handler, state = make_api_handler(video_bytes=media["landscape"], poll_hook=poll_hook)
    install_transport(monkeypatch, handler)

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(timeout=6), tmp_path / "out")

    message = str(exc.value)
    assert "超时" in message
    assert "job-1" in message
    assert "取消" not in message
    assert state["posts"] == 1
    assert state["polls"] == 2
    assert state["downloads"] == 0
    assert clock.sleeps == [5.0]
    assert poll_timeouts[0]["read"] <= 6.0
    assert poll_timeouts[1]["read"] <= 1.0


def test_slow_stream_timeout_cleans_part(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)
    download_timeouts = []

    def download_hook(request, state):
        download_timeouts.append(request.extensions["timeout"])

        def chunks():
            for _ in range(5):
                clock.advance(1.1)
                yield b"x" * 1024

        return httpx.Response(
            200,
            headers={"content-type": "video/mp4"},
            content=chunks(),
        )

    handler, state = make_api_handler(
        video_bytes=media["landscape"], download_hook=download_hook
    )
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(timeout=2.0), out)

    message = str(exc.value)
    assert "超时" in message
    assert "job-1" in message
    assert state["posts"] == 1
    assert state["downloads"] == 1
    assert download_timeouts[0]["read"] <= 2.0
    assert list(out.iterdir()) == []


def test_download_end_timeout_cleans_part(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)

    def download_hook(request, state):
        def chunks():
            yield b"x" * 1024
            clock.advance(2.0)

        return httpx.Response(
            200,
            headers={"content-type": "video/mp4"},
            content=chunks(),
        )

    handler, state = make_api_handler(
        video_bytes=media["landscape"], download_hook=download_hook
    )
    install_transport(monkeypatch, handler)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(timeout=2.0), out)

    assert "超时" in str(exc.value)
    assert "job-1" in str(exc.value)
    assert list(out.iterdir()) == []


def test_transcode_timeout_is_not_swallowed(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)
    handler, state = make_api_handler(video_bytes=media["landscape"])
    install_transport(monkeypatch, handler)
    original_run = service._run_command
    ffmpeg_calls = []

    def fake_run(command, *, timeout):
        if Path(command[0]).name.lower().startswith("ffmpeg"):
            ffmpeg_calls.append(command)
            clock.advance(100)
            return subprocess.CompletedProcess(command, 0, "", "")
        return original_run(command, timeout=timeout)

    monkeypatch.setattr(service, "_run_command", fake_run)
    notices = []
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(
            CONFIG,
            make_request(size="160x120", timeout=10, on_notice=notices.append),
            out,
        )

    message = str(exc.value)
    assert "超时" in message
    assert "job-1" in message
    assert state["posts"] == 1
    assert len(ffmpeg_calls) == 1
    assert notices == []
    assert list(out.glob("*.part")) == []
    assert list(out.glob("*.downscale*")) == []


def test_under_one_second_does_not_start_subprocess(monkeypatch, tmp_path, media):
    clock = FakeClock()
    use_fake_clock(monkeypatch, clock)

    def download_hook(request, state):
        clock.advance(1.5)
        return httpx.Response(
            200,
            headers={"content-type": "video/mp4"},
            content=media["landscape"],
        )

    handler, state = make_api_handler(
        video_bytes=media["landscape"], download_hook=download_hook
    )
    install_transport(monkeypatch, handler)
    subprocess_calls = []

    def fake_run(command, *, timeout):
        subprocess_calls.append(command)
        raise AssertionError("subprocess should not start")

    monkeypatch.setattr(service, "_run_command", fake_run)
    out = tmp_path / "out"

    with pytest.raises(service.VideoGenerationError) as exc:
        service.generate_video(CONFIG, make_request(timeout=2.0), out)

    assert "超时" in str(exc.value)
    assert "job-1" in str(exc.value)
    assert subprocess_calls == []
    assert list(out.iterdir()) == []
