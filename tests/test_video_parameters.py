import base64
import threading
import time

import pytest

from app.assistant import direct_video
from app.assistant.handler import AssistantHandler
from app.services.video_generation_config import VideoConfigError, _defaults, _validate_data
from app.services.wechat_file_receipt import FileSendResult


class FakeWX:
    def __init__(self):
        self.messages = []
        self.sent = []
        self._lock = threading.Lock()

    def send_message(self, chat_name, text):
        with self._lock:
            self.messages.append((chat_name, text))

    def send_files_result(self, chat_name, paths):
        with self._lock:
            self.sent.append((chat_name, list(paths)))
        return FileSendResult("confirmed", confirmed_items=tuple(dict.fromkeys(paths)))


class FakeProcessing:
    def __init__(self, generation=10):
        self.generation = generation

    def state(self):
        return True, self.generation

    def allowed(self, generation=None):
        return generation in (None, self.generation)


class FakeEvent:
    def __init__(self, wx):
        self.context = {"wx": wx}


class FakeExecutor:
    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))


@pytest.fixture(autouse=True)
def reset_video_state(monkeypatch, tmp_path):
    direct_video._SHUTDOWN.clear()
    monkeypatch.setattr(direct_video, "_SLOTS", threading.BoundedSemaphore(direct_video.MAX_VIDEO_JOBS))
    monkeypatch.setattr(direct_video, "_ensure_cleanup_thread", lambda: None)
    monkeypatch.setattr(direct_video, "OUTPUT_ROOT", tmp_path)
    yield
    direct_video._SHUTDOWN.clear()


def make_settings(version=1, enabled=True, timeout=60):
    return {
        "enabled": enabled,
        "version": version,
        "keywords": ["生成视频", "开拍"],
        "timeout": timeout,
        "default_seconds": 6,
        "default_size": "854x480",
        "retention_hours": 12,
        "model": "m",
        "base_url": "http://example.invalid",
        "api_key": "k",
    }


def make_job(wx, deadline, generation=10):
    plan = direct_video.VideoPlan(prompt="生成视频 一只猫", seconds=5, size="854x480", target_short_side=480)
    return direct_video.VideoJob(
        wx_manager=wx,
        chat_name="chat1",
        plan=plan,
        image_bytes=None,
        config=make_settings(),
        generation=generation,
        deadline=deadline,
    )


@pytest.mark.parametrize("text", ["生成视频 100秒", "生成视频 2.5秒", "生成视频 481p", "生成视频 1:10"])
def test_r12_invalid_parameters_raise_chinese_value_error(text):
    with pytest.raises(ValueError) as exc_info:
        direct_video.plan_request(text, make_settings())
    message = str(exc_info.value)
    assert any("\u4e00" <= char <= "\u9fff" for char in message)


def test_r12_aspect_and_resolution_examples():
    config = make_settings()
    plan = direct_video.plan_request("生成视频 10秒 9:16", config)
    assert plan.seconds == 10
    assert plan.size == "480x854"
    assert plan.target_short_side == 480

    config["default_size"] = "1000x600"
    plan = direct_video.plan_request("生成视频 一只猫", config)
    assert plan.size == "1000x600"
    assert plan.target_short_side == 600


def test_r12_single_resolution_and_aspect_keep_other_dimension():
    config = make_settings()
    plan = direct_video.plan_request("生成视频 720p", config)
    assert plan.size == "1280x720"
    assert plan.target_short_side == 720

    plan = direct_video.plan_request("生成视频 portrait", config)
    assert plan.size == "480x854"
    assert plan.target_short_side == 480

    plan = direct_video.plan_request("生成视频 16：9", config)
    assert plan.size == "854x480"


@pytest.mark.parametrize(
    "text",
    [
        "生成视频 5秒 10秒",
        "生成视频 720p 1080p",
        "生成视频 16:9 9:16",
        "生成视频 横屏 竖屏",
    ],
)
def test_r12_conflicting_parameters_raise(text):
    with pytest.raises(ValueError):
        direct_video.plan_request(text, make_settings())


