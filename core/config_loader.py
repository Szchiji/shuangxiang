import os

import yaml


def load_config(path: str = "config.yaml") -> dict:
    """
    加载配置：优先读取环境变量，其次读取 config.yaml。
    生产环境（如 Railway）可保留仓库的 config.yaml，仅用环境变量覆盖。
    """
    with open(path, "r", encoding="utf-8") as f:
        config = yaml.safe_load(f)
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise ValueError("config.yaml must contain a mapping")
    for section in ("bot", "webapp"):
        if config.get(section) is None:
            config[section] = {}
        if not isinstance(config[section], dict):
            raise ValueError(f"config.{section} must be a mapping")

    if os.getenv("BOT_TOKEN"):
        config["bot"]["token"] = os.getenv("BOT_TOKEN")
    if os.getenv("ADMIN_ID"):
        config["bot"]["admin_id"] = int(os.getenv("ADMIN_ID"))

    config["db_path"] = os.getenv("DB_PATH") or config.get("db_path") or "bot.db"

    webapp = config["webapp"]
    if os.getenv("WEBAPP_ENABLED"):
        webapp["enabled"] = os.getenv("WEBAPP_ENABLED").lower() in ("1", "true")
    if os.getenv("WEBAPP_HOST"):
        webapp["host"] = os.getenv("WEBAPP_HOST")
    port = os.getenv("WEBAPP_PORT") or os.getenv("PORT") or webapp.get("port", 8080)
    try:
        port = int(port)
    except (TypeError, ValueError):
        raise ValueError("webapp.port must be an integer between 1 and 65535") from None
    if not 1 <= port <= 65535:
        raise ValueError("webapp.port must be an integer between 1 and 65535")
    webapp["port"] = port

    if os.getenv("WEBAPP_URL"):
        webapp["url"] = os.getenv("WEBAPP_URL")
        # A non-empty URL implies the webapp should be enabled.
        webapp["enabled"] = True

    return config
