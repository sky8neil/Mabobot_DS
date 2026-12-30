import json
import threading
import time

import pytest

from app.assistant import direct_video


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
        from app.services.wechat_file_receipt import FileSendResult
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


@pytest.fixture(autouse=True)
def reset_video_state(monkeypatch, tmp_path):
    direct_video._SHUTDOWN.clear()
    direct_video._SLOTS = threading.BoundedSemaphore(direct_video.MAX_VIDEO_JOBS)
    monkeypatch.setattr(direct_video, "_ensure_cleanup_thread", lambda: None)
    monkeypatch.setattr(direct_video, "OUTPUT_ROOT", tmp_path)
    yield
    direct_video._SHUTDOWN.clear()


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def make_settings(version=1, enabled=True):
    return {
        "enabled": enabled,
        "version": version,
        "keywords": ["开拍", "生成视频"],
        "timeout": 60,
        "default_seconds": 5,
        "default_size": "854x480",
        "retention_hours": 12,
        "model": "m",
        "base_url": "http://example.invalid",
        "api_key": "k",
    }


def test_third_task_queues_while_two_slots_are_busy(monkeypatch):
    settings = make_settings()
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())

    release = threading.Event()
    started = []
    calls = []
    lock = threading.Lock()

    def fake_generate(config, request, output_dir):
        with lock:
            calls.append(request.prompt)
            started.append(request.prompt)
        release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert direct_video.start(event, "生成视频 两只猫", "chat2")
    assert wait_until(lambda: len(calls) == 2)

    assert direct_video.start(event, "生成视频 三只猫", "chat3")
    with wx._lock:
        chat3_messages = [text for chat, text in wx.messages if chat == "chat3"]
        count_while_blocked = len(calls)
    assert chat3_messages
    assert "已排队" in chat3_messages[-1]
    assert "正在生成" not in chat3_messages[-1]
    assert count_while_blocked <= 2

    release.set()
    assert wait_until(lambda: len(calls) == 3)
    assert wait_until(lambda: len(wx.sent) == 3)


def test_queued_task_cancelled_when_config_version_changes(monkeypatch):
    settings = make_settings(version=1)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())

    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def fake_generate(config, request, output_dir):
        with lock:
            calls.append(request.prompt)
        release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert direct_video.start(event, "生成视频 两只猫", "chat2")
    assert wait_until(lambda: len(calls) == 2)
    assert direct_video.start(event, "生成视频 三只猫", "chat3")

    settings["version"] = 2
    release.set()

    assert wait_until(
        lambda: any("配置已变更" in text for chat, text in wx.messages if chat == "chat3")
    )
    time.sleep(0.1)
    assert "生成视频 三只猫" not in calls


def test_queued_task_cancelled_when_disabled(monkeypatch):
    settings = make_settings()
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())

    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def fake_generate(config, request, output_dir):
        with lock:
            calls.append(request.prompt)
        release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert direct_video.start(event, "生成视频 两只猫", "chat2")
    assert wait_until(lambda: len(calls) == 2)
    assert direct_video.start(event, "生成视频 三只猫", "chat3")

    settings["enabled"] = False
    release.set()

    assert wait_until(
        lambda: any("视频功能已关闭" in text for chat, text in wx.messages if chat == "chat3")
    )
    time.sleep(0.1)
    assert "生成视频 三只猫" not in calls


def test_queued_task_cancelled_when_generation_changes(monkeypatch):
    settings = make_settings()
    processing = FakeProcessing(generation=10)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", processing)

    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def fake_generate(config, request, output_dir):
        with lock:
            calls.append(request.prompt)
        release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert direct_video.start(event, "生成视频 两只猫", "chat2")
    assert wait_until(lambda: len(calls) == 2)
    assert direct_video.start(event, "生成视频 三只猫", "chat3")

    processing.generation = 11
    release.set()

    assert wait_until(
        lambda: any("消息处理已暂停" in text for chat, text in wx.messages if chat == "chat3")
    )
    time.sleep(0.1)
    assert "生成视频 三只猫" not in calls


def test_start_prefers_event_context_message_generation(monkeypatch):
    settings = make_settings()

    class ContextProcessing(FakeProcessing):
        def allowed(self, generation=None):
            return generation == 5

    processing = ContextProcessing(generation=10)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", processing)

    def fake_generate(config, request, output_dir):
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)
    event.context["_message_generation"] = 5

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert wait_until(lambda: len(wx.sent) == 1)


def test_inflight_generation_change_cancels_without_message_and_next_task_works(monkeypatch):
    settings = make_settings()
    processing = FakeProcessing(generation=10)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", processing)

    started = threading.Event()
    release = threading.Event()
    calls = []
    lock = threading.Lock()

    def fake_generate(config, request, output_dir):
        with lock:
            calls.append(request.prompt)
        if request.prompt == "生成视频 一只猫":
            started.set()
            release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert started.wait(2)
    processing.generation = 11
    release.set()

    state_path = lambda: next(
        (d / ".delivery.json" for d in direct_video.OUTPUT_ROOT.iterdir()
         if d.is_dir() and (d / ".delivery.json").exists()),
        None,
    )
    assert wait_until(lambda: state_path() is not None)
    state = json.loads(state_path().read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["receipt_state"] == "not_sent"
    time.sleep(0.1)
    assert wx.sent == []
    chat1_messages = [text for chat, text in wx.messages if chat == "chat1"]
    assert len(chat1_messages) == 1
    assert "正在生成" in chat1_messages[0]

    assert direct_video.start(event, "生成视频 两只猫", "chat2")
    assert wait_until(lambda: len(wx.sent) == 1)
    assert wx.sent[0][0] == "chat2"
    chat1_messages = [text for chat, text in wx.messages if chat == "chat1"]
    assert len(chat1_messages) == 1


def test_inflight_shutdown_cancels_without_message_and_releases_slot(monkeypatch):
    settings = make_settings()
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing(generation=10))

    started = threading.Event()
    release = threading.Event()

    def fake_generate(config, request, output_dir):
        started.set()
        release.wait(5)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / "video.mp4"
        path.write_bytes(b"x")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    wx = FakeWX()
    event = FakeEvent(wx)

    assert direct_video.start(event, "生成视频 一只猫", "chat1")
    assert started.wait(2)
    direct_video.shutdown()
    release.set()

    state_path = lambda: next(
        (d / ".delivery.json" for d in direct_video.OUTPUT_ROOT.iterdir()
         if d.is_dir() and (d / ".delivery.json").exists()),
        None,
    )
    assert wait_until(lambda: state_path() is not None)
    state = json.loads(state_path().read_text(encoding="utf-8"))
    assert state["status"] == "failed"
    assert state["receipt_state"] == "not_sent"
    time.sleep(0.1)
    assert wx.sent == []
    assert len(wx.messages) == 1
    assert "正在生成" in wx.messages[0][1]
    assert wait_until(lambda: direct_video._SLOTS.acquire(blocking=False))
    direct_video._SLOTS.release()


def test_start_after_shutdown_does_not_submit(monkeypatch):
    settings = make_settings()
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(settings))
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())
    calls = []
    monkeypatch.setattr(direct_video, "generate_video", lambda *a, **k: calls.append(a))
    wx = FakeWX()
    event = FakeEvent(wx)

    direct_video.shutdown()
    assert direct_video.start(event, "生成视频 一只猫", "chat1") is True
    time.sleep(0.1)
    assert calls == []
    assert wx.messages
    assert "视频服务正在关闭，请稍后再试" in wx.messages[-1][1]
