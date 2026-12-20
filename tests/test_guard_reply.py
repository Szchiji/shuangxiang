"""人工成功回复的信任升级；不访问 Telegram 或真实 guard store。"""

import types
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

from modules import private_chat_module as private_chat
from modules.auto_reply_module import AutoReplyModule
from tests.conftest import FakeBot, FakeMessage, make_ctx
from tests.test_handler_groups import FakeApp
from tests.test_private_chat import make_module

TARGET = 42


@pytest.fixture
def trust(db, monkeypatch):
    assert db.add_tenant("test-token", 99) == 1
    call = Mock()
    monkeypatch.setattr(private_chat, "trust_after_reply", call)
    return call


def reply_update(db, mod, sender_id=99, *, album=False, is_bot=False):
    sender = types.SimpleNamespace(
        id=sender_id, is_bot=is_bot, username="staff", full_name="Staff")
    msg = FakeMessage(
        201, text="人工回复", chat_id=mod._manage_group() or sender_id,
        reply_to_message=FakeMessage(900), media_group_id="REPLY" if album else None)
    msg.from_user = sender
    msg.message_thread_id = 500
    db.save_message_map(mod.tenant_id, 900, TARGET, 10)
    db.set_topic(mod.tenant_id, 500, TARGET)
    return types.SimpleNamespace(
        message=msg, effective_message=msg, effective_user=sender,
        effective_chat=types.SimpleNamespace(id=msg.chat_id))


async def deliver(mod, ctx, update, *, album=False):
    if mod._manage_group() is None:
        await mod.on_private(update, ctx)
    else:
        await mod.on_group(update, ctx)
    if album and mod._albums:
        buf = mod._albums["REPLY"]
        buf["task"].cancel()
        await mod._flush_admin_album_later(ctx, "REPLY")


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, -100])
@pytest.mark.parametrize("album", [False, True])
@pytest.mark.parametrize("role", ["owner", "admin", "support"])
async def test_successful_human_reply_trusts_once(db, trust, group, album, role):
    mod = make_module(db, manage_group=group)
    mod._album_delay = 3600
    sender_id = 99 if role == "owner" else 88
    if role != "owner":
        db.upsert_staff(mod.tenant_id, sender_id, role=role)
    ctx = make_ctx(FakeBot())
    update = reply_update(db, mod, sender_id, album=album)

    # 升级必须发生在 Telegram 复制成功之后。
    method = "copy_messages" if album else "copy_message"
    trust.side_effect = lambda *_: ctx.bot.of(method) or pytest.fail("尚未复制")
    await deliver(mod, ctx, update, album=album)

    assert len(ctx.bot.of(method)) == 1
    trust.assert_called_once_with(db, mod.tenant_id, TARGET)


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
@pytest.mark.parametrize("sender", ["ordinary", "bot", "other_tenant"])
async def test_nonstaff_group_reply_keeps_route_without_trust(db, trust, album, sender):
    mod = make_module(db, manage_group=-100)
    mod._album_delay = 3600
    sender_id = 99 if sender == "bot" else 88
    if sender == "other_tenant":
        assert db.add_tenant("other-token", 77) == 2
        db.upsert_staff(2, sender_id, role="admin")
    ctx = make_ctx(FakeBot())
    update = reply_update(db, mod, sender_id, album=album, is_bot=sender == "bot")
    await deliver(mod, ctx, update, album=album)

    method = "copy_messages" if album else "copy_message"
    assert len(ctx.bot.of(method)) == (0 if sender == "bot" else 1)
    trust.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, -100])
@pytest.mark.parametrize("album", [False, True])
async def test_banned_recipient_never_trusted(db, trust, group, album):
    mod = make_module(db, manage_group=group)
    mod._album_delay = 3600
    ctx = make_ctx(FakeBot())
    update = reply_update(db, mod, album=album)
    db.upsert_tenant_user(mod.tenant_id, TARGET, "alice", "Alice")
    db.ban_user(mod.tenant_id, TARGET)
    await deliver(mod, ctx, update, album=album)
    trust.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("group", [None, -100])
@pytest.mark.parametrize("album", [False, True])
async def test_copy_failure_never_trusts(db, trust, monkeypatch, group, album):
    mod = make_module(db, manage_group=group)
    mod._album_delay = 3600
    ctx = make_ctx(FakeBot())
    method = "copy_messages" if album else "copy_message"
    failed = AsyncMock(side_effect=TelegramError("offline failure"))
    setattr(ctx.bot, method, failed)
    monkeypatch.setattr(private_chat.asyncio, "sleep", AsyncMock())
    update = reply_update(db, mod, album=album)
    await deliver(mod, ctx, update, album=album)
    assert failed.await_count == (2 if album else 1)
    assert any("发送失败" in text for text in update.message.replies)
    trust.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("result", [[], None])
