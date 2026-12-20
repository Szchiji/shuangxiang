"""订阅与自定义交互的离线产品回归；仅假 Bot 与临时数据库。"""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter, TelegramError
from telegram.helpers import escape_markdown

from modules.customize_module import (
    SK_FORCE_SUB,
    SK_FORCE_SUB_ON,
    SK_WELCOME_BTNS,
    SK_WELCOME_TEXT,
    load_button_rows,
    parse_buttons,
    reply_with_optional_media,
)
from tests.test_customize import (
    FakeBot,
    FakeMessage,
    _CbQuery,
    make_ctx,
    make_cz,
)


@pytest.mark.parametrize("url", ["https://", "http://", "tg://", "https://bad host/path"])
def test_buttons_ignore_incomplete_urls(url):
    assert parse_buttons(f"官网 - {url}") == []


@pytest.mark.parametrize("url", ["https://example.org/a?x=1", "tg://resolve?domain=example"])
def test_buttons_keep_supported_urls(url):
    assert parse_buttons(f"官网 - {url}")[0][0]["url"] == url


@pytest.mark.parametrize("rows", [42, [None], [[None]], [[{"text": 3, "url": "https://example.org"}]]])
def test_stored_malformed_button_rows_do_not_break_start(db, rows):
    db.set_setting(1, SK_WELCOME_BTNS, json.dumps(rows))
    assert load_button_rows(db, 1, SK_WELCOME_BTNS) == []


@pytest.mark.asyncio
async def test_ar_invalid_buttons_do_not_commit_or_drop_draft(db):
    cz = make_cz(db)
    ctx = make_ctx()
    state = {"flow": "ar", "step": "buttons", "buf": {"keyword": "价格", "reply": "见官网"}}
    ctx.user_data["cz"] = state
    msg = FakeMessage(text="官网 - 链接待补充")
    await cz._wizard_ar(msg, ctx, state)
    assert db.get_auto_replies(1) == []
    assert ctx.user_data["cz"] is state
    assert "按钮" in msg.replies[-1][0]
    await cz._wizard_ar(FakeMessage(text="官网 - https://example.org"), ctx, state)
    assert len(db.get_auto_replies(1)) == 1
    assert "cz" not in ctx.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize("screen", ["_show_welcome", "_start_welcome", "_show_ar", "_start_ar_edit"])
async def test_config_previews_escape_literal_markdown(db, screen):
    cz = make_cz(db)
    ctx = make_ctx()
    literal = "客服_入口[试用]"
    db.set_setting(1, SK_WELCOME_TEXT, literal)
    rid = db.add_auto_reply(1, literal, "回复")
    q = _CbQuery(99, "cz:welcome")
    method = getattr(cz, screen)
    await method(q, ctx, rid) if screen == "_start_ar_edit" else await method(q, ctx)
    text, kwargs = q.edits[0]
    assert kwargs["parse_mode"] == "Markdown"
    assert escape_markdown(literal, version=1) in text


@pytest.mark.asyncio
async def test_long_media_welcome_uses_separate_text_message():
    msg = FakeMessage()
    text = "欢迎" * 700
    markup = object()
    await reply_with_optional_media(msg, text, "photo", "offline-photo", reply_markup=markup)
    assert msg.media_replies[0][2]["caption"] is None
    assert msg.replies == [(text, {"reply_markup": markup, "parse_mode": None})]


@pytest.mark.asyncio
async def test_broadcast_retries_rate_limited_recipient_once(db, monkeypatch):
    cz = make_cz(db)
    for uid in (11, 22):
        db.upsert_tenant_user(1, uid, "offline", "Offline")
    bot = FakeBot()
    bot.copy_message = AsyncMock(side_effect=[RetryAfter(2), SimpleNamespace(message_id=1), TelegramError("blocked")])
    sleep = AsyncMock()
    monkeypatch.setattr("modules.customize_module.asyncio.sleep", sleep)
    assert await cz._broadcast(make_ctx(bot), 99, 5) == (1, 1)
    assert bot.copy_message.await_count == 3
    calls = bot.copy_message.await_args_list
    assert calls[0].kwargs == calls[1].kwargs
    assert 2 in [call.args[0] for call in sleep.await_args_list]


