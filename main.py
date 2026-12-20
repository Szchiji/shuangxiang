import asyncio
import logging
import os

from telegram.error import InvalidToken

from core.bot import ModularBot
from core.config_loader import load_config
from core.database import Database
from core.logging_config import setup_logging
from core.tenant_manager import TenantManager

logger = logging.getLogger("shuangxiang.main")


async def _clear_platform_commands(bot) -> None:
    """清空平台主机器人左下角「/」命令栏，改用内联按钮面板交互。"""
    try:
        await bot.delete_my_commands()
    except Exception as e:
        logger.warning("清除平台命令菜单失败: %s", e)


async def _store_platform_username(bot) -> None:
    """记录平台主机器人的真实用户名，供租户机器人启动信息底部署名使用。"""
    from modules.platform_module import (
        PLATFORM_TID,
        SK_PLATFORM_BOT_USERNAME_AUTO,
    )
    try:
        me = await bot.get_me()
        if me.username:
            Database().set_setting(
                PLATFORM_TID, SK_PLATFORM_BOT_USERNAME_AUTO, me.username)
    except Exception as e:
        logger.warning("记录平台用户名失败: %s", e)


async def main():
    # 0. 初始化日志（含 Token 脱敏）
    setup_logging()

    # 1. 加载配置（优先读取环境变量）
    config = load_config("config.yaml")

    # 2. 初始化数据库
    db = Database(db_path=config["db_path"])

    webapp_runner = None
    try:
        # 构造平台与租户管理器时也可能失败，数据库仍须释放。
        bot = ModularBot(config=config)
        tm = TenantManager(config)
        bot.app.bot_data["tenant_manager"] = tm
        logger.info("数据库路径：%s", config["db_path"])

        # 可选：启动 Web 管理后台
        webapp_cfg = config.get("webapp", {})
        if (webapp_cfg.get("enabled")
                or os.getenv("WEBAPP_ENABLED", "").lower() in ("1", "true")
                or webapp_cfg.get("url")):
            from core.webapp import start_webapp
            host = os.getenv("WEBAPP_HOST") or webapp_cfg.get("host", "0.0.0.0")
            port = int(os.getenv("WEBAPP_PORT") or webapp_cfg.get("port", 8080))
            webapp_runner = await start_webapp(
                host, port,
                platform_token=config.get("bot", {}).get("token"),
                platform_admin_id=config.get("bot", {}).get("admin_id"),
            )
        async with bot.app:
            try:
                await bot.app.start()
                await bot.app.updater.start_polling(drop_pending_updates=True)
                logger.info("平台主机器人已启动")

                await _clear_platform_commands(bot.app.bot)
                await _store_platform_username(bot.app.bot)
                await tm.load_all()
                await asyncio.Event().wait()
            finally:
                try:
                    await tm.stop_all()
                finally:
                    try:
                        if bot.app.updater and bot.app.updater.running:
                            await bot.app.updater.stop()
                    finally:
                        if bot.app.running:
                            await bot.app.stop()
    except InvalidToken:
        logger.error(
            "平台主机器人 Token 无效（Unauthorized）。请检查环境变量 BOT_TOKEN "
            "或 config.yaml 中的 bot.token 是否正确、是否已被 BotFather 撤销。")
        raise SystemExit(1)
    finally:
        try:
            if webapp_runner is not None:
                await webapp_runner.cleanup()
        finally:
            db.close()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        # 确保未捕获的启动异常通过 logger 输出（规避 stderr 缓冲导致日志截断）
        import logging as _logging
        _logging.getLogger("shuangxiang.main").critical(
            "启动失败（未捕获异常）: %s", exc, exc_info=True)
        raise SystemExit(1)