def test_r12_prompt_is_preserved_exactly():
    text = "  生成视频 10秒 9:16 一只猫  "
    plan = direct_video.plan_request(text, make_settings())
    assert plan.prompt == text


def test_r12_parameter_error_not_queued(monkeypatch):
    settings = make_settings()
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())
    executor = FakeExecutor()
    monkeypatch.setattr(direct_video, "_EXECUTOR", executor)
    calls = []
    monkeypatch.setattr(direct_video, "generate_video", lambda *a, **k: calls.append(a))
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 100秒", "chat1") is True
    assert executor.submitted == []
    assert calls == []
    assert len(wx.messages) == 1
    assert "100" in wx.messages[0][1]


def test_r10_queue_deadline_uses_timeout_without_extra_grace(monkeypatch):
    settings = make_settings(timeout=60)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())
    monkeypatch.setattr(direct_video.time, "monotonic", lambda: 1000.0)
    executor = FakeExecutor()
    monkeypatch.setattr(direct_video, "_EXECUTOR", executor)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1") is True
    assert len(executor.submitted) == 1
    job = executor.submitted[0][1][0]
    assert job.deadline == 1060.0


def test_r10_expired_queue_does_not_generate(monkeypatch):
    wx = FakeWX()
    calls = []
    monkeypatch.setattr(direct_video, "generate_video", lambda *a, **k: calls.append(a))
    job = make_job(wx, deadline=time.monotonic() - 1.0)
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())

    direct_video._run_job(job)

    assert calls == []
    assert len(wx.messages) == 1
    assert "排队超时" in wx.messages[0][1]


def test_r10_cancel_reason_rejects_exact_deadline(monkeypatch):
    wx = FakeWX()
    job = make_job(wx, deadline=100.0)
    monkeypatch.setattr(direct_video.time, "monotonic", lambda: 100.0)

    assert direct_video._cancel_reason(job) == "排队超时，视频任务已取消"


def test_r10_notice_collected_and_sent_only_after_delivery_allowed(monkeypatch, tmp_path):
    class FakeRequest:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    monkeypatch.setattr(direct_video, "VideoRequest", FakeRequest)
    monkeypatch.setattr(direct_video, "read_settings", lambda: make_settings())
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())
    wx = FakeWX()
    job = make_job(wx, deadline=time.monotonic() + 60)

    def fake_generate(config, request, output_dir):
        assert request.deadline == job.deadline
        request.on_notice("视频实际规格与请求有差异")
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    direct_video._run_job(job)

    assert [text for _, text in wx.messages] == ["视频实际规格与请求有差异"]
    assert len(wx.sent) == 1


def test_r10_notice_not_sent_when_delivery_disallowed(monkeypatch):
    class FakeRequest:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    processing = FakeProcessing()
    monkeypatch.setattr(direct_video, "VideoRequest", FakeRequest)
    monkeypatch.setattr(direct_video, "read_settings", lambda: make_settings())
    monkeypatch.setattr(direct_video, "processing", processing)
    wx = FakeWX()
    job = make_job(wx, deadline=time.monotonic() + 60, generation=10)

    def fake_generate(config, request, output_dir):
        request.on_notice("视频实际规格与请求有差异")
        processing.generation = 11
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    direct_video._run_job(job)

    assert wx.messages == []
    assert wx.sent == []


def make_handler(monkeypatch):
    handler = AssistantHandler.__new__(AssistantHandler)
    handler.bot_name = "测试机器人"
    handler._bot_names_for_chat = lambda chat_name: ["测试机器人"]
    handler._direct_video_keywords = lambda: ["生成视频"]
    return handler


