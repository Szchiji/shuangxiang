"""平台产品审查回归：仅临时数据库与假消息/租户管理器。"""

import types
from unittest.mock import AsyncMock

import pytest

from modules.platform_module import PLATFORM_TID, SK_PLATFORM_START_TEXT
from tests.test_platform import (
    FakeMessage,
    FakeQuery,
    _callbacks,
    make_cbk_update,
    make_pf,
    make_text_update,
)

TOKEN = "123456:" + "A" * 35  # 合成占位符，不是真实凭据


def context(**kwargs):
    return types.SimpleNamespace(
        chat_data={"awaiting_token": True},
        user_data={"pf_admin_flow": "text"},
        args=[],
        application=types.SimpleNamespace(bot_data={}),
        **kwargs,
    )


def user_update(text=None):
    update = make_text_update(99, FakeMessage(text))
    update.effective_user.username = "owner"
    update.effective_user.full_name = "Owner"
    return update


@pytest.mark.asyncio
@pytest.mark.parametrize("command", ["cmd_start", "cmd_newbot", "cmd_mybots"])
async def test_commands_leave_previous_admin_input(db, command):
    pf, ctx = make_pf(db), context()
    await getattr(pf, command)(user_update(), ctx)
    assert "pf_admin_flow" not in ctx.user_data
    assert bool(ctx.chat_data.get("awaiting_token")) == (command == "cmd_newbot")


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["newbot", "create", "faq", "mybots", "admin", "admin:text"])
async def test_callbacks_switch_input_mode(db, action):
    pf, ctx = make_pf(db), context()
    query = FakeQuery(99, f"pf:{action}")
    await pf.on_callback(make_cbk_update(query), ctx)
    assert bool(ctx.chat_data.get("awaiting_token")) == (action == "newbot")
    assert ctx.user_data.get("pf_admin_flow") == ("text" if action == "admin:text" else None)
    if action == "newbot":
        pf._create_bot = AsyncMock()
        await pf.on_text(user_update(TOKEN), ctx)
        pf._create_bot.assert_awaited_once()
        assert db.get_setting(PLATFORM_TID, SK_PLATFORM_START_TEXT) is None


def test_inactive_tenant_still_visible_and_deletable(db):
    pf = make_pf(db)
    tid = db.add_tenant(TOKEN, 99, bot_username="offline_bot")
    db.deactivate_tenant(tid)
    text, markup = pf._mybots_view(99)
    assert "offline_bot" in text
    assert "停用" in text
    assert f"pf:delask:{tid}" in _callbacks(markup)
    assert f"#{tid}" in text  # /delbot 接收实际编号，而不是用户列表序号


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True])
async def test_start_failure_stays_manageable(db, raises):
    pf, ctx = make_pf(db), context()
    tm = types.SimpleNamespace(
        validate_token=AsyncMock(return_value=types.SimpleNamespace(
            id=4242, username="test_clone_bot", full_name="Clone")),
        start_tenant=AsyncMock(side_effect=RuntimeError("offline setup failure"))
        if raises else AsyncMock(return_value=False),
        stop_tenant=AsyncMock(),
    )
    ctx.application.bot_data["tenant_manager"] = tm
    update = user_update()
    await pf._create_bot(update, ctx, TOKEN)
    tenant = db.get_tenant_by_token(TOKEN)
    assert tenant is not None and not tenant["is_active"]
    assert any("启动失败" in text for text, _ in update.message.replies)
    assert f"pf:delask:{tenant['id']}" in _callbacks(pf._mybots_view(99)[1])
    if raises:
        tm.stop_tenant.assert_awaited_once_with(tenant["id"])


@pytest.mark.asyncio
async def test_manager_unavailable_is_not_invalid_token(db):
    pf, ctx = make_pf(db), context()
    update = user_update()
    await pf._create_bot(update, ctx, TOKEN)
    assert "暂不可用" in update.message.replies[-1][0]
    assert db.get_tenant_by_token(TOKEN) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
async def test_delete_stop_failure_has_no_success_and_retains_record(db, callback):
    pf, ctx = make_pf(db), context()
    tid = db.add_tenant(TOKEN, 99, bot_username="test_clone_bot")
    ctx.application.bot_data["tenant_manager"] = types.SimpleNamespace(
        stop_tenant=AsyncMock(side_effect=RuntimeError("offline stop failure")))
    if callback:
        query = FakeQuery(99, f"pf:delyes:{tid}")
        await pf.on_callback(make_cbk_update(query), ctx)
        assert all("已删除" not in str(answer) for answer in query.answers)
        assert "失败" in query.edits[-1][0]
    else:
        ctx.args = [str(tid)]
        update = user_update()
        await pf.cmd_delbot(update, ctx)
        assert "失败" in update.message.replies[-1][0]
    assert db.get_tenant(tid) is not None


