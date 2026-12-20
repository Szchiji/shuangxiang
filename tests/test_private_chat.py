"""双向私聊中转测试：相册聚合、话题去重、话题模式回复提示。"""

import asyncio
import types

import pytest

from modules.private_chat_module import PrivateChatModule
from tests.conftest import FakeBot, FakeMessage, make_ctx


def make_module(db, manage_group=None, admin_id=99):
    mod = PrivateChatModule.__new__(PrivateChatModule)
    mod.db = db
    mod.tenant_id = 1
    mod.admin_id = admin_id
    mod.received = ""
    mod.sent_ack = "✅ 已发送成功，管理员会尽快回复你。"
    mod.bot_forward_blocked = "⛔ 暂不支持转发其他机器人的消息，请直接发送文字或原始内容。"
    mod._ack_delete_delay = 0
    mod._albums = {}
    mod._album_delay = 0.05
    mod._album_max = 10
    mod._topic_locks = {}
    mod._last_dm_user = None
    mod._manage_group = lambda: manage_group
    return mod


USER = types.SimpleNamespace(id=42, full_name="Alice", username="a")
USER2 = types.SimpleNamespace(id=43, full_name="Bob", username="b")


@pytest.mark.asyncio
async def test_user_album_to_dm_single_album(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    for i in range(3):
        mod._buffer_album(ctx, USER, FakeMessage(10 + i, media_group_id="G1"))
    await asyncio.sleep(0.2)
    cm = ctx.bot.of("forward_messages")
    assert len(cm) == 1
    assert cm[0]["message_ids"] == [10, 11, 12]
    # 一条 DM 头部
    assert len(ctx.bot.of("send_message")) == 1


@pytest.mark.asyncio
async def test_album_topics_no_duplicate_topic(db):
    mod = make_module(db, manage_group=-100)
    ctx = make_ctx(FakeBot())
    for i in range(3):
        mod._buffer_album(ctx, USER, FakeMessage(20 + i, media_group_id="G2"))
    # 相册 flush 与普通消息并发，争用话题创建
    await asyncio.gather(
        mod._flush_album_later(ctx, "G2"),
        mod._forward_to_topic(ctx, -100, USER, FakeMessage(30)),
    )
    assert len(ctx.bot.of("create_forum_topic")) == 1
    assert db.get_user_topic(1, USER.id) is not None


@pytest.mark.asyncio
async def test_full_album_flushes_immediately(db):
    """满 10 条的相册应立即 flush，不等待防抖延时。"""
    mod = make_module(db, manage_group=None)
    mod._album_delay = 10.0  # 故意设长，验证满员不会等待
    ctx = make_ctx(FakeBot())
    for i in range(10):
        mod._buffer_album(ctx, USER, FakeMessage(100 + i, media_group_id="G_FULL"))
    # 满员后应立即（不到 0.5 秒）flush，无需等待 10 秒
    await asyncio.sleep(0.1)
    cm = ctx.bot.of("forward_messages")
    assert len(cm) == 1
    assert len(cm[0]["message_ids"]) == 10


@pytest.mark.asyncio
async def test_admin_album_to_user(db):
    mod = make_module(db, manage_group=-100)
    mod._ack = staticmethod(lambda m: asyncio.sleep(0))
    ctx = make_ctx(FakeBot())
    for i in range(2):
        mod._buffer_admin_album(ctx, 42, FakeMessage(40 + i, media_group_id="G3"))
    await asyncio.sleep(0.2)
    cm = ctx.bot.of("copy_messages")
    assert len(cm) == 1
    assert cm[0]["chat_id"] == 42
    assert cm[0]["message_ids"] == [40, 41]


@pytest.mark.asyncio
async def test_topic_reply_hint_sent(db):
    mod = make_module(db, manage_group=-100)
    ctx = make_ctx(FakeBot())
    replied = FakeMessage(5, text="这是用户回复的原消息内容")
    msg = FakeMessage(50, text="我的回复", reply_to_message=replied)
    await mod._forward_to_topic(ctx, -100, USER, msg)
    hints = [c for c in ctx.bot.of("send_message")
             if "用户回复了" in c.get("text", "")]
    assert len(hints) == 1
    assert "原消息内容" in hints[0]["text"]


@pytest.mark.asyncio
async def test_no_reply_hint_when_not_reply(db):
    mod = make_module(db, manage_group=-100)
    ctx = make_ctx(FakeBot())
    msg = FakeMessage(51, text="普通消息")
    await mod._forward_to_topic(ctx, -100, USER, msg)
    hints = [c for c in ctx.bot.of("send_message")
             if "用户回复了" in c.get("text", "")]
    assert hints == []


def test_reply_snippet_truncates(db):
    mod = make_module(db)
    long = "x" * 200
    msg = FakeMessage(2, text="reply", reply_to_message=FakeMessage(1, text=long))
    snippet = mod._reply_snippet(msg)
    assert snippet is not None and len(snippet) <= 80 and snippet.endswith("…")


def test_user_label_escapes_markdown(db):
    mod = make_module(db)
    user = types.SimpleNamespace(
        id=7, full_name="A_B*C[d]", username="foo_bar")
    label = mod._user_label(user)
    # 使用 HTML 转义，避免用户名/昵称中的特殊字符导致实体解析失败
    assert "A_B*C[d]" in label
    assert "@foo_bar" in label
    assert "<code>7</code>" in label


@pytest.mark.asyncio
async def test_incoming_user_acks_and_autodeletes(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    msg = FakeMessage(60, text="你好")
    update = types.SimpleNamespace(message=msg, effective_user=USER)
    await mod._incoming_user(update, ctx)
    # 用户收到「已发送成功」轻提示
    assert any("已发送成功" in r for r in msg.replies)
    # 提示在延时（测试中为 0）后被自动删除
    await asyncio.sleep(0.05)
    assert ctx.bot.of("delete_message"), "应安排删除已送达提示"


@pytest.mark.asyncio
async def test_dm_header_only_on_sender_change(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    # 同一用户连续两条消息：仅首条带「新消息」头部
    await mod._forward_to_dm(ctx, USER, FakeMessage(70, text="一"))
    await mod._forward_to_dm(ctx, USER, FakeMessage(71, text="二"))
    headers = [c for c in ctx.bot.of("send_message")
               if "新消息" in c.get("text", "")]
    assert len(headers) == 1
    # 切换到另一位用户：再次提示一次头部
    await mod._forward_to_dm(ctx, USER2, FakeMessage(72, text="三"))
    headers = [c for c in ctx.bot.of("send_message")
               if "新消息" in c.get("text", "")]
    assert len(headers) == 2
    assert "Bob" in headers[1]["text"]
    # 三条用户消息均已转发（forward_message 各一次，保留原生转发头）
    assert len(ctx.bot.of("forward_message")) == 3


@pytest.mark.asyncio
async def test_forward_hint_dm(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    origin = types.SimpleNamespace(
        sender_user=types.SimpleNamespace(full_name="罗湖KK", username="kk"))
    msg = FakeMessage(80, text="哥，我回来上班了", forward_origin=origin)
    await mod._forward_to_dm(ctx, USER, msg)
    hints = [c for c in ctx.bot.of("send_message")
             if "转发自" in c.get("text", "")]
    assert len(hints) == 1
    assert "罗湖KK" in hints[0]["text"]


@pytest.mark.asyncio
async def test_no_forward_hint_when_not_forward(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    await mod._forward_to_dm(ctx, USER, FakeMessage(81, text="普通消息"))
    hints = [c for c in ctx.bot.of("send_message")
             if "转发自" in c.get("text", "")]
    assert hints == []


@pytest.mark.asyncio
async def test_forward_hint_topic(db):
    mod = make_module(db, manage_group=-100)
    ctx = make_ctx(FakeBot())
    origin = types.SimpleNamespace(chat=types.SimpleNamespace(title="某频道", username=None))
    msg = FakeMessage(82, text="频道帖子", forward_origin=origin)
    await mod._forward_to_topic(ctx, -100, USER, msg)
    hints = [c for c in ctx.bot.of("send_message")
             if "转发自" in c.get("text", "")]
    assert len(hints) == 1
    assert hints[0]["message_thread_id"] is not None
    assert "某频道" in hints[0]["text"]


def test_forward_origin_label_hidden_user(db):
    mod = make_module(db)
    origin = types.SimpleNamespace(sender_user_name="隐藏用户")
    label = mod._forward_origin_label(FakeMessage(1, forward_origin=origin))
    assert label == "隐藏用户"
    # 非转发消息返回 None
    assert mod._forward_origin_label(FakeMessage(2)) is None


def test_is_forwarded_from_bot(db):
    mod = make_module(db)
    origin = types.SimpleNamespace(
        sender_user=types.SimpleNamespace(full_name="AweBot", username="awe_bot", is_bot=True))
    assert mod._is_forwarded_from_bot(FakeMessage(1, forward_origin=origin))
    # 转发自普通用户（非机器人）不应被拦截
    human_origin = types.SimpleNamespace(
        sender_user=types.SimpleNamespace(full_name="Alice", username="a", is_bot=False))
    assert not mod._is_forwarded_from_bot(FakeMessage(2, forward_origin=human_origin))
    # 非转发消息不应被拦截
    assert not mod._is_forwarded_from_bot(FakeMessage(3))


@pytest.mark.asyncio
async def test_incoming_user_blocks_bot_forwarded_message(db):
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    origin = types.SimpleNamespace(
        sender_user=types.SimpleNamespace(full_name="AweBot", username="awe_bot", is_bot=True))
    msg = FakeMessage(90, text="转发的机器人消息", forward_origin=origin)
    update = types.SimpleNamespace(message=msg, effective_user=USER)
    await mod._incoming_user(update, ctx)
    # 用户收到拒收提示
    assert any("暂不支持转发其他机器人的消息" in r for r in msg.replies)
    # 消息未被转发给管理员
    assert ctx.bot.of("forward_message") == []
    assert ctx.bot.of("copy_message") == []


@pytest.mark.asyncio
async def test_incoming_user_banned_is_silently_ignored(db):
    mod = make_module(db, manage_group=None)
    db.upsert_tenant_user(mod.tenant_id, USER.id, USER.username, USER.full_name)
    db.ban_user(mod.tenant_id, USER.id)
    ctx = make_ctx(FakeBot())
    msg = FakeMessage(91, text="你好")
    update = types.SimpleNamespace(message=msg, effective_user=USER)
    await mod._incoming_user(update, ctx)
    # 被封禁用户不应收到任何回复
    assert msg.replies == []
    # 消息未被转发给管理员
    assert ctx.bot.of("forward_message") == []
    assert ctx.bot.of("copy_message") == []


VIA_BOT = types.SimpleNamespace(id=555, username="PostBot")


@pytest.mark.asyncio
async def test_incoming_user_records_via_bot(db):
    """用户通过某机器人（如群发器）发来的消息应记录来源机器人。"""
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    msg = FakeMessage(100, text="广告内容", via_bot=VIA_BOT)
    update = types.SimpleNamespace(message=msg, effective_user=USER)
    await mod._incoming_user(update, ctx)
    u = db.get_tenant_user(mod.tenant_id, USER.id)
    assert u["last_via_bot_id"] == VIA_BOT.id
    assert u["last_via_bot_username"] == VIA_BOT.username
    # 机器人未被封禁，消息应正常转发
    assert len(ctx.bot.of("forward_message")) == 1


@pytest.mark.asyncio
async def test_incoming_user_blocked_when_via_bot_banned(db):
    """若该「群发器」机器人已被封禁，任何借道它的消息都应被静默拦截。"""
    mod = make_module(db, manage_group=None)
    db.ban_bot(mod.tenant_id, VIA_BOT.id, VIA_BOT.username)
    ctx = make_ctx(FakeBot())
    msg = FakeMessage(101, text="广告内容", via_bot=VIA_BOT)
    update = types.SimpleNamespace(message=msg, effective_user=USER2)
    await mod._incoming_user(update, ctx)
    assert msg.replies == []
    assert ctx.bot.of("forward_message") == []


@pytest.mark.asyncio
async def test_cmd_ban_also_bans_via_bot(db):
    """/ban 用户时，若该用户最近借助某机器人发送消息，应一并封禁该机器人。"""
    mod = make_module(db, manage_group=None)
    ctx = make_ctx(FakeBot())
    incoming = FakeMessage(102, text="广告内容", via_bot=VIA_BOT)
    update_in = types.SimpleNamespace(message=incoming, effective_user=USER)
    await mod._incoming_user(update_in, ctx)

    reply_msg = FakeMessage(200, reply_to_message=FakeMessage(1001))
    reply_msg.replies = []
    ban_update = types.SimpleNamespace(
        message=reply_msg, effective_user=types.SimpleNamespace(id=mod.admin_id))
    ban_ctx = types.SimpleNamespace(bot=ctx.bot, args=[str(USER.id)])
    await mod.cmd_ban(ban_update, ban_ctx)

    assert db.is_banned(mod.tenant_id, USER.id)
    assert db.is_bot_banned(mod.tenant_id, VIA_BOT.id)
    assert any("已同时封禁群发器机器人" in r for r in reply_msg.replies)


@pytest.mark.asyncio
async def test_admin_dm_media_returns_file_id(db):
    """Admin sending media (not reply) gets file_id helper text."""
    from modules.private_chat_module import PrivateChatModule

    captured = {}

    class FakePhoto:
        file_id = "PHOTO_FILE_ID_XYZ"

    class FakeMsg:
        reply_to_message = None
        text = None
        caption = None
        photo = [FakePhoto()]
        video = None
        animation = None
        document = None
        audio = None
        voice = None
        chat_id = 99
        message_id = 1

        async def reply_text(self, text, **kw):
            captured["text"] = text

    mod = PrivateChatModule.__new__(PrivateChatModule)
    mod.db = db
    mod.tenant_id = 1
    mod.admin_id = 99
    mod._manage_group = lambda: None
    mod._resolve_target = lambda update: None

    update = types.SimpleNamespace(message=FakeMsg())
    await mod._admin_reply_dm(update, None)
    assert "file_id" in captured["text"]
    assert "PHOTO_FILE_ID_XYZ" in captured["text"]


@pytest.mark.asyncio
async def test_admin_dm_album_reply_is_merged(db):
    """管理员在 DM 回复相册时，后续无回复标记的分片仍属于同一相册。"""
    mod = make_module(db)
    mod._album_delay = 10.0
    db.save_message_map(1, 900, USER.id, 10)
    acknowledgements = []

    async def record_ack(msg):
        acknowledgements.append(msg.message_id)

    mod._ack = record_ack
    ctx = make_ctx(FakeBot())
    first = FakeMessage(
        200, chat_id=99, media_group_id="DM_REPLY",
        reply_to_message=FakeMessage(900))
    second = FakeMessage(201, chat_id=99, media_group_id="DM_REPLY")
    # 无回复标记的后续图片不应被误当作获取 file_id 的独立媒体。
    second.photo = [types.SimpleNamespace(file_id="TEST_PHOTO")]
    second.video = second.animation = second.document = None
    second.audio = second.voice = None
    for msg in (first, second):
        await mod._admin_reply_dm(types.SimpleNamespace(message=msg), ctx)
    assert ctx.bot.of("copy_message") == []
    assert second.replies == []
    assert acknowledgements == []
    for buf in mod._albums.values():
        buf["task"].cancel()
    await mod._flush_admin_album_later(ctx, "DM_REPLY")
    assert ctx.bot.of("copy_messages") == [{
        "chat_id": USER.id, "from_chat_id": 99, "message_ids": [200, 201]}]
    assert acknowledgements == [201]


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
async def test_closed_topic_is_reopened_before_forward_retry(db, album):
    """新消息/相册进入已关闭的会话，应恢复原话题再转发并给回执。"""
    from telegram.error import BadRequest

    class ClosedTopicBot(FakeBot):
        closed = True

        async def reopen_forum_topic(self, **kwargs):
            self.calls.append(("reopen_forum_topic", kwargs))
            self.closed = False
            return True

        async def forward_message(self, **kwargs):
            if self.closed:
                raise BadRequest("Topic_closed")
            return await super().forward_message(**kwargs)

        async def forward_messages(self, **kwargs):
            if self.closed:
                raise BadRequest("Topic_closed")
            return await super().forward_messages(**kwargs)

    mod = make_module(db, manage_group=-100)
    db.set_topic(1, 500, USER.id)
    ctx = make_ctx(ClosedTopicBot())
    msg = FakeMessage(300, text="新消息")
    if album:
        second = FakeMessage(301)
        mod._albums["CLOSED"] = {"user": USER, "messages": [msg, second]}
        await mod._flush_album_later(ctx, "CLOSED")
        ack_msg = second
        method = "forward_messages"
    else:
        await mod._incoming_user(types.SimpleNamespace(message=msg, effective_user=USER), ctx)
        ack_msg = msg
        method = "forward_message"
    assert ctx.bot.of("reopen_forum_topic") == [{
        "chat_id": -100, "message_thread_id": 500}]
    assert len(ctx.bot.of(method)) == 1
    assert db.get_user_topic(1, USER.id) == 500
    assert ctx.bot.of("create_forum_topic") == []
    assert any("已发送成功" in reply for reply in ack_msg.replies)
    await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("album", [False, True])
async def test_other_forward_errors_do_not_reopen_topic(db, album):
    """无关转发错误继续向上传递，不把所有失败都当作话题关闭。"""
    from telegram.error import BadRequest

    class FailingBot(FakeBot):
        async def forward_message(self, **kwargs):
            raise BadRequest("Message to forward not found")

        async def forward_messages(self, **kwargs):
            raise BadRequest("Message to forward not found")

        async def reopen_forum_topic(self, **kwargs):
            self.calls.append(("reopen_forum_topic", kwargs))

    mod = make_module(db, manage_group=-100)
    db.set_topic(1, 500, USER.id)
    ctx = make_ctx(FailingBot())
    msg = FakeMessage(300)
    with pytest.raises(BadRequest, match="Message to forward not found"):
        if album:
            await mod._forward_album_to_topic(ctx, -100, USER, [msg, FakeMessage(301)])
        else:
            await mod._forward_to_topic(ctx, -100, USER, msg)
    assert ctx.bot.of("reopen_forum_topic") == []
    assert msg.replies == []
