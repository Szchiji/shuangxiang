"""定时任务产品审查：仅临时 SQLite 与假 Bot，不连接外部服务。"""

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import TelegramError

import modules.scheduled_message_module as scheduled
from modules.scheduled_message_module import ScheduledMessageModule


def make_module(db):
    module = ScheduledMessageModule({"tenant_id": 1})
    module.tenant_id = 1
    module.db = db
    return module


def add_task(db, **kwargs):
    return db.add_scheduled_message(
        1, target_type="group", target_chat_id=-1, content="original", **kwargs)


@pytest.mark.parametrize("change", ["disable", "delete", "postpone", "edit"])
async def test_pending_batch_uses_current_task_state(db, change):
    add_task(db, repeat=0)
    second = add_task(db, repeat=0)
    sent = []

    async def send_message(**kwargs):
        sent.append(kwargs["text"])
        if len(sent) == 1:
            if change == "disable":
                db.set_scheduled_message_enabled(1, second, False)
            elif change == "delete":
                db.delete_scheduled_message(1, second)
            else:
                db.update_scheduled_message(
                    1, second, target_type="group", target_chat_id=-1,
                    content="edited", repeat=0,
                    next_run_at="2999-01-01 00:00:00" if change == "postpone" else None)
        return SimpleNamespace(message_id=len(sent))

    module = make_module(db)
    await module._tick(SimpleNamespace(bot=SimpleNamespace(send_message=send_message)))

    assert sent == (["original", "edited"] if change == "edit" else ["original"])
    if change == "disable":
        row = db.get_scheduled_message(1, second)
        assert row["enabled"] == 0
        assert row["last_message_id"] is None


@pytest.mark.parametrize("interval", ["invalid", 10**12])
async def test_invalid_repeat_interval_cannot_send_without_recording(db, interval):
    sid = add_task(db, interval_minutes=interval, repeat=1, delete_previous=1)
    db.mark_scheduled_message_sent(1, sid, message_id=99, next_run_at=None)
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=100)),
        delete_message=AsyncMock())
    module = make_module(db)

    for _ in range(2):
        await module._tick(SimpleNamespace(bot=bot))

    bot.send_message.assert_not_awaited()
    bot.delete_message.assert_not_awaited()
    row = db.get_scheduled_message(1, sid)
    assert row["enabled"] == 1
    assert row["last_message_id"] == 99


@pytest.mark.parametrize("msg_type", ["text", "photo", "video", "document"])
async def test_dispatch_all_supported_types_and_one_time_count(db, msg_type):
    sid = add_task(db, msg_type=msg_type, media_id="offline-file", repeat=0)
    bot = SimpleNamespace(**{
        name: AsyncMock(return_value=SimpleNamespace(message_id=123))
        for name in ("send_message", "send_photo", "send_video", "send_document")})
    module = make_module(db)
    app = SimpleNamespace(bot=bot)

    await module._tick(app)
    await module._tick(app)

    expected = "send_message" if msg_type == "text" else f"send_{msg_type}"
    for name, method in vars(bot).items():
        assert method.await_count == int(name == expected)
    row = db.get_scheduled_message(1, sid)
    assert row["enabled"] == 0
    assert row["last_message_id"] == 123


@pytest.mark.parametrize("repeat", [0, 1])
async def test_failed_send_can_recover_without_losing_previous_id(db, repeat):
    sid = add_task(db, repeat=repeat)
    db.mark_scheduled_message_sent(1, sid, message_id=77, next_run_at=None)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TelegramError("offline")))
    module = make_module(db)
    app = SimpleNamespace(bot=bot)

    await module._tick(app)
    row = db.get_scheduled_message(1, sid)
    assert row["enabled"] == 1
    assert row["last_message_id"] == 77
    if repeat:
        assert row["next_run_at"] > datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        await module._tick(app)
        assert bot.send_message.await_count == 1
        db.mark_scheduled_message_sent(1, sid, message_id=77, next_run_at=None)
    bot.send_message.side_effect = None
    bot.send_message.return_value = SimpleNamespace(message_id=88)
    await module._tick(app)
    row = db.get_scheduled_message(1, sid)
    assert row["last_message_id"] == 88
    assert row["enabled"] == repeat


async def test_tenant_isolation_and_enable_disable(db):
    sid = add_task(db, repeat=0, enabled=0)
    db.add_scheduled_message(
        2, target_type="group", target_chat_id=-2, content="other tenant", repeat=0)
    bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=10)))
    module = make_module(db)
    app = SimpleNamespace(bot=bot)
    await module._tick(app)
    bot.send_message.assert_not_awaited()
    db.set_scheduled_message_enabled(1, sid, True)
    await module._tick(app)
    await module._tick(app)
    bot.send_message.assert_awaited_once()
    assert bot.send_message.call_args.kwargs["text"] == "original"


async def test_background_recovers_from_tick_error_and_propagates_cancel(monkeypatch, db):
    module = make_module(db)
    module._tick = AsyncMock(side_effect=[RuntimeError("temporary DB error"), asyncio.CancelledError()])
    sleep = AsyncMock()
    monkeypatch.setattr(scheduled.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        await module.run_background(SimpleNamespace())
    assert module._tick.await_count == 2
    assert [call.args[0] for call in sleep.await_args_list] == [
        scheduled._STARTUP_DELAY, scheduled._POLL_INTERVAL]


async def test_cancelled_send_does_not_complete_task(db):
    sid = add_task(db, repeat=0)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=asyncio.CancelledError()))
    module = make_module(db)
    with pytest.raises(asyncio.CancelledError):
        await module._tick(SimpleNamespace(bot=bot))
    row = db.get_scheduled_message(1, sid)
    assert row["enabled"] == 1
    assert row["last_message_id"] is None


def test_next_run_uses_utc_and_minimum_interval():
    before = datetime.now(timezone.utc)
    result = ScheduledMessageModule._compute_next_run({"interval_minutes": -2})
    after = datetime.now(timezone.utc)
    computed = datetime.strptime(result, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    assert before + timedelta(seconds=59) <= computed <= after + timedelta(minutes=1)
