"""定时消息模块（modules/scheduled_message_module.py）单元测试。"""

import types

import pytest
from telegram.error import TelegramError

from modules.scheduled_message_module import ScheduledMessageModule, build_markup


class _FakeBot:
    def __init__(self, fail_send=False):
        self.sent = []
        self.deleted = []
        self._mid = 100
        self.fail_send = fail_send

    async def send_message(self, **kw):
        if self.fail_send:
            raise TelegramError("boom")
        self.sent.append(("text", kw))
        self._mid += 1
        return types.SimpleNamespace(message_id=self._mid)

    async def send_photo(self, **kw):
        self.sent.append(("photo", kw))
        self._mid += 1
        return types.SimpleNamespace(message_id=self._mid)

    async def delete_message(self, **kw):
        self.deleted.append(kw)


def _make_module(config):
    mod = ScheduledMessageModule(config)
    mod.tenant_id = config.get("tenant_id")
    return mod


def test_build_markup_empty():
    assert build_markup("") is None
    assert build_markup("not-json") is None


def test_build_markup_valid():
    markup = build_markup('[[{"text": "官网", "url": "https://example.com"}]]')
    assert markup is not None
    assert markup.inline_keyboard[0][0].text == "官网"


@pytest.mark.asyncio
async def test_tick_sends_due_text_message_and_reschedules(db):
    tenant_id = db.add_tenant(
        token="test_token:XYZ", owner_user_id=1, bot_id=1,
        bot_username="testbot", bot_name="Test Bot")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-100123,
        content="hello", interval_minutes=15, repeat=1)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot()
    app = types.SimpleNamespace(bot=bot)

    await mod._tick(app)

    assert len(bot.sent) == 1
    kind, kw = bot.sent[0]
    assert kind == "text"
    assert kw["chat_id"] == "-100123"
    assert kw["text"] == "hello"

    row = db.get_scheduled_message(tenant_id, sid)
    assert row["enabled"] == 1
    assert row["last_message_id"] == 101
    assert row["next_run_at"] is not None

    # Not due again immediately since next_run_at is in the future.
    bot.sent.clear()
    await mod._tick(app)
    assert bot.sent == []


@pytest.mark.asyncio
async def test_tick_disables_once_only_message_after_send(db):
    tenant_id = db.add_tenant(
        token="test_token2:XYZ", owner_user_id=2, bot_id=2,
        bot_username="testbot2", bot_name="Test Bot 2")
    sid = db.add_scheduled_message(
        tenant_id, target_type="channel", target_chat_id="@mychannel",
        content="once", interval_minutes=10, repeat=0)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot()
    app = types.SimpleNamespace(bot=bot)

    await mod._tick(app)

    assert len(bot.sent) == 1
    row = db.get_scheduled_message(tenant_id, sid)
    assert row["enabled"] == 0
    assert row["next_run_at"] is None


@pytest.mark.asyncio
async def test_tick_deletes_previous_message_when_configured(db):
    tenant_id = db.add_tenant(
        token="test_token3:XYZ", owner_user_id=3, bot_id=3,
        bot_username="testbot3", bot_name="Test Bot 3")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="msg", interval_minutes=10, repeat=1, delete_previous=1)
    db.mark_scheduled_message_sent(tenant_id, sid, message_id=555, next_run_at=None)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot()
    app = types.SimpleNamespace(bot=bot)

    await mod._tick(app)

    assert bot.deleted == [{"chat_id": "-1", "message_id": 555}]
    assert len(bot.sent) == 1


@pytest.mark.asyncio
async def test_tick_does_not_disable_once_only_message_on_send_failure(db):
    tenant_id = db.add_tenant(
        token="test_token4:XYZ", owner_user_id=4, bot_id=4,
        bot_username="testbot4", bot_name="Test Bot 4")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="once", interval_minutes=10, repeat=0)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot(fail_send=True)
    app = types.SimpleNamespace(bot=bot)

    await mod._tick(app)

    assert bot.sent == []
    row = db.get_scheduled_message(tenant_id, sid)
    # Failed send must not permanently disable a one-time task; it stays
    # enabled and due so it can be retried on the next poll.
    assert row["enabled"] == 1
    assert row["last_message_id"] is None


