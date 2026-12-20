"""租户管理器：轮询任务失效处理测试。"""

import asyncio

from telegram.error import InvalidToken, NetworkError

from core.tenant_manager import TenantManager


def _manager(db):
    tm = TenantManager({})
    tm.db = db
    return tm


async def test_invalid_token_deactivates_tenant(db):
    db.add_tenant("123:abc", owner_user_id=10, bot_id=1,
                  bot_username="x_bot", bot_name="X")
    tid = db.get_active_tenants()[0]["id"]
    tm = _manager(db)
    stopped = []
    tm.stop_tenant = lambda t: stopped.append(t) or _noop()
    await tm._on_polling_failure(tid, InvalidToken())
    assert db.get_tenant(tid)["is_active"] == 0
    assert stopped == [tid]


async def test_other_error_keeps_tenant_active(db):
    db.add_tenant("123:abc", owner_user_id=10, bot_id=1,
                  bot_username="x_bot", bot_name="X")
    tid = db.get_active_tenants()[0]["id"]
    tm = _manager(db)
    called = []
    tm.stop_tenant = lambda t: called.append(t) or _noop()
    await tm._on_polling_failure(tid, NetworkError("boom"))
    assert db.get_tenant(tid)["is_active"] == 1
    assert called == []


def test_supervise_polling_missing_task_is_safe(db):
    tm = _manager(db)
    # 无对应 app/updater 时静默跳过，不抛异常。
    tm._supervise_polling(999)


async def _noop():
    await asyncio.sleep(0)


async def test_polling_start_failure_cleans_application(db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import core.tenant_manager as tenant_module

    tid = db.add_tenant("123:abc", owner_user_id=10, bot_id=1,
                        bot_username="x_bot", bot_name="X")
    tm = _manager(db)
    app = SimpleNamespace(
        initialize=AsyncMock(), start=AsyncMock(), running=True,
        stop=AsyncMock(), shutdown=AsyncMock(),
        updater=SimpleNamespace(
            running=False, start_polling=AsyncMock(side_effect=NetworkError("offline")),
            stop=AsyncMock()))
    monkeypatch.setattr(tenant_module, "build_application", lambda token: app)
    monkeypatch.setattr(tenant_module.ModuleLoader, "load_all", lambda self, app: None)

    assert await tm.start_tenant(db.get_tenant(tid)) is False
    assert tid not in tm.bots
    app.stop.assert_awaited_once()
    app.shutdown.assert_awaited_once()
    app.updater.stop.assert_not_awaited()


async def test_cancelled_start_cleans_application(db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import pytest

    import core.tenant_manager as tenant_module

    tid = db.add_tenant("123:abc", owner_user_id=10, bot_id=1,
                        bot_username="x_bot", bot_name="X")
    tm = _manager(db)
    app = SimpleNamespace(
        initialize=AsyncMock(), start=AsyncMock(), running=True,
        stop=AsyncMock(), shutdown=AsyncMock(),
        updater=SimpleNamespace(
            running=False, start_polling=AsyncMock(side_effect=asyncio.CancelledError),
            stop=AsyncMock()))
    monkeypatch.setattr(tenant_module, "build_application", lambda token: app)
    monkeypatch.setattr(tenant_module.ModuleLoader, "load_all", lambda self, app: None)

    with pytest.raises(asyncio.CancelledError):
        await tm.start_tenant(db.get_tenant(tid))
    assert tid not in tm.bots
    app.stop.assert_awaited_once()
    app.shutdown.assert_awaited_once()


async def test_stop_tenant_attempts_remaining_cleanup_after_updater_error(db):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    tm = _manager(db)
    app = SimpleNamespace(
        running=True, stop=AsyncMock(), shutdown=AsyncMock(),
        updater=SimpleNamespace(running=True, stop=AsyncMock(side_effect=RuntimeError("stop"))))
    tm.bots[1] = app

    await tm.stop_tenant(1)

    assert 1 not in tm.bots
    app.stop.assert_awaited_once()
    app.shutdown.assert_awaited_once()


async def test_scheduled_worker_follows_tenant_lifetime(db, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import core.tenant_manager as tenant_module
    import modules.scheduled_message_module as scheduled

    tid = db.add_tenant('fake', owner_user_id=10, bot_id=1,
                        bot_username='x_bot', bot_name='X')
    tm = TenantManager({'tenant_modules': ['modules.scheduled_message_module']})
    tenant = db.get_tenant(tid)
    first_tick = asyncio.Event()
    active = set()

    async def tick(self, app):
        worker = asyncio.current_task()
        active.add(worker)
        first_tick.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.discard(worker)

    monkeypatch.setattr(scheduled, '_STARTUP_DELAY', 0)
    monkeypatch.setattr(scheduled.ScheduledMessageModule, '_tick', tick)
    app = SimpleNamespace(
        initialize=AsyncMock(), start=AsyncMock(), running=True,
        stop=AsyncMock(), shutdown=AsyncMock(), bot=SimpleNamespace(delete_my_commands=AsyncMock()),
        create_task=asyncio.create_task, bot_data={},
        updater=SimpleNamespace(running=True, start_polling=AsyncMock(), stop=AsyncMock()))
    monkeypatch.setattr(tenant_module, 'build_application', lambda token: app)
    app.updater.start_polling.side_effect = NetworkError('offline')
    try:
        assert not await tm.start_tenant(tenant)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not first_tick.is_set(), 'failed startup left a scheduler running'
        app.updater.start_polling.side_effect = None
        for _ in range(2):
            first_tick.clear()
            assert await tm.start_tenant(tenant)
            await asyncio.wait_for(first_tick.wait(), timeout=1)
            assert len(active) == 1
            await tm.stop_tenant(tid)
            assert not active, 'worker still running after stop_tenant'
    finally:
        await tm.stop_all()
        for task in list(active):
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)
