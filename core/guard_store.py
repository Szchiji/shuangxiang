"""防广告中心的租户设置和持久状态。原有基础策略不受防护模式切换影响。"""

import json
import time

KEY = 'guard_v1'
RANGES = {
    'verify_seconds': (30, 300), 'attempts': (1, 5), 'cooldown': (1, 1440),
    'limit': (0, 20), 'window': (60, 3600), 'threshold': (2, 20),
}
OFF = dict(mode='off', captcha=False, trust_reply=False, block_link=False,
           block_contact=False, block_forward=False, block_photo=False, block_video=False,
           block_file=False, block_via=False, duplicate=False, scan_qr=False, network=False,
           verify_seconds=60, attempts=3, cooldown=30, limit=0, window=600, threshold=3,
           action='block')
LIGHT = dict(OFF, mode='light', duplicate=True, block_via=True, trust_reply=True)
STANDARD = dict(LIGHT, mode='standard', captcha=True, block_link=True, block_forward=True,
                block_contact=True, block_video=True, block_file=True, scan_qr=True, limit=3)
STRICT = dict(STANDARD, mode='strict', block_photo=True, limit=1, action='restrict')
PRESETS = {p['mode']: p for p in (OFF, LIGHT, STANDARD, STRICT)}


def validate(raw):
    if not isinstance(raw, dict) or raw.keys() - OFF.keys():
        raise ValueError('防护配置包含未知选项')
    mode = raw.get('mode')
    if not isinstance(mode, str) or mode not in (*PRESETS, 'custom'):
        raise ValueError('请选择防护模式')
    result = {**PRESETS.get(mode, STANDARD), **raw}
    for key, default in OFF.items():
        value = result[key]
        if type(value) is not type(default):
            raise ValueError(f'{key} 类型错误')
        if key in RANGES:
            lo, hi = RANGES[key]
            if not lo <= value <= hi:
                raise ValueError(f'{key} 范围为 {lo}–{hi}')
    if result['action'] not in ('block', 'silent', 'log', 'restrict'):
        raise ValueError('无效的处理方式')
    if mode in PRESETS:
        # 防止部分提交让模式与实际行为不一致。联防始终需要明确选择。
        return dict(PRESETS[mode], network=mode != 'off' and result['network'])
    return result


def config(db, tid):
    raw = db.get_json_setting(tid, KEY, None)
    return validate(raw) if raw else OFF.copy()


def configure(db, tid, raw):
    cfg = validate(raw)
    with db._conn() as c:
        c.execute('''INSERT INTO tenant_kv(tenant_id,key,value) VALUES(?,?,?)
                     ON CONFLICT(tenant_id,key) DO UPDATE SET value=excluded.value''',
                  (tid, KEY, json.dumps(cfg)))
        c.execute("""UPDATE guard_users SET challenge='',expires=0,attempts=0
                     WHERE tenant_id=? AND (challenge<>'' OR attempts<>0)""", (tid,))
    return cfg


def state(db, tid, uid):
    with db._conn() as c:
        row = c.execute('SELECT * FROM guard_users WHERE tenant_id=? AND user_id=?',
                        (tid, uid)).fetchone()
    return dict(row) if row else dict(verified=0, trusted=0, attempts=0, restricted_until=0,
                                     challenge='', expires=0, quota='[]', reason='', score=0)


_FIELDS = {'verified', 'trusted', 'attempts', 'restricted_until', 'challenge', 'expires',
           'quota', 'reason', 'score'}


def save(db, tid, uid, *, event=False, **fields):
    """同步小事务，按字段合并；不在 Telegram 请求期间持有数据库锁。"""
    if not fields.keys() <= _FIELDS:
        raise ValueError('无效用户属性')
    fields['updated'] = int(time.time())
    columns = ','.join(fields)
    marks = ','.join('?' for _ in fields)
    sets = ','.join(f'{k}=excluded.{k}' for k in fields)
    with db._conn() as c:
        c.execute(f'''INSERT INTO guard_users(tenant_id,user_id,{columns}) VALUES(?,?,{marks})
                      ON CONFLICT(tenant_id,user_id) DO UPDATE SET {sets}''',
                  (tid, uid, *fields.values()))
        if event:
            c.execute('''INSERT INTO guard_daily VALUES(?,date('now'),1)
                         ON CONFLICT(tenant_id) DO UPDATE SET day=excluded.day,
                         events=CASE WHEN day=excluded.day THEN events+1 ELSE 1 END''', (tid,))


def manage(db, tid, uid, action):
    if type(uid) is not int or not 0 < uid < 2**53:
        raise ValueError('请填写有效的 Telegram 用户 ID')
    fields = dict(restricted_until=0, challenge='', expires=0, attempts=0, quota='[]', score=0)
    if action == 'trust':
        fields.update(verified=1, trusted=1, reason='已信任')
    elif action == 'reset':
        fields.update(verified=0, trusted=0, reason='已重置')
    elif action == 'release':
        fields.update(reason='已解除限制')
    else:
        raise ValueError('无效用户操作')
    save(db, tid, uid, **fields)


def trust_after_reply(db, tenant_id, user_id):
    cfg = config(db, tenant_id)
    if cfg['mode'] != 'off' and cfg['trust_reply'] and not db.is_banned(tenant_id, user_id):
        if not state(db, tenant_id, user_id)['trusted']:
            manage(db, tenant_id, user_id, 'trust')


def dashboard(db, tid, can_edit):
    with db._conn() as c:
        today = c.execute("SELECT events FROM guard_daily WHERE tenant_id=? AND day=date('now')",
                          (tid,)).fetchone()
        counts = c.execute('''SELECT COUNT(*) FILTER(WHERE restricted_until>?) AS restricted,
                              COUNT(*) FILTER(WHERE trusted=1) AS trusted
                              FROM guard_users WHERE tenant_id=?''', (int(time.time()), tid)).fetchone()
        users = c.execute('''SELECT user_id, trusted, verified, restricted_until, reason, score
                             FROM guard_users WHERE tenant_id=? ORDER BY updated DESC, rowid DESC
                             LIMIT 50''', (tid,)).fetchall()
    return dict(config=config(db, tid), presets=PRESETS, can_edit=can_edit,
                stats=dict(today=today[0] if today else 0, **dict(counts)),
                users=[dict(dict(r), trusted=bool(r['trusted']), verified=bool(r['verified']))
                       for r in users])
