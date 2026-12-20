"""No live accounts: exercise the real dispatcher and SQLite against a local Bot API double."""
import asyncio
import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import Application, ApplicationHandlerStop
from telegram.request import BaseRequest

from core import guard_image, guard_signals
from core import guard_store as store
from core.webapp import create_app
from modules.auto_reply_module import AutoReplyModule
from modules.customize_module import CustomizeModule
from modules.private_chat_module import PrivateChatModule
from tests.conftest import FakeBot, FakeMessage, make_ctx
from tests.test_webapp import _TOKEN, _make_init_data


@pytest.fixture(autouse=True)
def clean():
    guard_signals.clear()
    yield
    guard_signals.clear()


@pytest.fixture
def tid(db):
    return db.add_tenant(token=_TOKEN, owner_user_id=42, bot_id=888,
                         bot_username='demo_bot', bot_name='demo')


def setup(tid, app=None):
    mod = AutoReplyModule({'bot': {'admin_id': 42}, 'tenant_id': tid})
    mod.setup(app or Obj(add_handler=lambda *a, **kw: None))
    return mod


def incoming(text='在吗', uid=7, **extra):
    msg = FakeMessage(10, text=text, chat_id=uid)
    for key, value in extra.items():
        setattr(msg, key, value)
    return Obj(message=msg, effective_user=Obj(id=uid))


async def click(mod, data, uid=7):
    q = Obj(message=Obj(chat_id=uid), data=data, answer=AsyncMock(), edit_message_text=AsyncMock())
    await mod.on_verify(Obj(effective_user=Obj(id=uid), callback_query=q), None)
    return q


async def blocked(mod, up):
    with pytest.raises(ApplicationHandlerStop):
        await mod.on_message(up, make_ctx(FakeBot()))


class TelegramDouble(BaseRequest):
    read_timeout = 3

    def __init__(self):
        self.calls = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, method, request_data=None, **kw):
        api = url.rsplit('/', 1)[1]
        params = request_data.parameters if request_data else {}
        self.calls.append((api, params))
        chat = params.get('chat_id', 7)
        if api == 'getMe':
            result = {'id': 888, 'is_bot': True, 'first_name': 'demo', 'username': 'demo_bot'}
        elif api in ('sendMessage', 'forwardMessage', 'copyMessage', 'editMessageText'):
            result = {'message_id': 100 + len(self.calls), 'date': 1234,
                      'chat': {'id': chat, 'type': 'private' if chat > 0 else 'supergroup'}}
        elif api in ('setMessageReaction', 'answerCallbackQuery'):
            result = True
        else:
            raise AssertionError(api)
        return 200, json.dumps({'ok': True, 'result': result}).encode()

    def of(self, name):
        return [p for api, p in self.calls if api == name]


def message(uid, text, mid, **extra):
    return {'message_id': mid, 'date': 1234, 'chat': {'id': uid, 'type': 'private'},
            'from': {'id': uid, 'first_name': 'test', 'is_bot': False}, 'text': text, **extra}