async def test_empty_album_copy_result_never_trusts(db, trust, result):
    mod = make_module(db)
    ctx = make_ctx(FakeBot())
    update = reply_update(db, mod, album=True)
    ctx.bot.copy_messages = AsyncMock(return_value=result)
    await deliver(mod, ctx, update, album=True)
    ctx.bot.copy_messages.assert_awaited_once()
    trust.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
@pytest.mark.parametrize("error", [RuntimeError("store unavailable"), TelegramError("store error")])
async def test_trust_failure_logged_without_redelivery(db, trust, caplog, album, error):
    mod = make_module(db)
    mod._album_delay = 3600
    mod._ack = AsyncMock()
    trust.side_effect = error
    ctx = make_ctx(FakeBot())
    update = reply_update(db, mod, album=album)
    await deliver(mod, ctx, update, album=album)
    assert len(ctx.bot.of("copy_messages" if album else "copy_message")) == 1
    trust.assert_called_once_with(db, mod.tenant_id, TARGET)
    mod._ack.assert_awaited_once_with(update.message)
    assert any(record.exc_info for record in caplog.records)
    assert update.message.replies == []


@pytest.mark.asyncio
async def test_album_retry_then_success_trusts_once(db, trust, monkeypatch):
    mod = make_module(db)
    mod._album_delay = 3600
    ctx = make_ctx(FakeBot())
    ctx.bot.copy_messages = AsyncMock(side_effect=[TelegramError("retry"), [object()]])
    sleep = AsyncMock()
    monkeypatch.setattr(private_chat.asyncio, "sleep", sleep)
    update = reply_update(db, mod, album=True)
    await deliver(mod, ctx, update, album=True)
    assert ctx.bot.copy_messages.await_count == 2
    sleep.assert_any_await(2)
    trust.assert_called_once_with(db, mod.tenant_id, TARGET)


@pytest.mark.asyncio
async def test_dm_album_continuation_trusts_only_after_flush(db, trust):
    mod = make_module(db)
    mod._album_delay = 3600
    ctx = make_ctx(FakeBot())
    first = reply_update(db, mod, album=True)
    await mod.on_private(first, ctx)
    second = reply_update(db, mod, album=True)
    second.message.message_id = 202
    second.message.reply_to_message = None
    await mod.on_private(second, ctx)
    trust.assert_not_called()
    mod._albums["REPLY"]["task"].cancel()
    await mod._flush_admin_album_later(ctx, "REPLY")
    assert ctx.bot.of("copy_messages")[0]["message_ids"] == [201, 202]
    trust.assert_called_once_with(db, mod.tenant_id, TARGET)


@pytest.mark.asyncio
async def test_user_incoming_and_away_and_auto_reply_do_not_trust(db, trust):
    mod = make_module(db)
    mod._away_sent = {}
    mod.sent_ack = ""
    db.set_setting(1, "away_on", "1")
    db.set_setting(1, "away_msg", "离开自动回复")
    sender = types.SimpleNamespace(id=TARGET, username="alice", full_name="Alice", is_bot=False)
    msg = FakeMessage(10, text="你好")
    update = types.SimpleNamespace(message=msg, effective_user=sender)
    await mod.on_private(update, make_ctx(FakeBot()))
    assert "离开自动回复" in msg.replies

    auto = AutoReplyModule.__new__(AutoReplyModule)
    auto.db, auto.tenant_id, auto.admin_id = db, 1, 99
    db.set_setting(1, "antiflood", "0")
    db.add_auto_reply(1, "你好", "关键词自动回复")
    with pytest.raises(ApplicationHandlerStop):
        await auto.on_message(update, make_ctx(FakeBot()))
    assert "关键词自动回复" in msg.replies
    trust.assert_not_called()


@pytest.mark.parametrize("chat_type", ["private", "supergroup"])
def test_commands_excluded_from_reply_handlers(db, trust, chat_type):
    app = FakeApp()
    private_chat.PrivateChatModule({"bot": {"admin_id": 99}, "tenant_id": 1}).setup(app)
    msg = Message(
        1, datetime.now(timezone.utc), Chat(99, chat_type),
        from_user=User(99, "Owner", False), text="/info",
        entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, 5)])
    update = Update(1, message=msg)
    handlers = [handler for handler, _ in app.handlers
                if handler.callback.__name__ in ("on_private", "on_group")]
    assert len(handlers) == 2
    assert all(not handler.check_update(update) for handler in handlers)
    trust.assert_not_called()
