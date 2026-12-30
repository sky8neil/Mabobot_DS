import json
import sqlite3

import pytest

from app.core.event_bus import Event
from app.plugins.image_editor.main import ImageEditorPlugin


CHAT = "测试群"


def _create_db(path):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE messages(
            seq INTEGER PRIMARY KEY, id TEXT UNIQUE NOT NULL,
            chat TEXT NOT NULL, occurred TEXT NOT NULL,
            sender TEXT NOT NULL, sender_id TEXT NOT NULL,
            content TEXT NOT NULL, kind TEXT NOT NULL,
            search_text TEXT NOT NULL DEFAULT '',
            version INTEGER NOT NULL, deleted INTEGER NOT NULL DEFAULT 0,
            payload TEXT NOT NULL);
        CREATE TABLE aliases(
            chat TEXT NOT NULL, source TEXT NOT NULL, source_id TEXT NOT NULL,
            message_id TEXT NOT NULL, PRIMARY KEY(chat, source, source_id));
        """
    )
    con.commit()
    return con


def _add_message(con, seq, row_id, kind, chat=CHAT, payload=None):
    con.execute(
        "INSERT INTO messages(seq, id, chat, occurred, sender, sender_id, content, kind, version, deleted, payload) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            seq,
            row_id,
            chat,
            f"2026-12-30T00:00:{seq:02d}+08:00",
            "用户",
            "u1",
            f"[{kind}]",
            kind,
            1,
            0,
            json.dumps(payload or {}, ensure_ascii=False),
        ),
    )
    con.commit()


def _add_alias(con, source_id, message_id, chat=CHAT, source="event_bus"):
    con.execute(
        "INSERT INTO aliases(chat, source, source_id, message_id) VALUES(?, ?, ?, ?)",
        (chat, source, source_id, message_id),
    )
    con.commit()


@pytest.fixture
def plugin_and_db(tmp_path, monkeypatch):
    db_path = tmp_path / "index.sqlite3"
    con = _create_db(db_path)
    plugin = ImageEditorPlugin.__new__(ImageEditorPlugin)
    monkeypatch.setattr(plugin, "_archive_db_path", lambda: db_path)
    try:
        yield plugin, con, db_path
    finally:
        con.close()


def test_previous_image_is_row_before_current_instruction(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "image-b", "image")
    _add_message(con, 3, "instruction", "text")
    event = Event(id="event-1", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    assert plugin._resolve_previous_image(CHAT, event) == ("image-b", "")


def test_previous_message_not_image(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "text-b", "text")
    _add_message(con, 3, "instruction", "text")
    event = Event(id="event-2", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    assert plugin._resolve_previous_image(CHAT, event) == (None, "上一条不是图片")


def test_unarchived_instruction_falls_back_to_latest_image(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    event = Event(id="unarchived-event", data={"chat_name": CHAT})

    assert plugin._resolve_previous_image(CHAT, event) == ("image-a", "")


def test_frozen_reference_does_not_change_when_new_image_arrives(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "image-b", "image")
    _add_message(con, 3, "instruction", "text")
    event = Event(id="event-race", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    frozen_id, error = plugin._resolve_previous_image(CHAT, event)
    assert (frozen_id, error) == ("image-b", "")

    _add_message(con, 4, "image-c", "image")
    assert frozen_id == "image-b"


def test_missing_archive_db_returns_error(plugin_and_db, tmp_path, monkeypatch):
    plugin, _con, _ = plugin_and_db
    missing = tmp_path / "does-not-exist" / "index.sqlite3"
    monkeypatch.setattr(plugin, "_archive_db_path", lambda: missing)
    event = Event(id="event-missing", data={"chat_name": CHAT})

    assert plugin._resolve_previous_image(CHAT, event) == (None, "没有上一条消息")


def test_read_previous_image_missing_row_raises(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")

    with pytest.raises(ValueError):
        plugin._read_previous_image(CHAT, "missing-id")
