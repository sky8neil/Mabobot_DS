import io
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

import app.plugins.image_editor.main as image_editor_main
from app.core.event_bus import Event, EventType
from app.plugins.image_editor.main import ImageEditorPlugin
from app.services.video_generation_config import DEFAULT_KEYWORDS


CHAT = "测试群"


class FakeWX:
    def __init__(self):
        self.messages = []

    def send_message(self, chat, text):
        self.messages.append((chat, text))


class FakeWorkers:
    def __init__(self):
        self.started = []
        self.stop_event = SimpleNamespace(is_set=lambda: False)

    def start(self, name, target, args=(), kwargs=None):
        self.started.append((args, kwargs or {}))


def _png_bytes(color):
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _ready_payload(path):
    return {"metadata": {"attachment": {"status": "ready", "path": str(path)}}}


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


def _add_message(con, seq, row_id, kind, chat=CHAT, payload=None, *, sender="用户",
                 sender_id="u1", deleted=0):
    con.execute(
        "INSERT INTO messages(seq, id, chat, occurred, sender, sender_id, content, kind, version, deleted, payload) "
        "VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            seq,
            row_id,
            chat,
            f"2026-12-30T00:00:{seq:02d}+08:00",
            sender,
            sender_id,
            f"[{kind}]",
            kind,
            1,
            deleted,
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


def _prepare_entry(plugin, monkeypatch, trigger="生图"):
    wx = FakeWX()
    workers = FakeWorkers()
    plugin.context = SimpleNamespace(workers=workers)
    monkeypatch.setattr(
        image_editor_main,
        "get_config",
        lambda key, default=None, plugin_name=None: trigger if key == "trigger_keyword" else default,
    )
    monkeypatch.setattr(
        "app.services.video_generation_config.read_settings",
        lambda: {"keywords": DEFAULT_KEYWORDS},
    )
    return wx, workers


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


def test_unarchived_instruction_does_not_fall_back_to_latest_image(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    event = Event(id="unarchived-event", data={"chat_name": CHAT})

    assert plugin._resolve_previous_image(CHAT, event) == (None, "无法定位当前指令")


def test_resolve_uses_logger_wx_action_alias_with_occurrence_time(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "instruction", "text")
    event = Event(id="event-wx", data={"chat_name": CHAT, "message_id": "wx-msg-1"})
    encoded_source_id = json.dumps(
        ["wx-msg-1", "2026-12-29T16:00:02.000000+00:00"],
        ensure_ascii=False,
    )
    _add_alias(con, encoded_source_id, "instruction", source="wx_action")

    assert plugin._resolve_previous_image(CHAT, event) == ("image-a", "")


def test_resolve_uses_archive_message_fields(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "instruction", "text")
    event = Event(
        id="event-archive",
        data={
            "chat_name": CHAT,
            "archive_message_id": "arch-1",
            "archive_source": "mabowx_delivery:test",
        },
    )
    _add_alias(con, "arch-1", "instruction", source="mabowx_delivery:test")

    assert plugin._resolve_previous_image(CHAT, event) == ("image-a", "")


def test_frozen_reference_does_not_change_when_new_image_arrives(plugin_and_db, tmp_path):
    plugin, con, _ = plugin_and_db
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    a_bytes = _png_bytes("red")
    b_bytes = _png_bytes("blue")
    image_a.write_bytes(a_bytes)
    image_b.write_bytes(b_bytes)
    _add_message(con, 1, "image-a", "image", payload=_ready_payload(image_a))
    _add_message(con, 2, "instruction", "text")
    event = Event(id="event-race", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    frozen_id, error = plugin._resolve_previous_image(CHAT, event)
    assert (frozen_id, error) == ("image-a", "")

    # B arrives before the worker reads the reference.
    _add_message(con, 3, "image-b", "image", payload=_ready_payload(image_b))
    assert plugin._read_previous_image(CHAT, frozen_id).data == a_bytes


def test_previous_image_pending_waits_for_a_instead_of_using_b(plugin_and_db, tmp_path, monkeypatch):
    plugin, con, _ = plugin_and_db
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    a_bytes = _png_bytes("red")
    b_bytes = _png_bytes("blue")
    image_a.write_bytes(a_bytes)
    image_b.write_bytes(b_bytes)
    _add_message(con, 1, "image-a", "image", payload={"metadata": {"attachment": {"status": "pending"}}})
    _add_message(con, 2, "instruction", "text")
    event = Event(id="event-pending", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    frozen_id, error = plugin._resolve_previous_image(CHAT, event)
    assert (frozen_id, error) == ("image-a", "")
    _add_message(con, 3, "image-b", "image", payload=_ready_payload(image_b))

    def mark_ready(_seconds):
        con.execute(
            "UPDATE messages SET payload=? WHERE id=?",
            (json.dumps(_ready_payload(image_a), ensure_ascii=False), "image-a"),
        )
        con.commit()

    monkeypatch.setattr(image_editor_main.time, "sleep", mark_ready)
    assert plugin._read_previous_image(CHAT, frozen_id).data == a_bytes


def test_recalled_previous_image_does_not_use_b(plugin_and_db, tmp_path):
    plugin, con, _ = plugin_and_db
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    image_a.write_bytes(_png_bytes("red"))
    image_b.write_bytes(_png_bytes("blue"))
    _add_message(con, 1, "image-a", "image", payload=_ready_payload(image_a))
    _add_message(con, 2, "instruction", "text")
    event = Event(id="event-recall", data={"chat_name": CHAT})
    _add_alias(con, event.id, "instruction")

    frozen_id, error = plugin._resolve_previous_image(CHAT, event)
    assert (frozen_id, error) == ("image-a", "")
    con.execute("UPDATE messages SET deleted=1 WHERE id='image-a'")
    con.commit()
    _add_message(con, 3, "image-b", "image", payload=_ready_payload(image_b))

    with pytest.raises(ValueError):
        plugin._read_previous_image(CHAT, frozen_id)


def test_same_text_different_senders_resolve_their_own_previous_row(plugin_and_db):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "instruction-1", "text", sender="甲", sender_id="u1")
    _add_message(con, 3, "instruction-2", "text", sender="乙", sender_id="u2")
    event1 = Event(id="event-same-1", data={"chat_name": CHAT})
    event2 = Event(id="event-same-2", data={"chat_name": CHAT})
    _add_alias(con, event1.id, "instruction-1")
    _add_alias(con, event2.id, "instruction-2")

    assert plugin._resolve_previous_image(CHAT, event1) == ("image-a", "")
    assert plugin._resolve_previous_image(CHAT, event2) == (None, "上一条不是图片")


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


def test_plugin_entry_rejects_consult_and_negation(plugin_and_db, monkeypatch):
    plugin, _con, _ = plugin_and_db
    wx, workers = _prepare_entry(plugin, monkeypatch)
    for index, message in enumerate(("生图失败怎么办", "不要生图 一只猫", "生图怎么收费")):
        event = Event(
            id=f"event-chat-{index}",
            data={"chat_name": CHAT, "message": message, "message_type": "text"},
            context={"wx": wx},
        )
        assert plugin.handle_text_message(event) is False
    assert workers.started == []
    assert wx.messages == []


def test_plugin_entry_keeps_custom_trigger_and_quote(plugin_and_db, monkeypatch, tmp_path):
    plugin, _con, _ = plugin_and_db
    wx, workers = _prepare_entry(plugin, monkeypatch, trigger="画图")
    event = Event(
        id="event-custom",
        data={"chat_name": CHAT, "message": "画图 一只猫", "message_type": "text"},
        context={"wx": wx},
    )
    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[2] == "一只猫"
    assert args[3] == ""
    assert args[4] is None

    quote = Event(
        id="event-quote",
        type=EventType.QUOTE_IMAGE_MESSAGE_RECEIVED,
        data={
            "chat_name": CHAT,
            "message": "画图 改成蓝色",
            "message_type": "quote",
            "has_quote_image": True,
            "quote_image_path": str(tmp_path / "quoted.png"),
        },
        context={"wx": wx},
    )
    assert plugin.handle_text_message(quote) is True
    args, _kwargs = workers.started[1]
    assert args[2] == "改成蓝色"
    assert args[3] == "quote"
    assert args[4] is None


def test_plugin_entry_imitate_previous_freezes_a_before_b(plugin_and_db, monkeypatch, tmp_path):
    plugin, con, _ = plugin_and_db
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    a_bytes = _png_bytes("red")
    image_a.write_bytes(a_bytes)
    image_b.write_bytes(_png_bytes("blue"))
    _add_message(con, 1, "image-a", "image", payload=_ready_payload(image_a))
    _add_message(con, 2, "instruction", "text")
    event = Event(
        id="event-imitate",
        data={"chat_name": CHAT, "message": "仿照上一张图 改成蓝色", "message_type": "text"},
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[3] == "previous"
    assert args[4] == "image-a"

    _add_message(con, 3, "image-b", "image", payload=_ready_payload(image_b))
    assert plugin._read_previous_image(CHAT, args[4]).data == a_bytes


def test_plugin_entry_ignores_ordinary_imitate_chat(plugin_and_db, monkeypatch):
    plugin, _con, _ = plugin_and_db
    event = Event(
        id="event-ordinary-imitate",
        data={"chat_name": CHAT, "message": "仿照这个格式写一段话", "message_type": "text"},
    )
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is False
    assert workers.started == []
    assert wx.messages == []


def test_plugin_entry_imitate_previous_without_alias_requires_quote(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    event = Event(
        id="event-no-alias",
        data={"chat_name": CHAT, "message": "仿照上一张图 改成蓝色", "message_type": "text"},
    )
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    assert workers.started == []
    assert wx.messages
    assert "引用" in wx.messages[-1][1]


def test_plugin_entry_imitate_previous_not_image_requires_quote(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "text-b", "text")
    _add_message(con, 3, "instruction", "text")
    event = Event(
        id="event-not-image",
        data={"chat_name": CHAT, "message": "仿照上一张图 改成蓝色", "message_type": "text"},
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    assert workers.started == []
    assert wx.messages
    assert "上一条不是图片" in wx.messages[-1][1]
    assert "引用" in wx.messages[-1][1]


def test_plugin_entry_prefixed_imitate_previous_freezes_a_before_b(plugin_and_db, monkeypatch, tmp_path):
    plugin, con, _ = plugin_and_db
    image_a = tmp_path / "a.png"
    image_b = tmp_path / "b.png"
    a_bytes = _png_bytes("red")
    image_a.write_bytes(a_bytes)
    image_b.write_bytes(_png_bytes("blue"))
    _add_message(con, 1, "image-a", "image", payload=_ready_payload(image_a))
    _add_message(con, 2, "instruction", "text")
    event = Event(
        id="event-prefixed-imitate",
        data={"chat_name": CHAT, "message": "生图 仿照上一张图 改成蓝色", "message_type": "text"},
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[2] == "仿照上一张图 改成蓝色"
    assert args[3] == "previous"
    assert args[4] == "image-a"

    _add_message(con, 3, "image-b", "image", payload=_ready_payload(image_b))
    assert plugin._read_previous_image(CHAT, args[4]).data == a_bytes


def test_plugin_entry_custom_trigger_imitate_previous_uses_previous(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "instruction", "text")
    event = Event(
        id="event-custom-imitate",
        data={"chat_name": CHAT, "message": "画图 仿照上一张图 改成蓝色", "message_type": "text"},
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch, trigger="画图")
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[2] == "仿照上一张图 改成蓝色"
    assert args[3] == "previous"
    assert args[4] == "image-a"


def test_plugin_entry_prefixed_imitate_previous_without_alias_requires_quote(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    event = Event(
        id="event-prefixed-no-alias",
        data={"chat_name": CHAT, "message": "生图 仿照上一张图 改成蓝色", "message_type": "text"},
    )
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    assert workers.started == []
    assert wx.messages
    assert "引用" in wx.messages[-1][1]


def test_plugin_entry_prefixed_imitate_previous_not_image_requires_quote(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "text-b", "text")
    _add_message(con, 3, "instruction", "text")
    event = Event(
        id="event-prefixed-not-image",
        data={"chat_name": CHAT, "message": "生图 仿照上一张图 改成蓝色", "message_type": "text"},
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    assert workers.started == []
    assert wx.messages
    assert "上一条不是图片" in wx.messages[-1][1]
    assert "引用" in wx.messages[-1][1]


def test_plugin_entry_prefixed_imitate_previous_quote_takes_priority(plugin_and_db, monkeypatch, tmp_path):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "instruction", "text")
    event = Event(
        id="event-prefixed-quote",
        type=EventType.QUOTE_IMAGE_MESSAGE_RECEIVED,
        data={
            "chat_name": CHAT,
            "message": "生图 仿照上一张图 改成蓝色",
            "message_type": "quote",
            "has_quote_image": True,
            "quote_image_path": str(tmp_path / "quoted.png"),
        },
    )
    _add_alias(con, event.id, "instruction")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event.context = {"wx": wx}

    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[2] == "仿照上一张图 改成蓝色"
    assert args[3] == "quote"
    assert args[4] is None


def test_plugin_entry_prefixed_ordinary_generation_keeps_no_reference(plugin_and_db, monkeypatch):
    plugin, _con, _ = plugin_and_db
    wx, workers = _prepare_entry(plugin, monkeypatch)
    event = Event(
        id="event-prefixed-plain",
        data={"chat_name": CHAT, "message": "生图 一只猫", "message_type": "text"},
        context={"wx": wx},
    )

    assert plugin.handle_text_message(event) is True
    args, _kwargs = workers.started[0]
    assert args[2] == "一只猫"
    assert args[3] == ""
    assert args[4] is None


def test_plugin_entry_ordinary_text_imitate_does_not_consume_recent_image(plugin_and_db, monkeypatch):
    plugin, con, _ = plugin_and_db
    _add_message(con, 1, "image-a", "image")
    _add_message(con, 2, "image-b", "image")
    wx, workers = _prepare_entry(plugin, monkeypatch)
    for index, message in enumerate(("仿照上面这段话写一封邮件", "仿照上一条消息写回复")):
        event = Event(
            id=f"event-text-imitate-{index}",
            data={"chat_name": CHAT, "message": message, "message_type": "text"},
            context={"wx": wx},
        )
        assert plugin.handle_text_message(event) is False
    assert workers.started == []
    assert wx.messages == []
