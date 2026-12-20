"""离线测量防护入口到放行/拦截；只替换 Telegram 网络 I/O，保留真实图片解码、SQLite 和日志。"""
import argparse
import asyncio
import json
import math
import platform
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import patch


def summary(samples):
    return {'n': len(samples), 'p50_ms': statistics.median(samples),
            'p95_ms': sorted(samples)[math.ceil(len(samples) * .95) - 1],
            'total_ms': sum(samples), 'raw_ms': samples}


async def run(root, turn):
    from telegram.ext import ApplicationHandlerStop

    from core import guard_image, guard_signals
    from core import guard_store as store
    from core.database import Database
    from tests.conftest import FakeBot, make_ctx
    from tests.test_guard import incoming, setup
    from tests.test_guard_image import encode, qr_image

    Database._instance = None
    guard_signals.clear()
    db = Database(str(root / f'{turn}.db'))
    tid = db.add_tenant(token='offline', owner_user_id=42, bot_id=888,
                        bot_username='demo_bot', bot_name='bench')
    store.configure(db, tid, {'mode': 'standard'})
    mod, ctx = setup(tid), make_ctx(FakeBot())
    ctx.bot.id = 888
    data = encode(qr_image())
    counts = {'connections': 0, 'downloads': 0}
    original = sqlite3.connect

    def connect(*args, **kwargs):
        counts['connections'] += 1
        return original(*args, **kwargs)

    async def download(bot, photo):
        counts['downloads'] += 1
        return data

    def photo(key):
        return [NS(file_id=key, file_unique_id=key, width=300, height=300, file_size=len(data))]

    batches = [('text', 100, '请问订单什么时候发货', False),
               ('link', 30, '点击这里 https://example.org/promo', True),
               ('qr_first', 1, None, True), ('qr_repeat', 24, None, True)]
    result = {}
    uid = 1000
    for name, n, text, blocked in batches:
        updates = []
        for i in range(n):
            uid += 1
            store.save(db, tid, uid, verified=1)
            updates.append(incoming(text, uid, photo=photo(f'qr-{turn}') if text is None else ()))
        samples = []
        counts.update(connections=0, downloads=0)
        before = db.count_intercept_logs(tid, reason='guard')
        with patch.object(guard_image, '_download', download), patch.object(sqlite3, 'connect', connect):
            for update in updates:
                start = time.perf_counter_ns()
                try:
                    await mod.on_message(update, ctx)
                    stopped = False
                except ApplicationHandlerStop:
                    stopped = True
                samples.append((time.perf_counter_ns() - start) / 1e6)
                if blocked != stopped:
                    raise AssertionError(f'{name}: unexpected result')
        logs = db.get_intercept_logs(tid, reason='guard', limit=n)
        if db.count_intercept_logs(tid, reason='guard') - before != n * int(blocked):
            raise AssertionError(f'{name}: incorrect event count')
        if blocked:
            first = '图片含二维码' if text is None else '含链接'
            direct = min(n, 1 if name == 'qr_repeat' else 2)
            expected = [first] * direct + ['多个账号重复投递'] * (n - direct)
            if [r['rule'] for r in reversed(logs)] != expected:
                raise AssertionError(f'{name}: wrong interception order')
        result[name] = dict(summary(samples), **counts, blocked=n if blocked else 0)
    if hasattr(db, 'close'):
        db.close()
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--budget', action='store_true')
    opts = parser.parse_args()
    if not 1 <= opts.rounds <= 20:
        parser.error('--rounds: 1..20')
    sys.path.insert(0, str(opts.root.resolve()))
    with tempfile.TemporaryDirectory() as temp:
        rounds = [asyncio.run(run(Path(temp), turn)) for turn in range(opts.rounds)]
    result = {'python': platform.python_version(), 'arch': platform.machine(),
              'network': 'offline', 'rounds': rounds, 'summary': {}}
    print('Scenario    n    p50(ms)   p95(ms)   total(ms)  SQLite opens  downloads  blocked')
    for name in rounds[0]:
        rows = [r[name] for r in rounds]
        row = summary([value for r in rows for value in r['raw_ms']])
        row.pop('raw_ms')
        for key in ('connections', 'downloads', 'blocked'):
            row[key] = sum(r[key] for r in rows)
        result['summary'][name] = row
        print(f"{name:<10} {row['n']:>3} {row['p50_ms']:>10.3f} {row['p95_ms']:>9.3f} "
              f"{row['total_ms']:>11.2f} {row['connections']:>13} {row['downloads']:>10} {row['blocked']:>8}")
    if opts.out:
        opts.out.write_text(json.dumps(result, indent=2) + '\n')
    if opts.budget:
        for name in ('text', 'link', 'qr_repeat'):
            if statistics.median(r[name]['p95_ms'] for r in rounds) > 15:
                raise SystemExit(f'{name}: median P95 exceeds 15 ms')
        if any(r['qr_repeat']['downloads'] or r['text']['connections'] > 1 for r in rounds):
            raise SystemExit('Repeated image downloads or database connection churn')
        print('PASS: latency, image reuse and connection budgets')


if __name__ == '__main__':
    main()