@pytest.mark.parametrize('topics', [False, True])
async def test_dispatch_roundtrip(db, tid, topics):
    store.configure(db, tid, {'mode': 'standard'})
    if topics:
        db.set_manage_group(tid, -10099)
        db.set_topic(tid, 33, 7)
    transport = TelegramDouble()
    app = (Application.builder().token('888:offline').request(transport)
           .get_updates_request(TelegramDouble()).updater(None).build())
    errors = []

    async def capture(update, ctx):
        errors.append(ctx.error)

    async def dispatch(**update):
        data = {'update_id': len(transport.calls), **update}
        await app.process_update(Update.de_json(data, app.bot))
        assert not errors, errors

    app.add_error_handler(capture)
    for cls in (PrivateChatModule, CustomizeModule, AutoReplyModule):
        cls({'tenant_id': tid, 'bot': {'admin_id': 42}, 'messages': {'received': '已发送'}}).setup(app)
    async with app:
        await dispatch(message=message(7, '我想咨询', 1))
        challenge = transport.of('sendMessage')[-1]
        buttons = challenge['reply_markup']['inline_keyboard']
        correct = [b['callback_data'] for row in buttons for b in row
                   if '「' + b['text'] + '」' in challenge['text']]
        assert len(correct) == 1 and not transport.of('forwardMessage')
        await dispatch(callback_query={'id': 'q1', 'from': message(7, '', 1)['from'],
                                       'message': message(7, '验证', 102), 'chat_instance': 'test',
                                       'data': correct[0]})
        assert store.state(db, tid, 7)['verified']
        await dispatch(message=message(7, '点击这里', 2, entities=[
            {'type': 'text_link', 'offset': 0, 'length': 4, 'url': 'https://example.org'}]))
        assert not transport.of('forwardMessage')
        await dispatch(message=message(7, '正常咨询', 3))
        forwarded, = transport.of('forwardMessage')
        assert forwarded['chat_id'] == (-10099 if topics else 42)
        if topics:
            assert forwarded['message_thread_id'] == 33
            answer = message(42, '人工答复', 4, chat={'id': -10099, 'type': 'supergroup'},
                             message_thread_id=33, is_topic_message=True)
        else:
            index = next(i for i, (k, _) in enumerate(transport.calls, 1) if k == 'forwardMessage')
            answer = message(42, '人工答复', 4, reply_to_message=message(42, '正常咨询', 100 + index))
        await dispatch(message=answer)
        assert transport.of('copyMessage')[0]['chat_id'] == 7
        assert store.state(db, tid, 7)['trusted']
        await dispatch(message=message(7, 'https://example.org', 5))
        assert len(transport.of('forwardMessage')) == 2
        await dispatch(message=message(7, '博彩', 6))
        assert len(transport.of('forwardMessage')) == 2  # 旧基础策略依然生效


async def test_challenge_retries_expiry_and_lock(db, tid):
    mod = setup(tid)
    store.configure(db, tid, {'mode': 'standard'})
    up = incoming()
    await blocked(mod, up)
    await blocked(mod, up)
    assert len(up.message.replies) == 1
    answer = store.state(db, tid, 7)['challenge']
    await click(mod, answer, 8)
    assert not store.state(db, tid, 8)['verified']
    store.save(db, tid, 7, expires=1)
    await click(mod, answer)
    assert not store.state(db, tid, 7)['verified']
    await blocked(mod, up)
    for _ in range(3):
        answer = store.state(db, tid, 7)['challenge']
        wrong = answer[:-1] + str((int(answer[-1]) + 1) % 6)
        await click(mod, wrong)
        await click(mod, answer)
        assert not store.state(db, tid, 7)['verified']
    assert store.state(db, tid, 7)['restricted_until'] > time.time()
    await blocked(mod, up)
    assert len(up.message.replies) == 2
    store.manage(db, tid, 7, 'release')
    await blocked(mod, up)
    assert len(up.message.replies) == 3
    store.configure(db, tid, {'mode': 'off'})
    assert not store.state(db, tid, 7)['challenge']


async def test_failed_challenge_send_can_retry(db, tid):
    store.configure(db, tid, {'mode': 'standard'})
    up, mod = incoming(), setup(tid)
    up.message.reply_text = AsyncMock(side_effect=TelegramError('offline'))
    await blocked(mod, up)
    assert not store.state(db, tid, 7)['challenge']
    await blocked(mod, incoming())
    assert store.state(db, tid, 7)['challenge']


@pytest.mark.parametrize('extra', [dict(text='t.me/example'), dict(text='联系 @demo_bot'),
    dict(forward_origin=Obj(type='channel')), dict(via_bot=Obj(id=88)), dict(contact=Obj()),
    dict(document=Obj()), dict(video=Obj()), dict(animation=Obj()), dict(voice=Obj()),
    dict(text=None, caption='https://example.org'), dict(text=None, photo=[Obj()])])
async def test_media_and_sources(db, tid, extra):
    store.configure(db, tid, {'mode': 'strict'})
    store.save(db, tid, 7, verified=1)
    await blocked(setup(tid), incoming(**extra))
    logs = db.get_intercept_logs(tid, reason='guard')
    assert len(logs) == 1 and not logs[0]['message_summary']
    assert store.state(db, tid, 7)['quota'] == '[]'


