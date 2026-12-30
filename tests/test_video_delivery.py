import threading

import pytest

from app.assistant import direct_video
from app.services.wechat_file_receipt import FileSendResult


class FakeWX:
    def __init__(self, result=None, exc=None):
        self.messages = []
        self.submissions = []
        self.result = result
        self.exc = exc
        self._lock = threading.Lock()

    def send_message(self, chat_name, text):
        with self._lock:
            self.messages.append((chat_name, text))

    def send_files_result(self, chat_name, paths):
        with self._lock:
            self.submissions.append((chat_name, list(paths)))
        if self.exc is not None:
            raise self.exc
        return self.result


class FakeProcessing:
    def state(self):
        return True, 1

    def allowed(self, generation=None):
        return True


@pytest.fixture(autouse=True)
def reset_video_state(monkeypatch, tmp_path):
    direct_video._SHUTDOWN.clear()
    direct_video._SLOTS = threading.BoundedSemaphore(direct_video.MAX_VIDEO_JOBS)
    monkeypatch.setattr(direct_video, "_ensure_cleanup_thread", lambda: None)
    monkeypatch.setattr(direct_video, "OUTPUT_ROOT", tmp_path)
    monkeypatch.setattr(direct_video, "processing", FakeProcessing())
    config = {
        "enabled": True,
        "version": 1,
        "timeout": 5,
        "model": "m",
        "base_url": "http://example.invalid",
        "api_key": "k",
    }
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(config))
    yield


def make_job(wx, chat_name="chat1", prompt="一只猫", tmp_path=None):
    plan = direct_video.VideoPlan(prompt=prompt, seconds=5, size="854x480", target_short_side=480)
    return direct_video.VideoJob(
        wx_manager=wx,
        chat_name=chat_name,
        plan=plan,
        image_bytes=None,
        config={
            "enabled": True,
            "version": 1,
            "timeout": 5,
            "model": "m",
            "base_url": "http://example.invalid",
            "api_key": "k",
        },
        generation=1,
        deadline=direct_video.time.monotonic() + 600,
    )


def install_generate(monkeypatch, counter, path_factory=None):
    def fake_generate(config, request, output_dir):
        counter.append(request.prompt)
        output_dir.mkdir(parents=True, exist_ok=True)
        name = path_factory(request) if path_factory else "video.mp4"
        path = output_dir / name
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)


@pytest.mark.parametrize(
    "state,code,message",
    [
        ("confirmed", None, ""),
        ("submitted", None, ""),
        ("uncertain", "send_unconfirmed", "no receipt"),
        ("partial", "send_unconfirmed", "partial receipt"),
        ("wechat_rejected", "wechat_rejected", "被拒绝"),
        ("failed", "send_failed", "发送失败"),
    ],
)
def test_delivery_states(monkeypatch, state, code, message):
    result = FileSendResult(state, error_code=code, message=message, request_id="req-1")
    wx = FakeWX(result=result)
    calls = []
    install_generate(monkeypatch, calls)
    job = make_job(wx)

    direct_video._run_job(job)

    assert len(calls) == 1
    assert len(wx.submissions) == 1
    if state in {"confirmed", "submitted"}:
        assert wx.messages == []
    elif state in {"uncertain", "partial"}:
        assert len(wx.messages) == 1
        assert wx.messages[0][1] == "视频已提交到微信，但还没拿到确认回执，请先看聊天窗口，不要重复生成"
    else:
        assert len(wx.messages) == 1
        expected = f"视频已生成，但发送到微信失败（{code}）：{message[:120]}"
        assert wx.messages[0][1] == expected


def test_send_exception_is_not_reported_as_generation_failure(monkeypatch):
    wx = FakeWX(exc=RuntimeError("network down"))
    calls = []
    install_generate(monkeypatch, calls)
    job = make_job(wx)

    direct_video._run_job(job)

    assert len(calls) == 1
    assert len(wx.messages) == 1
    text = wx.messages[0][1]
    assert "发送到微信失败" in text
    assert "生成失败" not in text
    assert "network down" in text


def test_generation_exception_does_not_send(monkeypatch):
    wx = FakeWX(result=FileSendResult("confirmed"))
    calls = []

    def failing_generate(config, request, output_dir):
        calls.append(request.prompt)
        raise RuntimeError("upstream exploded")

    monkeypatch.setattr(direct_video, "generate_video", failing_generate)
    job = make_job(wx)

    direct_video._run_job(job)

    assert len(calls) == 1
    assert wx.submissions == []
    assert len(wx.messages) == 1
    text = wx.messages[0][1]
    assert "视频生成失败" in text
    assert "upstream exploded" in text


def test_concurrent_jobs_keep_chat_and_file_matched(monkeypatch, tmp_path):
    barrier = threading.Barrier(2, timeout=5)
    wx = FakeWX(result=FileSendResult("confirmed"))
    calls = []

    def fake_generate(config, request, output_dir):
        calls.append(request.prompt)
        barrier.wait()
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / f"{request.prompt}.mp4"
        path.write_bytes(b"video")
        return path

    monkeypatch.setattr(direct_video, "generate_video", fake_generate)
    job_a = make_job(wx, chat_name="groupA", prompt="alpha")
    job_b = make_job(wx, chat_name="groupB", prompt="beta")

    threads = [
        threading.Thread(target=direct_video._run_job, args=(job_a,)),
        threading.Thread(target=direct_video._run_job, args=(job_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()

    assert len(wx.submissions) == 2
    by_chat = {chat: paths for chat, paths in wx.submissions}
    assert set(by_chat) == {"groupA", "groupB"}
    assert len(by_chat["groupA"]) == 1
    assert len(by_chat["groupB"]) == 1
    assert by_chat["groupA"][0].endswith("alpha.mp4")
    assert by_chat["groupB"][0].endswith("beta.mp4")
    assert wx.messages == []
    assert len(calls) == 2