def test_r13_quote_ordinary_chat_decodes_zero_times(monkeypatch):
    handler = make_handler(monkeypatch)
    from app.assistant import direct_image
    decode_calls = []
    monkeypatch.setattr(direct_image, "image_bytes_from_payload", lambda payload: decode_calls.append(payload) or b"decoded")
    wx = FakeWX()
    event = FakeEvent(wx)

    result = handler._maybe_direct_media(
        event, "帮我分析这张图", "chat1", is_mention=True,
        image_base64=base64.b64encode(b"jpeg-bytes").decode("ascii"),
    )

    assert result is None
    assert decode_calls == []
    assert wx.messages == []


def test_r13_quote_video_hit_decodes_once(monkeypatch):
    handler = make_handler(monkeypatch)
    from app.assistant import direct_image, direct_video as video_module
    decode_calls = []
    monkeypatch.setattr(direct_image, "image_bytes_from_payload", lambda payload: decode_calls.append(payload) or b"decoded")
    starts = []

    def fake_start(event, text, chat_name, *, image_bytes=None):
        starts.append((text, chat_name, image_bytes))
        return True

    monkeypatch.setattr(video_module, "start", fake_start)
    payload = base64.b64encode(b"jpeg-bytes").decode("ascii")
    wx = FakeWX()
    event = FakeEvent(wx)

    assert handler._maybe_direct_media(
        event, "生成视频 一只猫", "chat1", is_mention=True, image_base64=payload,
    ) is True
    assert decode_calls == [payload]
    assert starts == [("生成视频 一只猫", "chat1", b"decoded")]


def test_r13_quote_image_hit_decodes_once(monkeypatch):
    handler = make_handler(monkeypatch)
    from app.assistant import direct_image
    decode_calls = []
    monkeypatch.setattr(direct_image, "image_bytes_from_payload", lambda payload: decode_calls.append(payload) or b"decoded")
    images = []
    handler._run_direct_image = lambda event, text, chat_name, *, image_bytes=None: images.append(image_bytes) or True
    payload = base64.b64encode(b"png-bytes").decode("ascii")
    wx = FakeWX()
    event = FakeEvent(wx)

    assert handler._maybe_direct_media(
        event, "生成一张猫的图", "chat1", is_mention=True, image_base64=payload,
    ) is True
    assert decode_calls == [payload]
    assert images == [b"decoded"]


@pytest.mark.parametrize(
    "decoder,expected",
    [
        (lambda payload: (_ for _ in ()).throw(ValueError("bad base64")), "解码失败"),
        (lambda payload: b"", "为空"),
    ],
)
def test_r13_quote_decode_failure_or_empty_image_intercepts(monkeypatch, decoder, expected):
    handler = make_handler(monkeypatch)
    from app.assistant import direct_image, direct_video as video_module
    monkeypatch.setattr(direct_image, "image_bytes_from_payload", decoder)
    starts = []
    monkeypatch.setattr(video_module, "start", lambda *a, **k: starts.append(a) or True)
    wx = FakeWX()
    event = FakeEvent(wx)

    result = handler._maybe_direct_media(
        event, "生成视频 一只猫", "chat1", is_mention=True, image_base64="data:image/png;base64,",
    )

    assert result is True
    assert starts == []
    assert len(wx.messages) == 1
    assert expected in wx.messages[0][1]


@pytest.mark.parametrize(
    "size",
    ["1000x600", "240x5040", "480x2160"],
)
def test_config_accepts_even_sizes_in_range(size):
    data = _defaults()
    data["default_size"] = size
    assert _validate_data(data)["default_size"] == size


@pytest.mark.parametrize(
    "size",
    ["481x600", "600x481", "240x5042", "2162x2162", "100x480", "480x6000"],
)
def test_config_rejects_invalid_sizes(size):
    data = _defaults()
    data["default_size"] = size
    with pytest.raises(VideoConfigError):
        _validate_data(data)


@pytest.mark.parametrize("seconds", [0, 31, 2.5])
def test_config_keeps_seconds_limit(seconds):
    data = _defaults()
    data["default_seconds"] = seconds
    with pytest.raises(VideoConfigError):
        _validate_data(data)
