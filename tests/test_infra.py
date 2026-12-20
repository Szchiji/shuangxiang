"""日志脱敏与应用工厂测试。"""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import main as main_module
from core.app_factory import build_application
from core.logging_config import redact_token


def test_redact_token_masks_secret():
    out = redact_token("启动 token 123456789:AAHkjsdfsdfsdf1234 完成")
    assert "AAHkjsdfsdfsdf1234" not in out
    assert "123456789:" in out
    assert "***" in out


def test_redact_token_noop_on_plain_text():
    assert redact_token("no token here") == "no token here"


def test_build_application_sets_concurrency_and_error_handler():
    app = build_application("123456:ABCdummy")
    # concurrent_updates 为正整数（启用并发）
    assert int(app.concurrent_updates) > 0
    assert app.error_handlers, "应注册全局错误处理器"


# ── config_loader: WEBAPP_URL 自动启用 webapp ─────────────────────────────────

def test_load_config_webapp_url_env_sets_enabled(tmp_path, monkeypatch):
    """WEBAPP_URL 环境变量设置时应自动将 webapp.enabled 置为 True。"""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "bot:\n  token: 'X'\n  admin_id: 1\n"
        "webapp:\n  enabled: false\n  url: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WEBAPP_URL", "https://example.com")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_ID", raising=False)

    from core.config_loader import load_config
    config = load_config(str(cfg_file))

    assert config["webapp"]["url"] == "https://example.com"
    assert config["webapp"]["enabled"] is True


def test_load_config_no_webapp_url_env_leaves_enabled_false(tmp_path, monkeypatch):
    """未设置 WEBAPP_URL 时，webapp.enabled 保持原始值 False。"""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "bot:\n  token: 'X'\n  admin_id: 1\n"
        "webapp:\n  enabled: false\n  url: ''\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("WEBAPP_URL", raising=False)
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_ID", raising=False)

    from core.config_loader import load_config
    config = load_config(str(cfg_file))

    assert config["webapp"]["enabled"] is False
    assert config["webapp"]["url"] == ""


def test_load_config_webapp_url_env_does_not_downgrade_existing_enabled(tmp_path, monkeypatch):
    """WEBAPP_URL 环境变量不会将已经显式设为 True 的 enabled 覆盖为其他值。"""
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        "bot:\n  token: 'X'\n  admin_id: 1\n"
        "webapp:\n  enabled: true\n  url: ''\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("WEBAPP_URL", "https://example.com")
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_ID", raising=False)

    from core.config_loader import load_config
    config = load_config(str(cfg_file))

    assert config["webapp"]["enabled"] is True
    assert config["webapp"]["url"] == "https://example.com"


# ── main: 启动中断也必须清理已启动资源 ────────────────────────


@pytest.mark.parametrize("failure_stage", ["initialize", "polling", "tenants", "wait"])
async def test_main_cleans_resources_on_startup_failure(monkeypatch, failure_stage):
    class FakeApplication:
        def __init__(self):
            self.bot_data = {}
            self.running = False
            self.bot = SimpleNamespace(
                delete_my_commands=AsyncMock(), get_me=AsyncMock())
            self.updater = SimpleNamespace(
                running=False, start_polling=AsyncMock(side_effect=self.poll),
                stop=AsyncMock(side_effect=self.stop_polling))
            self.stop = AsyncMock(side_effect=self.stop_app)
            self.shutdown = AsyncMock()

        async def __aenter__(self):
            await self.initialize()
            return self

        async def __aexit__(self, *args):
            await self.shutdown()

        async def initialize(self):
            if failure_stage == "initialize":
                raise RuntimeError("initialize failed")

        async def start(self):
            self.running = True

        async def poll(self, **kwargs):
            if failure_stage == "polling":
                raise RuntimeError("polling failed")
            self.updater.running = True

        async def stop_polling(self):
            self.updater.running = False

        async def stop_app(self):
            self.running = False

    app = FakeApplication()
    tm = SimpleNamespace(
        load_all=AsyncMock(side_effect=RuntimeError("tenants failed")
                           if failure_stage == "tenants" else None),
        stop_all=AsyncMock())
    runner = SimpleNamespace(cleanup=AsyncMock())
    monkeypatch.setattr(main_module, "setup_logging", lambda: None)
    monkeypatch.setattr(main_module, "load_config", lambda path: {
        "db_path": ":memory:", "bot": {}, "webapp": {"enabled": True}})
    closed = []
    monkeypatch.setattr(main_module, "Database", lambda **kwargs: SimpleNamespace(
        close=lambda: closed.append(True)))
    monkeypatch.setattr(main_module, "ModularBot", lambda config: SimpleNamespace(app=app))
    monkeypatch.setattr(main_module, "TenantManager", lambda config: tm)
    monkeypatch.setattr(main_module, "_clear_platform_commands", AsyncMock())
    monkeypatch.setattr(main_module, "_store_platform_username", AsyncMock())
    monkeypatch.setitem(sys.modules, "core.webapp", SimpleNamespace(
        start_webapp=AsyncMock(return_value=runner)))
    monkeypatch.setattr(main_module.asyncio, "Event", lambda: SimpleNamespace(
        wait=AsyncMock(side_effect=asyncio.CancelledError)))

    expected = asyncio.CancelledError if failure_stage == "wait" else RuntimeError
    with pytest.raises(expected):
        await main_module.main()

    runner.cleanup.assert_awaited_once()
    assert closed == [True]
    if failure_stage != "initialize":
        tm.stop_all.assert_awaited_once()
        app.stop.assert_awaited_once()
        app.shutdown.assert_awaited_once()
    if failure_stage in ("tenants", "wait"):
        app.updater.stop.assert_awaited_once()
    else:
        app.updater.stop.assert_not_awaited()
