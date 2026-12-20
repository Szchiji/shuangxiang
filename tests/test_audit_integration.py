"""跨模块回归：临时 SQLite 和本地消息替身。"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import RetryAfter, TelegramError

from core.webapp import _parse_scheduled_message_body
from tests.conftest import FakeBot, make_ctx
from tests.test_audit_schedule import add_task
from tests.test_audit_schedule import make_module as scheduled
from tests.test_filters import make_module as filters
from tests.test_private_chat import USER, make_module


async def test_switch_group_preserves_each_mapping(db):
    mod = make_module(db)
    mod._manage_group = lambda: db.get_manage_group(1)
    ctx = make_ctx(FakeBot())
    db.set_manage_group(1, -100)
    db.set_topic(1, 500, USER.id)
    db.set_manage_group(1, -200)
    assert db.get_topic_user(1, 500) is None
    assert db.get_user_topic(1, USER.id) is None
    await mod._ensure_topic(ctx, -200, USER)
    assert len(ctx.bot.of('create_forum_topic')) == 1
    db.set_topic(1, 500, 99)
    for group, target in [(-100, USER.id), (None, None), (-200, 99), (-200, 99)]:
        db.set_manage_group(1, group)
        assert db.get_topic_user(1, 500) == target
    db.delete_tenant(1)
    db.set_manage_group(1, -100)
    assert db.get_topic_user(1, 500) is None


async def test_group_switch_during_topic_creation(db):
    mod = make_module(db)
    mod._manage_group = lambda: db.get_manage_group(1)
    db.set_manage_group(1, -100)
    ctx = make_ctx(FakeBot())

    async def create(**kwargs):
        db.set_manage_group(1, -200)
        return SimpleNamespace(message_thread_id=500)

    ctx.bot.create_forum_topic = create
    with pytest.raises(TelegramError):
        await mod._ensure_topic(ctx, -100, USER)
    assert db.get_topic_user(1, 500) is None
    assert not ctx.bot.of('send_message')


def test_interleaved_albums_keep_first_decision(db):
    mod = filters(db)
    db.set_setting(1, 'flood_max_msgs', 1)
    outcomes = [mod._is_flooding(7, group, now=100+i/10) for i, group in enumerate('ABABA')]
    assert outcomes == [False, True, False, True, False]
    assert len(mod._flood[7]) == 2


@pytest.mark.parametrize('repeat,limited', [(1, False), (0, True), (1, True)])
async def test_failed_scheduled_sends_only_move_retry_time(db, repeat, limited):
    sid = add_task(db, repeat=repeat, interval_minutes=1)
    exc = RetryAfter(180) if limited else TelegramError('offline')
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=exc))
    start = datetime.now(timezone.utc).replace(microsecond=0)
    await scheduled(db)._tick(SimpleNamespace(bot=bot))
    row = db.get_scheduled_message(1, sid)
    assert row['last_sent_at'] is None and row['last_message_id'] is None
    assert row['enabled'] == 1
    earliest = start + timedelta(seconds=180 if limited else 60)
    assert row['next_run_at'] and row['next_run_at'] >= earliest.strftime('%Y-%m-%d %H:%M:%S')


def test_scheduler_rejects_unrepresentable_intervals():
    with pytest.raises(ValueError, match='interval_minutes'):
        _parse_scheduled_message_body({'target_chat_id': '-100123', 'content': 'hi',
                                       'interval_minutes': 10**12})
