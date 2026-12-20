"""防广告验证与特征的离线产品回归；仅使用临时 SQLite 与假消息。"""

from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from telegram.ext import ApplicationHandlerStop

from core import guard, guard_signals
from core import guard_store as store
from tests.conftest import FakeMessage


@pytest.fixture(autouse=True)
def isolated_signals():
    guard_signals.clear()
    yield
    guard_signals.clear()


@pytest.fixture
def tid(db):
    return db.add_tenant('offline-audit-token', 42)


def incoming(text='正常咨询', **extra):
    msg = FakeMessage(10, text=text, chat_id=7)
    for key, value in extra.items():
        setattr(msg, key, value)
    return Obj(message=msg, effective_user=Obj(id=7))


async def test_challenge_survives_auxiliary_log_failure(db, tid, monkeypatch):
    store.configure(db, tid, {'mode': 'standard'})

    def fail_log(*args, **kwargs):
        raise RuntimeError('offline log unavailable')

    monkeypatch.setattr(db, 'add_intercept_log', fail_log)
    update = incoming()
    with pytest.raises(ApplicationHandlerStop):
        await guard.screen(db, tid, update, Obj(bot=None))
    assert len(update.message.replies) == 1
    assert store.state(db, tid, 7)['challenge']
    assert store.dashboard(db, tid, False)['stats']['today'] == 1


@pytest.mark.parametrize('action', ['block', 'silent', 'restrict', 'log'])
async def test_decision_survives_auxiliary_log_failure(db, tid, monkeypatch, action):
    cfg = store.configure(db, tid, {'mode': 'custom', 'captcha': False, 'action': action})

    def fail_log(*args, **kwargs):
        raise RuntimeError('offline log unavailable')

    monkeypatch.setattr(db, 'add_intercept_log', fail_log)
    update = incoming()
    if action == 'log':
        await guard._decision(db, tid, 7, update.message, cfg, {'duplicate'})
    else:
        with pytest.raises(ApplicationHandlerStop):
            await guard._decision(db, tid, 7, update.message, cfg, {'duplicate'})
    row = store.state(db, tid, 7)
    assert row['score'] == 90
    assert bool(row['restricted_until']) is (action == 'restrict')
    assert bool(update.message.replies) is (action in ('block', 'restrict'))


@pytest.mark.parametrize('scheme,port', [('https', 80), ('http', 443), ('ftp', 80)])
def test_nondefault_ports_keep_distinct_link_destinations(scheme, port):
    first = Obj(text=f'{scheme}://example.com:{port}/offer')
    second = Obj(text=f'{scheme}://example.com/offer')
    assert guard_signals.observe(1, 7, first, threshold=2, now=100) == ''
    assert guard_signals.observe(1, 8, second, threshold=2, now=101) == ''


@pytest.mark.parametrize('scheme,port', [('https', 443), ('http', 80)])
def test_default_ports_still_share_link_destination(scheme, port):
    first = Obj(text=f'{scheme}://example.com:{port}/offer')
    second = Obj(text=f'{scheme}://example.com/offer')
    assert guard_signals.observe(1, 7, first, threshold=2, now=100) == ''
    assert guard_signals.observe(1, 8, second, threshold=2, now=101) == 'duplicate'


async def test_replayed_wrong_callback_counts_only_once(db, tid):
    store.configure(db, tid, {'mode': 'standard'})
    update = incoming()
    with pytest.raises(ApplicationHandlerStop):
        await guard.screen(db, tid, update, Obj(bot=None))
    answer = store.state(db, tid, 7)['challenge']
    wrong = answer[:-1] + str((int(answer[-1]) + 1) % 6)
    query = Obj(message=Obj(chat_id=7), data=wrong, answer=AsyncMock(),
                edit_message_text=AsyncMock())
    click = Obj(effective_user=Obj(id=7), callback_query=query)
    await guard.on_verify(db, tid, click)
    replacement = store.state(db, tid, 7)['challenge']
    await guard.on_verify(db, tid, click)
    row = store.state(db, tid, 7)
    assert row['attempts'] == 1
    assert row['challenge'] == replacement != answer
    assert query.edit_message_text.await_count == 1
    assert store.dashboard(db, tid, False)['stats']['today'] == 2


async def test_expiration_boundary_cannot_verify(db, tid, monkeypatch):
    store.configure(db, tid, {'mode': 'standard'})
    store.save(db, tid, 7, challenge='gd:offline:0', expires=100)
    monkeypatch.setattr(guard.time, 'time', lambda: 100)
    query = Obj(message=Obj(chat_id=7), data='gd:offline:0', answer=AsyncMock(),
                edit_message_text=AsyncMock())
    await guard.on_verify(db, tid, Obj(effective_user=Obj(id=7), callback_query=query))
    assert not store.state(db, tid, 7)['verified']
    query.edit_message_text.assert_not_awaited()


