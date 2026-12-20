"""运行时与装载审查：仅使用离线 Application、模块和内存替身。"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.ext import CommandHandler

import core.loader as loader_module
import core.tenant_manager as tenant_module
from core.app_factory import build_application
from core.base_module import BaseModule
from core.bot import ModularBot
from core.loader import ModuleLoader
from core.tenant_manager import TenantManager


@pytest.fixture
def runtime(monkeypatch):
    database = SimpleNamespace(set_tenant_health=Mock(), deactivate_tenant=Mock())
    monkeypatch.setattr(tenant_module, "Database", lambda: database)
    manager = TenantManager({})
    monkeypatch.setattr(ModuleLoader, "load_all", lambda self, app: None)
    tenant = dict(id=1, token="offline", owner_user_id=2,
                  bot_name="Offline", bot_username="offline_bot")
    apps = []

    def build(token):
        app = SimpleNamespace(
            initialize=AsyncMock(), start=AsyncMock(), running=True,
            stop=AsyncMock(), shutdown=AsyncMock(), bot_data={},
            bot=SimpleNamespace(delete_my_commands=AsyncMock()),
            create_task=asyncio.create_task,
            updater=SimpleNamespace(running=True, start_polling=AsyncMock(),
                                    stop=AsyncMock()),
        )
        apps.append(app)
        return app

    monkeypatch.setattr(tenant_module, "build_application", build)
    return manager, tenant, apps, build


async def test_concurrent_duplicate_start_creates_one_application(runtime, monkeypatch):
    manager, tenant, apps, build = runtime
    entered, release = asyncio.Event(), asyncio.Event()

    async def initialize():
        entered.set()
        await release.wait()

    def delayed_build(token):
        app = build(token)
        app.initialize.side_effect = initialize
        return app

    monkeypatch.setattr(tenant_module, "build_application", delayed_build)
    first = asyncio.create_task(manager.start_tenant(tenant))
    await entered.wait()
    second = asyncio.create_task(manager.start_tenant(tenant))
    await asyncio.sleep(0)
    release.set()
    try:
        assert await asyncio.gather(first, second) == [True, True]
        assert len(apps) == 1
    finally:
        await manager.stop_all()


@pytest.mark.parametrize("stop_all", [False, True])
async def test_stop_waits_for_inflight_start(runtime, monkeypatch, stop_all):
    manager, tenant, apps, build = runtime
    entered, release = asyncio.Event(), asyncio.Event()

    async def initialize():
        entered.set()
        await release.wait()

    def delayed_build(token):
        app = build(token)
        app.initialize.side_effect = initialize
        return app

    monkeypatch.setattr(tenant_module, "build_application", delayed_build)
    start = asyncio.create_task(manager.start_tenant(tenant))
    await entered.wait()
    stop = asyncio.create_task(manager.stop_all() if stop_all else manager.stop_tenant(1))
    await asyncio.sleep(0)
    release.set()
    try:
        await asyncio.gather(start, stop)
        assert manager.bots == {}
        apps[0].shutdown.assert_awaited_once()
    finally:
        await manager.stop_all()


@pytest.mark.parametrize("stage", ["build", "initialize", "polling"])
async def test_ordinary_start_failure_returns_false_and_cleans(runtime, monkeypatch, stage):
    manager, tenant, apps, build = runtime

    def broken_build(token):
        if stage == "build":
            raise ValueError("offline construction failure")
        app = build(token)
        target = app.initialize if stage == "initialize" else app.updater.start_polling
        target.side_effect = RuntimeError("offline lifecycle failure")
        return app

    monkeypatch.setattr(tenant_module, "build_application", broken_build)
    assert await manager.start_tenant(tenant) is False
    assert manager.bots == {}
    manager.db.set_tenant_health.assert_called_once()
    if apps:
        apps[0].shutdown.assert_awaited_once()


async def test_restart_waits_for_old_shutdown(runtime):
    manager, tenant, apps, _ = runtime
    assert await manager.start_tenant(tenant)
    entered, release = asyncio.Event(), asyncio.Event()

    async def shutdown():
        entered.set()
        await release.wait()

    apps[0].shutdown.side_effect = shutdown
    stop = asyncio.create_task(manager.stop_tenant(1))
    await entered.wait()
    restart = asyncio.create_task(manager.start_tenant(tenant))
    await asyncio.sleep(0)
    built_before_shutdown = len(apps)
    release.set()
    try:
        await asyncio.gather(stop, restart)
        assert built_before_shutdown == 1
        assert len(apps) == 2
        assert manager.bots[1] is apps[1]
    finally:
        await manager.stop_all()


async def test_cancel_during_command_setup_releases_started_app(runtime):
    manager, tenant, apps, build = runtime
    app = build("offline")
    app.bot.delete_my_commands.side_effect = asyncio.CancelledError
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tenant_module, "build_application", lambda token: app)
        try:
            with pytest.raises(asyncio.CancelledError):
                await manager.start_tenant(tenant)
            assert manager.bots == {}
            app.shutdown.assert_awaited_once()
        finally:
            await manager.stop_all()


async def test_old_polling_callback_does_not_stop_replacement(runtime):
    manager, tenant, apps, build = runtime
    app = build("offline")
    task = asyncio.get_running_loop().create_future()
    app.updater._Updater__polling_task = task
    manager.bots[1] = app
    manager._supervise_polling(1)
    await manager.stop_tenant(1)
    assert await manager.start_tenant(tenant)
    replacement = manager.bots[1]
    from telegram.error import InvalidToken
    task.set_exception(InvalidToken("offline revoked"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    try:
        assert manager.bots.get(1) is replacement
        manager.db.deactivate_tenant.assert_not_called()
    finally:
        await manager.stop_all()


def test_duplicate_module_load_is_idempotent(monkeypatch):
    calls = []

    class DemoModule(BaseModule):
        def setup(self, app):
            calls.append(self)

    monkeypatch.setattr(loader_module.importlib, "import_module", lambda path: SimpleNamespace(
        DemoModule=DemoModule))
    loader = ModuleLoader({"modules": ["offline.demo_module", "offline.demo_module"]})
    loader.load_all(SimpleNamespace())
    first = loader.loaded_modules["offline.demo_module"]
    loader.load_module("offline.demo_module", SimpleNamespace())
    assert calls == [first]
    assert loader.list_modules() == ["offline.demo_module"]


@pytest.mark.parametrize("stage", ["setup", "on_load"])
def test_failed_module_removes_partial_handlers_and_keeps_existing(monkeypatch, stage):
    async def callback(update, context):
        pass

    existing = CommandHandler("existing", callback)
    added = CommandHandler("added", callback)
    app = build_application("123456:OFFLINE")
    app.add_handler(existing, group=7)

    class BrokenModule(BaseModule):
        def setup(self, app):
            app.add_handler(added, group=7)
            app.add_handler(added, group=-2)
            if stage == "setup":
                raise RuntimeError("offline module failure")

        def on_load(self):
            raise RuntimeError("offline on_load failure")

    monkeypatch.setattr(loader_module.importlib, "import_module", lambda path: SimpleNamespace(
        BrokenModule=BrokenModule))
    loader = ModuleLoader({})
    loader.load_module("offline.broken_module", app)
    assert loader.list_modules() == []
    assert app.handlers == {7: [existing]}


def test_loader_continues_after_failed_module(monkeypatch):
    class GoodModule(BaseModule):
        def setup(self, app):
            app.loaded = True

    def import_module(path):
        if path.endswith("missing"):
            raise ImportError("offline missing module")
        return SimpleNamespace(GoodModule=GoodModule)

    monkeypatch.setattr(loader_module.importlib, "import_module", import_module)
    app = SimpleNamespace()
    loader = ModuleLoader({"modules": ["offline.missing", "offline.good_module"]})
    loader.load_all(app)
    assert app.loaded is True
    assert loader.list_modules() == ["offline.good_module"]


def test_base_module_requires_setup():
    with pytest.raises(TypeError):
        BaseModule({})


def test_modular_bot_uses_factory_and_loads_once(monkeypatch):
    import core.bot as bot_module

    app = SimpleNamespace()
    factory = Mock(return_value=app)
    load = Mock()
    monkeypatch.setattr(bot_module, "build_application", factory)
    monkeypatch.setattr(ModuleLoader, "load_all", load)
    bot = ModularBot({"bot": {"token": "offline"}})
    factory.assert_called_once_with("offline")
    load.assert_called_once_with(app)
    assert bot.app is app


def test_factory_rate_limiter_failure_falls_back(monkeypatch):
    import core.app_factory as factory_module

    monkeypatch.setattr(factory_module, "AIORateLimiter", Mock(side_effect=RuntimeError("optional")))
    monkeypatch.setattr(factory_module, "_RATE_LIMITER_WARNED", False)
    app = build_application("123456:OFFLINE")
    assert app.concurrent_updates > 0
    assert app.error_handlers


async def test_cancelled_stop_finishes_cleanup_before_restart(runtime):
    manager, tenant, apps, _ = runtime
    assert await manager.start_tenant(tenant)
    entered, release = asyncio.Event(), asyncio.Event()

    async def stop_polling():
        entered.set()
        await release.wait()

    apps[0].updater.stop.side_effect = stop_polling
    stop = asyncio.create_task(manager.stop_tenant(1))
    await entered.wait()
    stop.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await stop
    apps[0].stop.assert_awaited_once()
    apps[0].shutdown.assert_awaited_once()
    assert not manager.bots


async def test_stop_all_invalidates_queued_batch_starts(runtime, monkeypatch):
    manager, tenant, apps, build = runtime
    manager.db.get_active_tenants = lambda: [tenant, dict(tenant, id=2)]
    monkeypatch.setenv("TENANT_STARTUP_CONCURRENCY", "1")
    entered, release = asyncio.Event(), asyncio.Event()

    async def initialize():
        entered.set()
        await release.wait()

    def delayed_build(token):
        app = build(token)
        app.initialize.side_effect = initialize
        return app

    monkeypatch.setattr(tenant_module, "build_application", delayed_build)
    load = asyncio.create_task(manager.load_all())
    await entered.wait()
    stop = asyncio.create_task(manager.stop_all())
    await asyncio.sleep(0)
    release.set()
    try:
        await asyncio.gather(load, stop)
        assert not manager.bots
        assert len(apps) == 1
    finally:
        await manager.stop_all()


@pytest.mark.parametrize("failure", [None, RuntimeError, asyncio.CancelledError])
async def test_validate_token_initializes_and_releases_requests(monkeypatch, failure):
    class OfflineBot:
        def __init__(self):
            self.open = True
            self.initialized = False
            self.bot = SimpleNamespace(id=1)

        async def initialize(self):
            self.initialized = True
            await self.get_me()

        async def get_me(self):
            if failure is not None:
                raise failure("offline validation")
            return self.bot

        async def shutdown(self):
            # PTB shutdown 仅在 request 完成初始化后释放连接池。
            if self.initialized:
                self.open = False

    bot = OfflineBot()
    monkeypatch.setattr(tenant_module, "Bot", lambda token: bot)
    if failure is not None:
        with pytest.raises(failure):
            await TenantManager.validate_token("offline")
    else:
        assert await TenantManager.validate_token("offline") is bot.bot
    assert not bot.open


async def test_partial_initialize_failure_closes_bot_requests(runtime, monkeypatch):
    manager, tenant, apps, build = runtime
    app = build("offline")
    app.bot.shutdown = AsyncMock()
    app.initialize.side_effect = RuntimeError("partial initialization")
    monkeypatch.setattr(tenant_module, "build_application", lambda token: app)
    assert await manager.start_tenant(tenant) is False
    app.bot.shutdown.assert_awaited_once()