@pytest.mark.asyncio
async def test_tick_reschedules_repeat_message_on_send_failure(db):
    tenant_id = db.add_tenant(
        token="test_token5:XYZ", owner_user_id=5, bot_id=5,
        bot_username="testbot5", bot_name="Test Bot 5")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="repeat", interval_minutes=10, repeat=1)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot(fail_send=True)
    app = types.SimpleNamespace(bot=bot)

    await mod._tick(app)

    row = db.get_scheduled_message(tenant_id, sid)
    assert row["enabled"] == 1
    assert row["last_message_id"] is None
    # Rescheduled into the future to avoid hammering retries every poll.
    assert row["next_run_at"] is not None


@pytest.mark.parametrize("buttons", ["null", "1", '"buttons"', '{"text": "x"}',
                                     '[null]', '[[null]]', '[["button"]]'])
def test_build_markup_invalid_structure_is_ignored(buttons):
    assert build_markup(buttons) is None


@pytest.mark.asyncio
async def test_tick_continues_after_unexpected_task_error(db):
    tenant_id = db.add_tenant(
        token="fake", owner_user_id=6, bot_id=6,
        bot_username="testbot6", bot_name="Test Bot 6")
    failed_sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="broken", repeat=0)
    good_sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="healthy", repeat=0)

    class PartiallyFailingBot(_FakeBot):
        async def send_message(self, **kw):
            if kw["text"] == "broken":
                raise ValueError("invalid local message data")
            return await super().send_message(**kw)

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = PartiallyFailingBot()
    await mod._tick(types.SimpleNamespace(bot=bot))

    assert [kw["text"] for _, kw in bot.sent] == ["healthy"]
    assert db.get_scheduled_message(tenant_id, failed_sid)["enabled"] == 1
    assert db.get_scheduled_message(tenant_id, good_sid)["enabled"] == 0


@pytest.mark.asyncio
async def test_restored_module_sends_overdue_but_not_future_or_disabled_tasks(db):
    tenant_id = db.add_tenant(
        token="fake", owner_user_id=7, bot_id=7,
        bot_username="testbot7", bot_name="Test Bot 7")
    overdue_sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="overdue", repeat=1, next_run_at="2000-01-01 00:00:00")
    db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="future", repeat=0, next_run_at="2999-01-01 00:00:00")
    db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="disabled", repeat=0, enabled=0)

    bot = _FakeBot()
    app = types.SimpleNamespace(bot=bot)
    for _ in range(2):
        mod = _make_module({"tenant_id": tenant_id})
        mod.db = db
        await mod._tick(app)

    assert [kw["text"] for _, kw in bot.sent] == ["overdue"]
    row = db.get_scheduled_message(tenant_id, overdue_sid)
    assert row["enabled"] == 1
    assert row["next_run_at"] > "2000-01-01 00:00:00"


@pytest.mark.asyncio
async def test_tick_sends_text_when_button_structure_is_invalid(db):
    tenant_id = db.add_tenant(
        token="fake", owner_user_id=8, bot_id=8,
        bot_username="testbot8", bot_name="Test Bot 8")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="still send", buttons='[[null]]', repeat=0)
    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = _FakeBot()

    await mod._tick(types.SimpleNamespace(bot=bot))

    assert len(bot.sent) == 1
    assert bot.sent[0][1]["reply_markup"] is None
    assert db.get_scheduled_message(tenant_id, sid)["enabled"] == 0


@pytest.mark.asyncio
async def test_tick_continues_sending_when_previous_delete_fails(db):
    tenant_id = db.add_tenant(
        token="fake", owner_user_id=9, bot_id=9,
        bot_username="testbot9", bot_name="Test Bot 9")
    sid = db.add_scheduled_message(
        tenant_id, target_type="group", target_chat_id=-1,
        content="replacement", delete_previous=1, repeat=0)
    db.mark_scheduled_message_sent(tenant_id, sid, message_id=555, next_run_at=None)

    class DeleteFailingBot(_FakeBot):
        async def delete_message(self, **kw):
            raise TelegramError("previous message cannot be deleted")

    mod = _make_module({"tenant_id": tenant_id})
    mod.db = db
    bot = DeleteFailingBot()
    app = types.SimpleNamespace(bot=bot)
    await mod._tick(app)
    await mod._tick(app)

    assert len(bot.sent) == 1
    row = db.get_scheduled_message(tenant_id, sid)
    assert row["last_message_id"] == 101
    assert row["enabled"] == 0