def test_health_truncates_before_html_escaping(db):
    pf = make_pf(db)
    tid = db.add_tenant(TOKEN, 99)
    error = "x" * 55 + "<ending"
    db.set_tenant_health(tid, last_error=error)
    text = pf._health_text()
    assert "&lt;" in text
    # 截断后 HTML 实体仍完整，不能出现旧实现产生的 '&l' 残片。
    assert "x" * 55 + "&l\n" not in text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["invalid_format", "duplicate", "validation_error"])
async def test_create_rejected_without_new_tenant_or_start(db, mode):
    pf, ctx = make_pf(db), context()
    tm = types.SimpleNamespace(
        validate_token=AsyncMock(side_effect=RuntimeError("offline validation error")),
        start_tenant=AsyncMock(),
    )
    ctx.application.bot_data["tenant_manager"] = tm
    if mode == "duplicate":
        db.add_tenant(TOKEN, 99)
    update = user_update()
    await pf._create_bot(update, ctx, "not-a-token" if mode == "invalid_format" else TOKEN)
    assert len(db.get_user_tenants(99)) == (1 if mode == "duplicate" else 0)
    tm.start_tenant.assert_not_awaited()
    if mode != "validation_error":
        tm.validate_token.assert_not_awaited()
    assert "创建成功" not in str(update.message.replies)


@pytest.mark.asyncio
async def test_cancel_clears_both_flows_and_does_not_create(db):
    pf, ctx = make_pf(db), context()
    update = user_update()
    await pf.cmd_cancel(update, ctx)
    assert not ctx.chat_data and not ctx.user_data
    pf._create_bot = AsyncMock()
    await pf.on_text(user_update(TOKEN), ctx)
    pf._create_bot.assert_not_awaited()
    assert "已取消" in update.message.replies[-1][0]


@pytest.mark.asyncio
async def test_newbot_with_argument_clears_old_state(db):
    pf, ctx = make_pf(db), context()
    ctx.args = [TOKEN]
    pf._create_bot = AsyncMock()
    await pf.cmd_newbot(user_update(), ctx)
    assert not ctx.chat_data and not ctx.user_data
    assert pf._create_bot.await_args.args[2] == TOKEN


@pytest.mark.asyncio
async def test_guided_input_ignores_unrelated_text_and_consumes_token_once(db):
    pf, ctx = make_pf(db), context()
    ctx.user_data.clear()
    pf._create_bot = AsyncMock()
    await pf.on_text(user_update("普通消息"), ctx)
    assert ctx.chat_data["awaiting_token"] is True
    pf._create_bot.assert_not_awaited()
    await pf.on_text(user_update(TOKEN), ctx)
    await pf.on_text(user_update(TOKEN), ctx)
    pf._create_bot.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", [False, True])
async def test_delete_success_stops_before_removing_data(db, callback):
    pf, ctx = make_pf(db), context()
    tid = db.add_tenant(TOKEN, 99, bot_username="test_clone_bot")

    async def stop(tid):
        assert db.get_tenant(tid) is not None

    tm = types.SimpleNamespace(stop_tenant=AsyncMock(side_effect=stop))
    ctx.application.bot_data["tenant_manager"] = tm
    if callback:
        query = FakeQuery(99, f"pf:delyes:{tid}")
        await pf.on_callback(make_cbk_update(query), ctx)
        assert "已删除" in query.edits[-1][0]
    else:
        ctx.args = [str(tid)]
        update = user_update()
        await pf.cmd_delbot(update, ctx)
        assert "已删除" in update.message.replies[-1][0]
    tm.stop_tenant.assert_awaited_once_with(tid)
    assert db.get_tenant(tid) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [[], ["abc"], ["99999"]])
async def test_delbot_bad_or_missing_id_is_non_destructive(db, args):
    pf, ctx = make_pf(db), context()
    tid = db.add_tenant(TOKEN, 99)
    ctx.args = args
    update = user_update()
    await pf.cmd_delbot(update, ctx)
    assert update.message.replies
    assert db.get_tenant(tid) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("flow,text", [("text", "  "), ("btns", "没有链接"), ("uname", "@@")])
async def test_invalid_admin_input_is_not_saved(db, flow, text):
    pf, ctx = make_pf(db), context()
    update = user_update(text)
    await pf._handle_admin_input(update, ctx, flow)
    assert "⚠️" in update.message.replies[-1][0]
    assert "pf_admin_flow" not in ctx.user_data
    assert db.get_setting(PLATFORM_TID, SK_PLATFORM_START_TEXT) is None


@pytest.mark.asyncio
async def test_clear_start_buttons(db):
    pf, ctx = make_pf(db), context()
    await pf._handle_admin_input(user_update("频道 - https://t.me/example"), ctx, "btns")
    assert len(pf._home_markup().inline_keyboard) == 5
    await pf._handle_admin_input(user_update("清空"), ctx, "btns")
    assert len(pf._home_markup().inline_keyboard) == 4
