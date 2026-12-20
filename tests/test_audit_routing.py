"""中转产品审查：只用假 Bot 和临时 SQLite，不调用外部服务。"""

import asyncio
import types
from unittest.mock import AsyncMock, Mock

import pytest

from modules import private_chat_module as private_chat
from modules.private_chat_module import _SK_FILTER_ADD
from tests.conftest import FakeBot, FakeMessage, make_ctx
from tests.test_panel import FakeQuery, make_cbk_update
from tests.test_private_chat import USER, make_module


@pytest.mark.parametrize("group", [None, -100])
@pytest.mark.parametrize("delivered", [0, 1])
@pytest.mark.asyncio
async def test_incomplete_incoming_album_does_not_ack_success(db, group, delivered):
    mod = make_module(db, manage_group=group)
    ctx = make_ctx(FakeBot())
    ctx.bot.forward_messages = AsyncMock(
        return_value=[types.SimpleNamespace(message_id=800 + i) for i in range(delivered)])
    messages = [FakeMessage(10), FakeMessage(11)]
    mod._albums["INCOMPLETE"] = {"user": USER, "messages": messages}

    await mod._flush_album_later(ctx, "INCOMPLETE")
    await asyncio.sleep(0)

    assert not any("已发送成功" in text for msg in messages for text in msg.replies)
    assert any("相册" in text and "未全部" in text
               for msg in messages for text in msg.replies)
    assert ctx.bot.forward_messages.await_count == 1  # 部分成功不可盲目整组重试


@pytest.mark.parametrize("group", [None, -100])
@pytest.mark.parametrize("delivered", [0, 1])
@pytest.mark.asyncio
async def test_incomplete_admin_album_does_not_react_success(
        db, monkeypatch, group, delivered):
    mod = make_module(db, manage_group=group)
    mod._ack = AsyncMock()
    trust = Mock()
    monkeypatch.setattr(private_chat, "trust_after_reply", trust)
    ctx = make_ctx(FakeBot())
    ctx.bot.copy_messages = AsyncMock(return_value=[object() for _ in range(delivered)])
    messages = [FakeMessage(10, chat_id=group or 99), FakeMessage(11, chat_id=group or 99)]
    for msg in messages:
        msg.from_user = types.SimpleNamespace(id=99, is_bot=False)
    mod._albums["INCOMPLETE"] = {"target": USER.id, "messages": messages}

    await mod._flush_admin_album_later(ctx, "INCOMPLETE")

    mod._ack.assert_not_awaited()
    if delivered:
        trust.assert_called_once_with(db, mod.tenant_id, USER.id)
    else:
        trust.assert_not_called()
    assert any("未全部" in text for msg in messages for text in msg.replies)
    assert ctx.bot.copy_messages.await_count == 1


@pytest.mark.asyncio
async def test_topic_name_fits_limit_and_keeps_user_id(db):
    mod = make_module(db, manage_group=-100)
    ctx = make_ctx(FakeBot())
    user = types.SimpleNamespace(id=1234567890, full_name="名" * 129, username="long")
    await mod._ensure_topic(ctx, -100, user)
    name = ctx.bot.of("create_forum_topic")[0]["name"]
    assert len(name) <= 128
    assert name.endswith(" · 1234567890")


@pytest.mark.parametrize("action", ["home", "filters"])
@pytest.mark.asyncio
async def test_leaving_filter_wizard_clears_pending_input(db, action):
    mod = make_module(db)
    ctx = make_ctx(FakeBot())
    ctx.user_data = {_SK_FILTER_ADD: {"step": "keyword"}}
    await mod.on_panel(make_cbk_update(FakeQuery(99, f"pc:{action}")), ctx)
    assert _SK_FILTER_ADD not in ctx.user_data
    msg = FakeMessage(20, text="普通客服回复")
    update = types.SimpleNamespace(effective_message=msg,
                                   effective_user=types.SimpleNamespace(id=99))
    await mod.on_filter_add_wizard(update, ctx)
    assert db.get_filters(1) == []