@pytest.mark.asyncio
async def test_broadcast_repeated_rate_limit_is_bounded(db, monkeypatch):
    db.upsert_tenant_user(1, 11, "offline", "Offline")
    bot = FakeBot()
    bot.copy_message = AsyncMock(side_effect=RetryAfter(1))
    monkeypatch.setattr("modules.customize_module.asyncio.sleep", AsyncMock())
    assert await make_cz(db)._broadcast(make_ctx(bot), 99, 5) == (0, 1)
    assert bot.copy_message.await_count == 2


@pytest.mark.asyncio
async def test_fsub_invalid_join_link_is_not_saved(db):
    cz = make_cz(db)
    ctx = make_ctx(FakeBot(bot_status="administrator"))
    ctx.user_data["cz"] = {"flow": "fsub"}
    await cz._wizard_fsub(FakeMessage(text="官方 | @offline | 链接待补充"), ctx)
    assert db.get_setting(1, SK_FORCE_SUB, "") == ""
    assert not db.get_bool_setting(1, SK_FORCE_SUB_ON, False)


@pytest.mark.asyncio
async def test_member_lookup_failure_keeps_other_channel_requirement_and_warns(db):
    cz = make_cz(db)
    cz._fsub_alerts = {}
    channels = [
        {"chat": "@unavailable", "title": "暂不可查", "url": "https://t.me/unavailable"},
        {"chat": "@required", "title": "仍需加入", "url": "https://t.me/required"},
    ]
    bot = FakeBot()
    bot.get_chat_member = AsyncMock(side_effect=[TelegramError("offline"), SimpleNamespace(status="left")])
    assert await cz._missing_subscriptions(make_ctx(bot), 7, channels) == [channels[1]]
    assert len(bot.sent) == 1 and bot.sent[0][0] == 99


@pytest.mark.asyncio
async def test_owner_alert_failure_does_not_change_fail_open(db):
    cz = make_cz(db)
    cz._fsub_alerts = {}
    bot = FakeBot(fail=True)
    bot.send_message = AsyncMock(side_effect=TelegramError("offline"))
    channels = [{"chat": "@offline", "title": "测试", "url": "https://t.me/offline"}]
    assert await cz._missing_subscriptions(make_ctx(bot), 7, channels) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [1024, 1025])
async def test_media_caption_length_boundary(length):
    msg = FakeMessage()
    text = "文" * length
    await reply_with_optional_media(msg, text, "photo", "offline-photo")
    caption = msg.media_replies[0][2]["caption"]
    if length == 1024:
        assert caption == text and msg.replies == []
    else:
        assert caption is None and msg.replies[0][0] == text


def test_malformed_button_does_not_discard_valid_neighbor(db):
    db.set_setting(1, SK_WELCOME_BTNS, json.dumps([
        [None, {"text": "官网", "url": "https://example.org"},
         {"text": "待补", "url": "https://"}], None,
    ]))
    keyboard = load_button_rows(db, 1, SK_WELCOME_BTNS)
    assert len(keyboard) == 1 and len(keyboard[0]) == 1
    assert keyboard[0][0].text == "官网"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,is_member,joined", [
    ("member", True, True), ("administrator", True, True),
    ("creator", True, True), ("owner", True, True),
    ("restricted", True, True), ("restricted", False, False),
    ("left", False, False), ("kicked", False, False),
])
async def test_subscription_member_status_matrix(db, status, is_member, joined):
    channel = {"chat": "@offline", "url": "https://t.me/offline"}
    bot = FakeBot(member_status=status, member_is_member=is_member)
    missing = await make_cz(db)._missing_subscriptions(make_ctx(bot), 7, [channel])
    assert missing == ([] if joined else [channel])
