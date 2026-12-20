"""配置、日志与容器约定的离线回归，不启动真实机器人。"""

import io
import logging
import tomllib
from importlib import import_module, metadata
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import logging_config
from core.config_loader import load_config
from core.errors import _on_error, register_error_handler

ROOT = Path(__file__).resolve().parents[1]
ENV_KEYS = (
    "BOT_TOKEN", "ADMIN_ID", "DB_PATH", "WEBAPP_URL", "WEBAPP_ENABLED",
    "WEBAPP_HOST", "WEBAPP_PORT", "PORT", "LOG_LEVEL",
)
TOKEN = "123456789:ABCDEFGHIJKLMN_offline_only"


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch):
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def config_file(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_yaml_db_path_is_not_overwritten(tmp_path):
    config = load_config(config_file(tmp_path, "db_path: /data/custom.db\n"))
    assert config["db_path"] == "/data/custom.db"


def test_environment_overrides_yaml(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("ADMIN_ID", "42")
    monkeypatch.setenv("DB_PATH", "/tmp/qa_config_override.db")
    config = load_config(config_file(tmp_path, "bot: {token: old, admin_id: 7}\n"))
    assert config["bot"] == {"token": TOKEN, "admin_id": 42}
    assert config["db_path"] == "/tmp/qa_config_override.db"


def test_empty_yaml_accepts_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("ADMIN_ID", "42")
    config = load_config(config_file(tmp_path, "# environment only\n"))
    assert config["bot"] == {"token": TOKEN, "admin_id": 42}
    assert config["db_path"] == "bot.db"


@pytest.mark.parametrize("text", ["[]", "false", "123", "bot: []", "webapp: []"])
def test_non_mapping_config_has_clear_error(tmp_path, text):
    with pytest.raises(ValueError, match="mapping"):
        load_config(config_file(tmp_path, text))


def test_null_sections_accept_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", TOKEN)
    monkeypatch.setenv("WEBAPP_URL", "https://example.invalid")
    config = load_config(config_file(tmp_path, "bot:\nwebapp:\n"))
    assert config["bot"]["token"] == TOKEN
    assert config["webapp"]["enabled"] is True


def test_railway_port_is_used(tmp_path, monkeypatch):
    monkeypatch.setenv("PORT", "9000")
    config = load_config(config_file(tmp_path, "webapp: {enabled: true, port: 8080}\n"))
    assert config["webapp"]["port"] == 9000


def test_explicit_webapp_environment_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("PORT", "9000")
    monkeypatch.setenv("WEBAPP_PORT", "8081")
    monkeypatch.setenv("WEBAPP_HOST", "127.0.0.1")
    monkeypatch.setenv("WEBAPP_ENABLED", "true")
    config = load_config(config_file(tmp_path, "webapp: {enabled: false}\n"))
    assert config["webapp"]["port"] == 8081
    assert config["webapp"]["host"] == "127.0.0.1"
    assert config["webapp"]["enabled"] is True


@pytest.mark.parametrize("port", ["zero", "0", "65536"])
def test_invalid_webapp_port_fails_early(tmp_path, monkeypatch, port):
    monkeypatch.setenv("WEBAPP_PORT", port)
    with pytest.raises(ValueError, match="port"):
        load_config(config_file(tmp_path, "{}"))


@pytest.fixture
def log_output(monkeypatch):
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    third_party = {name: logging.getLogger(name).level for name in ("httpx", "apscheduler")}
    monkeypatch.setattr(logging_config, "_CONFIGURED", False)
    output = io.StringIO()
    stream_handler = logging.StreamHandler
    monkeypatch.setattr(logging, "StreamHandler", lambda: stream_handler(output))
    yield output
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, old_level in third_party.items():
        logging.getLogger(name).setLevel(old_level)


def test_log_formatter_redacts_exception_and_url(log_output):
    logging_config.setup_logging()
    try:
        raise RuntimeError("offline failure " + TOKEN)
    except RuntimeError:
        logging.getLogger("audit.config").exception(
            "request https://api.telegram.org/bot%s/getMe", TOKEN)
    rendered = log_output.getvalue()
    assert TOKEN not in rendered
    assert "ABCDEFGHIJKLMN_offline_only" not in rendered
    assert "Traceback" in rendered
    assert "RuntimeError" in rendered


def test_log_level_unrecognised_attribute_falls_back(log_output, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "BASIC_FORMAT")
    logging_config.setup_logging()
    assert logging.getLogger().level == logging.INFO


def test_logging_setup_is_idempotent(log_output):
    logging_config.setup_logging()
    handlers = logging.getLogger().handlers[:]
    logging_config.setup_logging()
    assert logging.getLogger().handlers == handlers


async def test_error_handler_registration_and_logging(log_output):
    registered = []
    register_error_handler(SimpleNamespace(add_error_handler=registered.append))
    assert registered == [_on_error]
    logging_config.setup_logging()
    await _on_error(None, SimpleNamespace(error=RuntimeError("offline " + TOKEN)))
    assert "处理更新时发生未捕获异常" in log_output.getvalue()
    assert TOKEN not in log_output.getvalue()


def test_container_stop_signal_matches_asyncio_runner():
    assert "STOPSIGNAL SIGINT" in (ROOT / "Dockerfile").read_text(encoding="utf-8")


def test_docker_context_excludes_runtime_and_local_files():
    patterns = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    for expected in (".git", ".env", ".env.*", "*.db", "*.db-*", "*.sqlite3", "*.sqlite3-*", "__pycache__", ".venv", "config.local.yaml"):
        assert expected in patterns
    assert "!.env.example" in patterns


def test_shipped_config_and_railway_build_contract():
    config = load_config(str(ROOT / "config.yaml"))
    assert isinstance(config["bot"]["admin_id"], int)
    assert config["webapp"]["enabled"] is False
    assert config["webapp"]["port"] == 8080
    for module in config["modules"] + config["tenant_modules"]:
        assert (ROOT / (module.replace(".", "/") + ".py")).is_file()
    railway = tomllib.loads((ROOT / "railway.toml").read_text(encoding="utf-8"))
    assert railway["build"]["dockerfilePath"] == "Dockerfile"
    assert railway["deploy"]["startCommand"] == "python main.py"


@pytest.mark.parametrize("distribution,module", [
    ("python-telegram-bot", "telegram"),
    ("PyYAML", "yaml"),
    ("aiohttp", "aiohttp"),
    ("Pillow", "PIL.Image"),
    ("zxing-cpp", "zxingcpp"),
])
def test_pinned_runtime_dependency_imports(distribution, module):
    requirements = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    declared = next(line for line in requirements if line.startswith(distribution))
    assert metadata.version(distribution) == declared.split("==")[1]
    assert import_module(module) is not None
