import time
from pathlib import Path

from app.services.wechat_file_store import WeChatFileStore


def make_store(tmp_path):
    return WeChatFileStore(
        download_root=tmp_path / "downloads",
        index_path=tmp_path / "wechat_file_index.sqlite3",
    )


def insert_expired_row(store, file_id, saved_path):
    received_at = time.time() - 40 * 24 * 60 * 60
    with store._connect() as connection:
        connection.execute(
            """
            INSERT INTO inbound_files (
                file_id, source_message_id, chat_name, sender,
                original_filename, normalized_filename, saved_path,
                received_at, file_size, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                file_id,
                file_id,
                "测试聊天",
                "other",
                "file.txt",
                "file.txt",
                saved_path,
                received_at,
                5,
                "ready",
                received_at,
                received_at,
            ),
        )
        connection.commit()
    return received_at


def index_has(store, file_id):
    with store._connect() as connection:
        row = connection.execute(
            "SELECT 1 FROM inbound_files WHERE file_id=?", (file_id,)
        ).fetchone()
    return row is not None


def test_unlink_failure_keeps_index_then_retries(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    managed_file = store.download_root / "chat" / "2026-01" / "msg" / "file.txt"
    managed_file.parent.mkdir(parents=True)
    managed_file.write_bytes(b"hello")
    insert_expired_row(store, "file-locked", str(managed_file))

    original_unlink = Path.unlink
    failed = {"value": False}

    def flaky_unlink(self, *args, **kwargs):
        if not failed["value"]:
            failed["value"] = True
            raise PermissionError("file is in use")
        return original_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)

    assert store.cleanup_expired(retention_days=30) == 0
    assert index_has(store, "file-locked")
    assert managed_file.exists()

    assert store.cleanup_expired(retention_days=30) == 1
    assert not index_has(store, "file-locked")
    assert not managed_file.exists()

    assert store.cleanup_expired(retention_days=30) == 0


def test_empty_saved_path_removes_index(tmp_path):
    store = make_store(tmp_path)
    insert_expired_row(store, "file-no-path", None)

    assert store.cleanup_expired(retention_days=30) == 1
    assert not index_has(store, "file-no-path")


def test_missing_file_removes_index(tmp_path):
    store = make_store(tmp_path)
    missing = store.download_root / "chat" / "2026-01" / "msg" / "missing.txt"
    insert_expired_row(store, "file-missing", str(missing))

    assert store.cleanup_expired(retention_days=30) == 1
    assert not index_has(store, "file-missing")


def test_path_outside_managed_root_removes_index_and_keeps_file(tmp_path, caplog):
    store = make_store(tmp_path)
    outside = tmp_path / "outside" / "file.txt"
    outside.parent.mkdir()
    outside.write_bytes(b"outside")
    insert_expired_row(store, "file-outside", str(outside))

    with caplog.at_level("WARNING"):
        assert store.cleanup_expired(retention_days=30) == 1
    assert not index_has(store, "file-outside")
    assert outside.exists()
    assert "outside managed root" in caplog.text
