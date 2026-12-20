"""租户私聊防护：先验证，后评估内容，最后在转发前扣减首联额度。"""

import json
import logging
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import ApplicationHandlerStop

from core import guard_store as store

logger = logging.getLogger('shuangxiang.guard')
_WORDS = ('苹果', '汽车', '雨伞', '飞机', '西瓜', '月亮', '书包', '小船', '树叶', '杯子', '星星', '香蕉')
_RISK = {
    'network': ('跨克隆重复投递', 95), 'duplicate': ('多个账号重复投递', 90),
    'via_bot': ('第三方机器人', 85), 'qr': ('图片含二维码', 80),
    'forward': ('转发消息', 55), 'link': ('含链接', 45), 'contact': ('含联系方式', 40),
    'photo': ('首次联系图片', 30), 'file': ('首次联系文件', 30),
    'video': ('首次联系视频', 30), 'unreadable': ('无法完成图片检查', 10),
    'limit': ('首次联系额度已用完', 20),
}


def _event(db, tid, uid, reason, score=0, **changes):
    store.save(db, tid, uid, event=True, reason=reason, score=score, **changes)
    # 防护日志不需要复制任何消息、二维码内容或平台内其他租户的信息。
    try:
        db.add_intercept_log(tid, 'guard', user_id=uid, rule=reason)
    except Exception:
        # 附加日志失败不能打断已保存的验证题目或消息处置。
        logger.exception('写入防护日志失败')


async def _stop(msg, text=''):
    if text:
        try:
            await msg.reply_text(text)
        except TelegramError:
            logger.warning('防护提示未能发送')
    raise ApplicationHandlerStop


async def _challenge(db, tid, uid, msg, cfg, failures=0, query=None):
    words = secrets.SystemRandom().sample(_WORDS, 6)
    correct = secrets.randbelow(len(words))
    nonce = secrets.token_hex(8)
    buttons = [InlineKeyboardButton(w, callback_data=f'gd:{nonce}:{i}')
               for i, w in enumerate(words)]
    markup = InlineKeyboardMarkup([buttons[:3], buttons[3:]])
    ttl = cfg['verify_seconds']
    text = (f'首次联系验证：请点击「{words[correct]}」。\n'
            f'{ttl} 秒内有效，还可尝试 {cfg["attempts"] - failures} 次。'
            '\n刚才的消息未转发，验证后请重新发送。')
    answer = f'gd:{nonce}:{correct}'
    _event(db, tid, uid, '验证答错' if query else '等待验证', 0,
           attempts=failures, challenge=answer, expires=int(time.time()) + ttl)
    try:
        if query:
            await query.edit_message_text(text, reply_markup=markup)
        else:
            await msg.reply_text(text, reply_markup=markup)
    except TelegramError:
        if store.state(db, tid, uid)['challenge'] == answer:
            store.save(db, tid, uid, challenge='', expires=0)
        logger.warning('验证按钮发送失败，允许下一条消息重新申请')


async def on_verify(db, tid, update):
    q = update.callback_query
    uid = update.effective_user.id
    cfg = store.config(db, tid)
    row = store.state(db, tid, uid)
    now = int(time.time())
    # 题目绑定当前租户、私聊用户及随机轮次。错误一次也要换题，旧按钮不能重试。
    data = q.data if isinstance(q.data, str) else ''
    answer = row['challenge']
    if (not cfg['captcha'] or not answer or row['verified'] or now >= row['expires']
            or row['restricted_until'] > now or getattr(q.message, 'chat_id', None) != uid
            or db.is_banned(tid, uid) or data.rpartition(':')[0] != answer.rpartition(':')[0]):
        await q.answer('此题已失效，请重新发送消息。', show_alert=True)
        return
    if data == answer:
        store.save(db, tid, uid, verified=1, attempts=0, challenge='', expires=0,
                   reason='验证通过', score=0)
        text = '验证通过。刚才的消息未转发，请重新发送。'
    else:
        failures = row['attempts'] + 1
        if failures < cfg['attempts']:
            await _challenge(db, tid, uid, q.message, cfg, failures, q)
            await q.answer('选择错误，请按新题目再试。')
            return
        _event(db, tid, uid, '验证失败，临时限制', 75,
               restricted_until=now + cfg['cooldown'] * 60, challenge='', expires=0, attempts=0)
        text = f'验证未通过，请在 {cfg["cooldown"]} 分钟后重试。'
    await q.answer(text, show_alert=True)
    try:
        await q.edit_message_text(text)
    except TelegramError:
        logger.debug('验证结果已保存，原消息不可编辑')


