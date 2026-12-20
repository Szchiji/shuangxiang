"""不以机器快慢代替回归检查：统计真实开连接与下载次数。"""
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from core import guard_image as images


def test_connection_budget_and_release(db, monkeypatch):
    db.close()
    old = sqlite3.connect
    opened = []

    def record(*args, **kwargs):
        connection = old(*args, **kwargs)
        opened.append(connection)
        return connection

    monkeypatch.setattr(sqlite3, 'connect', record)
    for i in range(25):
        db.set_setting(1, 'counter', i)
        assert db.get_int_setting(1, 'counter', -1) == i
    assert len(opened) == 1
    with db._conn() as conn:
        assert conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert conn.execute('PRAGMA busy_timeout').fetchone()[0] == 30000
    db.close()
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute('SELECT 1')
    assert db.get_int_setting(1, 'counter', -1) == 24


def test_connection_nested_thread_and_rollback(db):
    db.set_setting(1, 'sample', 'old')
    with pytest.raises(RuntimeError):
        with db._conn() as outer:
            outer.execute("UPDATE tenant_kv SET value='pending' WHERE tenant_id=1 AND key='sample'")
            assert db.get_setting(1, 'sample') == 'old'
            with ThreadPoolExecutor(max_workers=1) as pool:
                assert pool.submit(db.get_setting, 1, 'sample').result(timeout=4) == 'old'
            raise RuntimeError('rollback')
    assert db.get_setting(1, 'sample') == 'old'
    db.set_setting(1, 'sample', 'new')
    assert db.get_setting(1, 'sample') == 'new'


def photo(key):
    return SimpleNamespace(photo=[SimpleNamespace(file_unique_id=key, width=400, height=400)])


async def test_same_qr_once_per_bot_then_expire(monkeypatch):
    download = AsyncMock(return_value=b'fixture')
    qr = (True, 'ph1:1234567890abcdef')
    worker = AsyncMock(return_value=qr)
    monkeypatch.setattr(images, '_download', download)
    monkeypatch.setattr(images, '_run_worker', worker)
    a, b = SimpleNamespace(id=700), SimpleNamespace(id=701)
    msg = photo('regression-one')
    for _ in range(10):
        assert await images.inspect_photo(a, msg) == qr
    assert download.await_count == worker.await_count == 1
    assert await images.inspect_photo(b, msg) == qr
    assert download.await_count == 2
    monkeypatch.setattr(images, '_QR_TTL', 0)
    assert await images.inspect_photo(a, msg) == qr
    assert download.await_count == 3


@pytest.mark.parametrize('first', [(False, ''), (False, 'ph1:1234567890abcdef')])
async def test_dont_trust_negative_or_failed_scans(monkeypatch, first):
    msg = photo('retry-' + first[1])
    bot = SimpleNamespace(id=702)
    monkeypatch.setattr(images, '_download', AsyncMock(return_value=b'data'))
    monkeypatch.setattr(images, '_run_worker', AsyncMock(side_effect=[first, (True, '')]))
    assert await images.inspect_photo(bot, msg) == first
    assert await images.inspect_photo(bot, msg) == (True, '')


async def test_cache_bound_and_missing_id(monkeypatch):
    bot = SimpleNamespace(id=703)
    worker = AsyncMock(return_value=(True, ''))
    monkeypatch.setattr(images, '_run_worker', worker)
    monkeypatch.setattr(images, '_download', AsyncMock(return_value=b'data'))
    monkeypatch.setattr(images, '_QR_MAX', 2)
    for key in ('a', 'b', 'c', 'a', None, None):
        assert await images.inspect_photo(bot, photo(key)) == (True, '')
    assert worker.await_count == 6


async def test_bad_telegram_metadata_is_unknown():
    class NotReady:
        @property
        def id(self):
            raise RuntimeError('bot is not initialized')

    for bot, msg in (
        (NotReady(), photo('uninitialized')),
        (SimpleNamespace(id=900), SimpleNamespace(photo=[SimpleNamespace()])),
        (SimpleNamespace(id=900), photo(['not-a-string'])),
    ):
        assert await images.inspect_photo(bot, msg) == (False, '')


def test_failed_migration_releases_connection_and_allows_retry(tmp_path, monkeypatch):
    from core.database import Database

    path = str(tmp_path / 'retry.db')
    monkeypatch.setattr(Database, '_instance', None)
    held = []

    def fail(database):
        with database._conn() as connection:
            held.append(connection)
        raise RuntimeError('offline migration failure')

    with monkeypatch.context() as context:
        context.setattr(Database, '_migrate', fail)
        with pytest.raises(RuntimeError, match='migration failure'):
            Database(path)
    assert Database._instance is None
    with pytest.raises(sqlite3.ProgrammingError):
        held[0].execute('SELECT 1')
    retry = Database(path)
    try:
        assert retry.get_active_tenants() == []
    finally:
        retry.close()