def test_mode_change_preserves_user_state_and_invalidates_question(db, tid):
    store.save(db, tid, 7, trusted=1, verified=1, challenge='gd:old:0', expires=100,
               attempts=2, restricted_until=200, quota='[[100,"album"]]')
    store.configure(db, tid, {'mode': 'off'})
    db.close()
    row = store.state(db, tid, 7)
    assert row['trusted'] == row['verified'] == 1
    assert row['restricted_until'] == 200
    assert row['quota'] == '[[100,"album"]]'
    assert row['challenge'] == '' and row['expires'] == row['attempts'] == 0


async def test_quota_expiry_boundary_and_album_replay(db, tid, monkeypatch):
    cfg = store.configure(db, tid, {'mode': 'custom', 'captcha': False, 'limit': 1})
    monkeypatch.setattr(guard.time, 'time', lambda: 3700)
    store.save(db, tid, 7, quota='[[100,null]]')
    album = incoming(media_group_id='album')
    await guard.quota(db, tid, album, cfg)
    quota = store.state(db, tid, 7)['quota']
    await guard.quota(db, tid, album, cfg)
    assert store.state(db, tid, 7)['quota'] == quota
    with pytest.raises(ApplicationHandlerStop):
        await guard.quota(db, tid, incoming(), cfg)


@pytest.mark.parametrize('change', ['reset', 'restrict', 'off', 'ban', 'trust'])
async def test_scan_wait_rechecks_current_user_and_policy(db, tid, monkeypatch, change):
    from core import guard_image

    store.configure(db, tid, {'mode': 'standard'})
    store.save(db, tid, 7, verified=1)

    async def inspect(*args):
        if change == 'reset':
            store.manage(db, tid, 7, 'reset')
        elif change == 'restrict':
            store.save(db, tid, 7, restricted_until=2**31)
        elif change == 'off':
            store.configure(db, tid, {'mode': 'off'})
        elif change == 'ban':
            monkeypatch.setattr(db, 'is_banned', lambda *_: True)
        else:
            store.manage(db, tid, 7, 'trust')
        return False, 'offline-visual'

    inspector = AsyncMock(side_effect=inspect)
    monkeypatch.setattr(guard_image, 'inspect_photo', inspector)
    update = incoming(None, photo=[Obj(file_unique_id='offline-photo')])
    if change == 'trust':
        assert await guard.screen(db, tid, update, Obj(bot=None)) is None
    else:
        with pytest.raises(ApplicationHandlerStop):
            await guard.screen(db, tid, update, Obj(bot=None))
    inspector.assert_awaited_once()
    assert store.state(db, tid, 7)['quota'] == '[]'
    assert not guard_signals._BUCKETS


async def test_cooldown_boundary_allows_new_challenge(db, tid, monkeypatch):
    store.configure(db, tid, {'mode': 'standard'})
    store.save(db, tid, 7, restricted_until=100)
    monkeypatch.setattr(guard.time, 'time', lambda: 100)
    update = incoming()
    with pytest.raises(ApplicationHandlerStop):
        await guard.screen(db, tid, update, Obj(bot=None))
    row = store.state(db, tid, 7)
    assert len(update.message.replies) == 1
    assert row['challenge'] and row['expires'] == 160


def test_primary_state_write_failure_is_not_suppressed(db, tid, monkeypatch):
    def fail_save(*args, **kwargs):
        raise RuntimeError('offline primary store unavailable')

    monkeypatch.setattr(store, 'save', fail_save)
    with pytest.raises(RuntimeError, match='primary store unavailable'):
        guard._event(db, tid, 7, '等待验证')
    assert db.get_intercept_logs(tid, reason='guard') == []


async def test_success_callback_replay_preserves_verified_state(db, tid):
    store.configure(db, tid, {'mode': 'standard'})
    update = incoming()
    with pytest.raises(ApplicationHandlerStop):
        await guard.screen(db, tid, update, Obj(bot=None))
    answer = store.state(db, tid, 7)['challenge']
    query = Obj(message=Obj(chat_id=7), data=answer, answer=AsyncMock(),
                edit_message_text=AsyncMock())
    click = Obj(effective_user=Obj(id=7), callback_query=query)
    await guard.on_verify(db, tid, click)
    await guard.on_verify(db, tid, click)
    row = store.state(db, tid, 7)
    assert row['verified'] == 1
    assert row['attempts'] == row['expires'] == 0 and row['challenge'] == ''
    query.edit_message_text.assert_awaited_once()
    assert store.dashboard(db, tid, False)['stats']['today'] == 1