def _media_flags(msg):
    result = set()
    if getattr(msg, 'photo', None):
        result.add('photo')
    if any(getattr(msg, key, None) for key in ('video', 'video_note', 'animation')):
        result.add('video')
    if any(getattr(msg, key, None) for key in ('document', 'audio', 'voice', 'sticker')):
        result.add('file')
    document = getattr(msg, 'document', None)
    mime = getattr(document, 'mime_type', '') or ''
    if mime.startswith('image/'):
        result.add('photo')
    if mime.startswith('video/'):
        result.add('video')
    return result


async def _decision(db, tid, uid, msg, cfg, risks):
    reason_key = max(risks, key=lambda k: _RISK[k][1])
    reason, score = _RISK[reason_key]
    action = cfg['action']
    changes = {}
    if action == 'restrict' and score >= 75:
        changes['restricted_until'] = int(time.time()) + cfg['cooldown'] * 60
        reason += '，临时限制'
    if action == 'log':
        reason += '（仅记录）'
    _event(db, tid, uid, reason, score, **changes)
    if action == 'log':
        return
    if action == 'silent':
        await _stop(msg)
    if changes:
        await _stop(msg, f'消息未发送，请在 {cfg["cooldown"]} 分钟后重试。')
    if reason_key == 'limit':
        await _stop(msg, '消息未发送。请等待客服回复，或稍后再试。')
    await _stop(msg, '消息未发送。请先用简短文字说明来意，不要附带链接或联系方式。')


async def screen(db, tid, update, ctx):
    """在旧过滤词之后、自动回复之前。返回需要首联额度检查的配置。"""
    cfg = store.config(db, tid)
    if cfg['mode'] == 'off':
        return None
    msg, uid = update.message, update.effective_user.id
    if db.has_min_role(tid, uid, 'support'):
        return None
    if db.is_banned(tid, uid):
        await _stop(msg)
    row = store.state(db, tid, uid)
    now = int(time.time())
    if row['restricted_until'] > now:
        await _stop(msg)
    if row['trusted']:
        return None
    if cfg['captcha'] and not row['verified']:
        if not row['challenge'] or row['expires'] <= now:
            await _challenge(db, tid, uid, msg, cfg, row['attempts'])
        await _stop(msg)

    from core import guard_signals
    kinds = guard_signals.flags(msg) | _media_flags(msg)
    risks = {k for k in kinds if cfg.get('block_via' if k == 'via_bot' else 'block_' + k)}
    visual = ''
    if 'photo' in kinds and cfg['scan_qr'] and not risks:
        from core.guard_image import inspect_photo
        is_qr, visual = await inspect_photo(ctx.bot, msg)
        # 在等待下载时，用户可能已被限制、重置或切换到其他策略。
        row = store.state(db, tid, uid)
        if (row['restricted_until'] > time.time() or db.is_banned(tid, uid)
                or store.config(db, tid) != cfg or (cfg['captcha'] and not row['verified'])):
            await _stop(msg)
        if row['trusted']:
            return None
        if is_qr:
            risks.add('qr')
        elif not visual:
            risks.add('unreadable')
    if cfg['duplicate'] or cfg['network']:
        signal = guard_signals.observe(tid, uid, msg, visual=visual, window=cfg['window'],
                                       threshold=cfg['threshold'], network=cfg['network'])
        if signal and cfg[signal]:
            risks.add(signal)
    if risks:
        await _decision(db, tid, uid, msg, cfg, risks)
    return cfg if cfg['limit'] else None


async def quota(db, tid, update, cfg):
    """自动回复不占用名额；同一相册只占一次，每一张仍要独立检查。"""
    if not cfg:
        return
    msg, uid = update.message, update.effective_user.id
    now = int(time.time())
    row = store.state(db, tid, uid)
    if row['trusted']:
        return
    items = [(t, group) for t, group in json.loads(row['quota']) if now - t < 3600]
    album = getattr(msg, 'media_group_id', None)
    if album and any(group == album for _, group in items):
        return
    if len(items) >= cfg['limit']:
        await _decision(db, tid, uid, msg, cfg, {'limit'})
        return
    items.append((now, album))
    store.save(db, tid, uid, quota=json.dumps(items))