async def test_qr_and_quota(db, tid, monkeypatch):
    store.configure(db, tid, {'mode': 'custom', 'limit': 1, 'captcha': False})
    mod = setup(tid)
    inspector = AsyncMock(side_effect=[(True, ''), (False, ''), (False, 'ok'), (False, 'ok2')])
    monkeypatch.setattr(guard_image, 'inspect_photo', inspector)
    up = incoming(None, photo=[Obj(file_unique_id='img')], media_group_id='album')
    await blocked(mod, up)
    assert store.state(db, tid, 7)['score'] == 80
    await blocked(mod, up)
    assert store.state(db, tid, 7)['score'] == 10
    for _ in range(2):
        await mod.on_message(up, make_ctx(None))
    assert inspector.await_count == 4
    await blocked(mod, incoming('下一条'))
    assert store.state(db, tid, 7)['score'] == 20


async def test_quota_concurrent_and_auto_reply(db, tid):
    store.configure(db, tid, {'mode': 'custom', 'captcha': False, 'limit': 2})
    mod = setup(tid)
    db.add_auto_reply(tid, '欢迎', '你好')
    await blocked(mod, incoming('欢迎'))
    assert store.state(db, tid, 7)['quota'] == '[]' and not store.state(db, tid, 7)['trusted']
    results = await asyncio.gather(*(mod.on_message(incoming(), make_ctx(None)) for _ in range(4)),
                                   return_exceptions=True)
    assert sum(isinstance(r, ApplicationHandlerStop) for r in results) == 2
    assert results.count(None) == 2
    store.save(db, tid, 7, quota='[[1,null],[2,null]]')
    db.set_setting(tid, 'antiflood', '0')
    await mod.on_message(incoming(), make_ctx(None))


async def test_duplicate_campaign_and_release(db, tid):
    mod = setup(tid)
    store.configure(db, tid, {'mode': 'custom', 'captcha': False, 'action': 'restrict'})
    for i, n in enumerate([300, 500, 800], 1):
        up = incoming(f'高薪招聘线上兼职，日结{n}元', uid=i)
        if i == 3:
            await blocked(mod, up)
        else:
            await mod.on_message(up, make_ctx(None))
    assert store.dashboard(db, tid, True)['stats']['restricted'] == 1
    store.manage(db, tid, 3, 'release')
    await mod.on_message(incoming('我的订单号：1234567890', uid=3), make_ctx(None))
    store.manage(db, tid, 3, 'trust')
    assert not store.state(db, tid + 1, 3)['trusted']
    db.delete_tenant(tid)
    assert not store.state(db, tid, 3)['trusted']
    assert store.dashboard(db, tid, True)['stats']['today'] == 0


async def test_network_log_only(db, tid):
    for t in [tid, tid + 1, tid + 2]:
        store.configure(db, t, dict(store.LIGHT, mode='custom', network=True, action='log'))
        await setup(t).on_message(incoming('https://example.org/test'), make_ctx(None))
    row = store.state(db, tid + 2, 7)
    assert row['score'] == 95 and '仅记录' in row['reason'] and not row['restricted_until']
    assert not store.dashboard(db, tid, True)['stats']['today']


async def test_guard_api(db, tid, aiohttp_client):
    client = await aiohttp_client(create_app())
    url = f'/api/{tid}/guard'
    db.upsert_staff(tid, 77, 'support')
    support = {'X-Init-Data': _make_init_data(77)}
    admin = {'X-Init-Data': _make_init_data(42)}
    assert (await client.get(url)).status == 403
    first = await (await client.get(url, headers=support)).json()
    assert first['config']['mode'] == 'off' and not first['can_edit']
    for path in [url, url + '/user']:
        assert (await client.post(path, headers=support, json={})).status == 403
    cfg = first['presets']['standard']
    assert (await (await client.post(url, headers=admin, json=cfg)).json())['config'] == cfg
    for bad in [[], {'mode': 'custom', 'captcha': 1}, {'mode': 'custom', 'window': 59},
                {'mode': 'other'}, {'mode': 'custom', 'attempts': True}, {'mode': 'off', 'bad': 1}]:
        assert (await client.post(url, headers=admin, json=bad)).status == 400
    assert store.config(db, tid) == cfg
    for bad in [-1, True, 0, '7', 2**65]:
        assert (await client.post(url + '/user', headers=admin,
                                  json={'user_id': bad, 'action': 'trust'})).status == 400
    for action in ('trust', 'reset', 'release'):
        response = await client.post(url + '/user', headers=admin, json={'user_id': 7, 'action': action})
        data = await response.json()
        assert data['users'][0]['trusted'] is (action == 'trust')
        assert 'challenge' not in data['users'][0]
    assert db.get_audit_logs(tid)[1] == 4
