"""自动回复与过滤链路审查：仅内存替身和临时 SQLite，无外部请求。"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import ApplicationHandlerStop, MessageHandler

from modules.auto_reply_module import AutoReplyModule
from tests.conftest import FakeBot, FakeMessage, make_ctx
from tests.test_filters import make_module, make_update
from tests.test_handler_groups import FakeApp


@pytest.mark.parametrize("symbol", ["×", "÷"])
async def test_latin_filter_allows_arithmetic_symbols(db, symbol):
    mod = make_module(db)
    db.set_setting(1, "alphabet_latin", "1")
    msg = FakeMessage(1, text=f"价格计算：六{symbol}二")
    await mod.on_message(make_update(7, msg), make_ctx(FakeBot()))
    assert msg.replies == []
    assert db.get_intercept_logs(1) == []


@pytest.mark.parametrize("letter", ["A", "z", "é", "Ø", "Ā", "ɏ"])
async def test_latin_filter_still_blocks_letters(db, letter):
    mod = make_module(db)
    db.set_setting(1, "alphabet_latin", "1")
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, FakeMessage(1, text=letter)), make_ctx(FakeBot()))
    assert db.get_intercept_logs(1)[0]["reason"] == "alphabet_latin"


@pytest.mark.parametrize("buttons", ['[["旧格式按钮"]]', '[[null]]', '{"旧字段": "值"}'])
async def test_bad_button_shape_does_not_break_auto_reply(db, buttons):
    mod = make_module(db)
    db.add_auto_reply(1, "价格", "见官网", buttons=buttons)
    msg = FakeMessage(1, text="价格")
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, msg), make_ctx(FakeBot()))
    assert msg.replies == ["见官网"]


async def test_antiflood_log_keeps_via_bot_metadata(db):
    mod = make_module(db)
    db.set_setting(1, "flood_max_msgs", 1)
    bot = SimpleNamespace(id=555, username="OfflineBot")
    await mod.on_message(make_update(7, FakeMessage(1, text="你好", via_bot=bot)), make_ctx(None))
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, FakeMessage(2, text="你好", via_bot=bot)), make_ctx(None))
    log, = db.get_intercept_logs(1)
    assert log["reason"] == "antiflood"
    assert log["via_bot_id"] == 555
    assert log["via_bot_username"] == "OfflineBot"


@pytest.mark.parametrize("kind", ["filter", "alphabet_latin", "block_via_bot", "antiflood"])
async def test_log_failure_does_not_change_interception(db, monkeypatch, kind):
    mod = make_module(db)
    msg = FakeMessage(1, text="审查词", via_bot=SimpleNamespace(id=555, username="OfflineBot"))
    if kind == "filter":
        db.add_filter(1, "审查词")
    elif kind == "alphabet_latin":
        db.set_setting(1, kind, "1")
        msg.text = "hello"
    elif kind == "block_via_bot":
        db.set_setting(1, kind, "1")
    else:
        mod._is_flooding = Mock(return_value=True)
    monkeypatch.setattr(db, "add_intercept_log", Mock(side_effect=RuntimeError("offline log error")))
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, msg), make_ctx(None))


async def test_caption_filter_precedes_auto_reply_and_guard(db, monkeypatch):
    mod = make_module(db)
    db.add_filter(1, "审查词")
    db.add_auto_reply(1, "审查词", "不应触发")
    screen = AsyncMock()
    monkeypatch.setattr("modules.auto_reply_module.guard.screen", screen)
    msg = FakeMessage(1, caption="图片审查词")
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, msg), make_ctx(None))
    screen.assert_not_awaited()
    assert len(msg.replies) == 1 and "未发送" in msg.replies[0]


async def test_log_summary_is_bounded_and_uses_caption(db):
    mod = make_module(db)
    db.add_filter(1, "审查词")
    text = "审查词" + "长" * 300
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, FakeMessage(1, caption=text)), make_ctx(None))
    log, = db.get_intercept_logs(1)
    assert log["message_summary"] == text[:200]


@pytest.mark.parametrize("stop", [0, 1])
async def test_auto_reply_always_stops_and_only_first_rule_replies(db, stop):
    mod = make_module(db)
    db.add_auto_reply(1, "价格", "第一条", stop=stop)
    db.add_auto_reply(1, "价格", "第二条", stop=1 - stop)
    msg = FakeMessage(1, caption="价格")
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(make_update(7, msg), make_ctx(None))
    assert msg.replies == ["第一条"]


@pytest.mark.parametrize("mode,keyword,text,expected", [
    ("contains", "Hello", "say Hello", True),
    ("contains", "Hello", "HELLO", False),
    ("ci_contains", "Hello", "say HELLO", True),
    ("exact", "Hello", "Hello", True),
    ("exact", "Hello", "Hello!", False),
    ("startswith", "Hello", "Hello!", True),
    ("startswith", "Hello", "say Hello", False),
    ("regex", "hello|hi", "HELLO", True),
    ("regex", "hello|hi", "say hello", False),
    ("regex", "(", "hello", False),
    (None, "hello", "say hello", True),
])
def test_match_contract(mode, keyword, text, expected):
    assert AutoReplyModule._matches({"keyword": keyword, "match_type": mode}, text) is expected


def test_legacy_record_and_valid_button_configuration():
    assert AutoReplyModule._matches({"keyword": "价格"}, "问价格")
    assert AutoReplyModule._media_of({"keyword": "价格"}) == ("", "")
    row = {"buttons": json.dumps([[{"text": "官网", "url": "https://example.org"}]])}
    assert AutoReplyModule._reply_markup(row).inline_keyboard[0][0].text == "官网"


def test_rejected_album_keeps_rejection_for_all_parts_and_users_are_isolated(db):
    mod = make_module(db)
    db.set_setting(1, "flood_max_msgs", 1)
    assert not mod._is_flooding(7, now=100)
    assert all(mod._is_flooding(7, "album", now=100.1 + i * .1) for i in range(8))
    assert not mod._is_flooding(8, "album", now=101)
    assert not mod._is_flooding(7, "new-album", now=106)


def test_auto_reply_handler_filters_private_noncommand_messages(db):
    app = FakeApp()
    AutoReplyModule({"bot": {"admin_id": 99}, "tenant_id": 1}).setup(app)
    handlers = [(h, g) for h, g in app.handlers if isinstance(h, MessageHandler)]
    (handler, group), = handlers
    assert group == 0
    for chat_type, command, expected in [
        ("private", False, True), ("private", True, False), ("supergroup", False, False),
    ]:
        text = "/info" if command else "咨询"
        entities = [MessageEntity(MessageEntity.BOT_COMMAND, 0, len(text))] if command else []
        msg = Message(1, datetime.now(timezone.utc), Chat(7, chat_type),
                      from_user=User(7, "Offline", False), text=text, entities=entities)
        assert bool(handler.check_update(Update(1, message=msg))) is expected
