import json
import os
import threading
import time

import pytest

from app.assistant import direct_video
from app.services.wechat_file_receipt import FileSendResult


class FakeWX:
    def __init__(self, result):
        self.result = result
        self.messages = []

    def send_message(self, chat_name, text):
        self.messages.append((chat_name, text))

    def send_files_result(self, chat_name, paths):
        return self.result


@pytest.fixture
def video_root(monkeypatch, tmp_path):
    config = {
        "enabled": True,
        "version": 1,
        "timeout": 60,
        "retention_hours": 12,
        "model": "m",
        "base_url": "http://example.invalid",
        "api_key": "k",
    }
    monkeypatch.setattr(direct_video, "OUTPUT_ROOT", tmp_path)
    monkeypatch.setattr(direct_video, "read_settings", lambda: dict(config))
    return tmp_path


def make_task_dir(root, name):
    directory = root / name
    directory.mkdir()
    (directory / "video.mp4").write_bytes(b"video")
    return directory


def make_fragment_dir(root, name, filename="video.mp4.part"):
    directory = root / name
    directory.mkdir()
    (directory / filename).write_bytes(b"partial")
    return directory


def set_mtime(path, timestamp):
    os.utime(path, (timestamp, timestamp))


def write_state(directory, state):
    (directory / ".delivery.json").write_text(
        json.dumps(state, ensure_ascii=False),
        encoding="utf-8",
    )


def test_sent_retained_until_delete_after(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "keep")
    write_state(kept, {"status": "sent", "sent_at": now, "delete_after": now + 60})
    expired = make_task_dir(video_root, "expired")
    write_state(expired, {"status": "sent", "sent_at": now - 100, "delete_after": now - 1})

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_sent_retention_boundary_12_hours(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "keep")
    sent_at_keep = now - 43140
    write_state(
        kept,
        {"status": "sent", "sent_at": sent_at_keep, "delete_after": sent_at_keep + 43200},
    )
    expired = make_task_dir(video_root, "expired")
    sent_at_expired = now - 43200
    write_state(
        expired,
        {"status": "sent", "sent_at": sent_at_expired, "delete_after": sent_at_expired + 43200},
    )

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_fragment_directory_uses_one_hour_mtime(video_root):
    now = time.time()
    old_part = make_fragment_dir(video_root, "old_part", "video.mp4.part")
    set_mtime(old_part, now - 2 * 3600)
    old_tmp = make_fragment_dir(video_root, "old_tmp", "video.mp4.tmp")
    set_mtime(old_tmp, now - 2 * 3600)
    recent_fragment = make_fragment_dir(video_root, "recent_fragment", "video.mp4.part")
    set_mtime(recent_fragment, now - 30 * 60)

    direct_video._cleanup_once()

    assert not old_part.exists()
    assert not old_tmp.exists()
    assert recent_fragment.exists()


def test_stateless_complete_video_retained_2h_and_cleaned_13h(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "kept")
    set_mtime(kept, now - 2 * 3600)
    set_mtime(kept / "video.mp4", now - 2 * 3600)
    expired = make_task_dir(video_root, "expired")
    set_mtime(expired, now - 13 * 3600)
    set_mtime(expired / "video.mp4", now - 13 * 3600)

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_corrupt_state_complete_video_uses_12_hour_retention(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "kept")
    (kept / ".delivery.json").write_text("{broken", encoding="utf-8")
    set_mtime(kept, now - 2 * 3600)
    set_mtime(kept / "video.mp4", now - 2 * 3600)
    expired = make_task_dir(video_root, "expired")
    (expired / ".delivery.json").write_text("{broken", encoding="utf-8")
    set_mtime(expired, now - 13 * 3600)
    set_mtime(expired / "video.mp4", now - 13 * 3600)

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_old_directory_with_new_video_is_retained(video_root):
    now = time.time()
    directory = make_task_dir(video_root, "old_dir_new_video")
    set_mtime(directory, now - 13 * 3600)
    set_mtime(directory / "video.mp4", now - 1 * 3600)

    direct_video._cleanup_once()

    assert directory.exists()


def test_pending_confirm_retained_until_48_hours(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "keep")
    write_state(kept, {"status": "pending_confirm", "sent_at": now - 2 * 3600})
    expired = make_task_dir(video_root, "expired")
    write_state(expired, {"status": "pending_confirm", "sent_at": now - 49 * 3600})

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_failed_retained_until_24_hours(video_root):
    now = time.time()
    kept = make_task_dir(video_root, "keep")
    write_state(kept, {"status": "failed", "sent_at": now - 2 * 3600})
    expired = make_task_dir(video_root, "expired")
    write_state(expired, {"status": "failed", "sent_at": now - 25 * 3600})

    direct_video._cleanup_once()

    assert kept.exists()
    assert not expired.exists()


def test_sent_state_ignores_current_config_retention(video_root, monkeypatch):
    now = time.time()
    directory = make_task_dir(video_root, "keep")
    sent_at = now - 11 * 3600
    write_state(
        directory,
        {"status": "sent", "sent_at": sent_at, "delete_after": sent_at + 12 * 3600},
    )
    monkeypatch.setattr(
        direct_video,
        "read_settings",
        lambda: {"retention_hours": 1},
    )

    direct_video._cleanup_once()

    assert directory.exists()


def test_cleanup_loop_exits_immediately_when_shutdown_set(video_root):
    direct_video._SHUTDOWN.set()
    try:
        thread = threading.Thread(target=direct_video._cleanup_loop)
        thread.start()
        thread.join(2)
        assert not thread.is_alive()
    finally:
        direct_video._SHUTDOWN.clear()


def test_deliver_video_writes_delivery_state(video_root):
    plan = direct_video.VideoPlan(
        prompt="一只猫", seconds=5, size="854x480", target_short_side=480,
    )
    config = {
        "enabled": True,
        "version": 1,
        "timeout": 60,
        "retention_hours": 12,
        "model": "m",
        "base_url": "http://example.invalid",
        "api_key": "k",
    }

    def make_job(wx):
        return direct_video.VideoJob(
            wx_manager=wx,
            chat_name="chat1",
            plan=plan,
            image_bytes=None,
            config=config,
            generation=1,
            deadline=direct_video.time.monotonic() + 600,
        )

    confirmed_dir = make_task_dir(video_root, "confirmed")
    confirmed_path = confirmed_dir / "video.mp4"
    wx = FakeWX(FileSendResult("confirmed", request_id="req-1"))
    direct_video._deliver_video(make_job(wx), confirmed_path)
    confirmed_state = json.loads(
        (confirmed_dir / ".delivery.json").read_text(encoding="utf-8")
    )
    assert confirmed_state["status"] == "sent"
    assert confirmed_state["delete_after"] - confirmed_state["sent_at"] == pytest.approx(43200)

    uncertain_dir = make_task_dir(video_root, "uncertain")
    uncertain_path = uncertain_dir / "video.mp4"
    wx = FakeWX(FileSendResult("uncertain", error_code="send_unconfirmed", request_id="req-2"))
    direct_video._deliver_video(make_job(wx), uncertain_path)
    uncertain_state = json.loads(
        (uncertain_dir / ".delivery.json").read_text(encoding="utf-8")
    )
    assert uncertain_state["status"] == "pending_confirm"
    assert "delete_after" not in uncertain_state
