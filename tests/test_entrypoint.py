"""Exercise the real __main__ wrapper without starting any Telegram client."""
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from telegram.error import InvalidToken


@pytest.mark.parametrize('stage', ['factory', 'initialize'])
def test_failure_reaches_supervisor_and_closes_database(monkeypatch, stage):
    class App:
        bot_data = {}

        async def __aenter__(self):
            raise InvalidToken('offline')

        async def __aexit__(self, *args):
            pass

    def factory(config):
        if stage == 'factory':
            raise RuntimeError('offline factory failure')
        return SimpleNamespace(app=App())

    db = Mock()
    monkeypatch.delenv('WEBAPP_ENABLED', raising=False)
    monkeypatch.setattr('core.config_loader.load_config', lambda path: {'db_path': ':memory:'})
    monkeypatch.setattr('core.database.Database', lambda db_path: db)
    monkeypatch.setattr('core.logging_config.setup_logging', lambda: None)
    monkeypatch.setattr('core.bot.ModularBot', factory)
    monkeypatch.setattr('core.tenant_manager.TenantManager', lambda config: object())
    with pytest.raises(SystemExit) as error:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / 'main.py'), run_name='__main__')
    assert error.value.code == 1
    db.close.assert_called_once_with()
