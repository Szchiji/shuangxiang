"""固定自编样例，不是线上准确率；仅使用临时 SQLite 和 FakeBot。

复验统计：python -m pytest -q -s tests/test_marketing_zh.py
"""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from core import webapp
from core.database import DEFAULT_FILTER_KEYWORDS
from modules.auto_reply_module import SK_ANTIFLOOD, SK_FILTER_AUTO_BAN, AutoReplyModule
from tests.conftest import FakeBot, FakeMessage, make_ctx
from tests.test_filters import make_module, make_update

PACK = Path(__file__).resolve().parents[1] / "filters" / "marketing-zh.json"
ITEMS = json.loads(PACK.read_text(encoding="utf-8"))["items"]

# 顺序对应词包八个场景，每条规则三个正例；地址/用户名仅作文本，不访问。
ADS = (
    "拉群领红包，扫码进来",
    "拉\u200b群，领福利，请私聊",
    "加群领现金，联系＠demo_offer",
    "刷 单做任务，返佣很快",
    "补单任务，本金秒返",
    "点赞任务，每单赚20元",
    "跑\u200d分项目，佣金日结",
    "代收代付，现招人",
    "刷流水，提成日结",
    "精准引流，购买私聊",
    "飞机号，现货秒发",
    "TG成品号，批量出售",
    "充值100返1000，私聊办理",
    "充１００返１０００，加我参加",
    "充值：200，返利2000，扫码办理",
    "稳赚不赔，加我详谈",
    "保本高收益，联系＠demo_offer",
    "带你回本，T.ME/demo_offer",
    "博 彩，开户送彩金",
    "百家\u200b乐，下注返利",
    "新葡京，充值送彩金",
    "招代理，下级分成",
    "招\ufeff代\u200c理，日结佣金",
    "代理招募，永久分润",
    "PC28，欢迎来玩",  # 仅默认词命中，验证不是用新包替换默认词。
)
NORMAL = (
    "你好，请问机器人怎么使用？",
    "请拉我进项目群，方便讨论部署。",
    "请问加群审核需要多久？",
    "请私聊发一下订单号。",
    "扫码登录后台时显示过期。",
    "公司的福利怎么领取？",
    "春节红包怎么设置封面？",
    "请问返佣规则在哪里查看？",
    "这笔返现还没到账，能查一下吗？",
    "招募开源项目志愿者。",
    "兼职的合同需要签字吗？",
    "我们的工资日结，如何开票？",
    "账号登录失败，如何找回？",
    "飞机号是什么？我想了解术语。",
    "批量导出账号列表的按钮在哪？",
    "群发器为什么被管理员禁用？",
    "精准引流的数据分析怎么做？",
    "TG成品号买卖有安全风险吗？",
    "充值100没有到账，请私聊客服查询。",
    "充100返10是昨天的优惠吗？",
    "返利2000的订单在哪里查询？",
    "保本高收益为什么不可信？",
    "娱乐城的历史资料在哪里查？",
    "代理招募的合同能发我看看吗？",
)
# 默认宽词的既有误判；禁止把这四条算成新包的新增误判。
DEFAULT_FALSE_POSITIVES = (
    "菠菜怎么做好吃？",
    "考试怎么上分？",
    "彩票兑奖流程是什么？",
    "楼下返水了，联系维修师傅。",
)
# 新包没有语义否定/引用识别，投诉引用广告仍会误中，应明确展示。
QUOTED_FALSE_POSITIVES = (
    "有人发“刷单返佣”的广告，怎么举报？",
    "请处理这条垃圾信息：“精准引流，购买私聊”。",
)
# 有意保守的漏检边界，不把无证据/长距离/任意拆字都视作广告。
MISSES = (
    "私聊，稳赚不赔",  # 反向顺序不扩展。
    "刷单" + "。" * 25 + "返佣",  # 超过 24 字距离。
    "刷\u200b\u200b\u200b\u200b单返佣",  # 超过 3 个分隔字符。
    "欢迎了解我们的项目",  # 无组合特征。
)
GROUPS = {
    "ads": ADS,
    "normal": NORMAL,
    "default_false_positives": DEFAULT_FALSE_POSITIVES,
    "quoted_false_positives": QUOTED_FALSE_POSITIVES,
    "misses": MISSES,
}


def hits(rows, text):
    return any(AutoReplyModule._filter_matches(row, text, text.lower()) for row in rows)


def counts(rows):
    return {name: sum(hits(rows, text) for text in texts) for name, texts in GROUPS.items()}


async def import_pack(monkeypatch, tenant_id):
    """只替代鉴权上下文；调用真实后台导入函数、校验及入库代码。"""
    def auth(request, min_role):
        assert min_role == "admin"
        return {"id": tenant_id}

    async def body():
        return {"items": ITEMS}

    monkeypatch.setattr(webapp, "_auth", auth)
    response = await webapp._post_filters_import(SimpleNamespace(json=body))
    assert response.status == 200
    assert json.loads(response.text) == {"ok": True, "imported": len(ITEMS), "errors": []}


def test_pack_validation_and_rule_coverage():
    assert len(ITEMS) == 8
    keys = [webapp._parse_filter_keyword(item) for item in ITEMS]
    assert len(set(keys)) == len(keys)
    assert not set(keyword for keyword, _ in keys) & set(DEFAULT_FILTER_KEYWORDS)
    for index, item in enumerate(ITEMS):
        assert set(item) == {"keyword", "match_type"}
        assert item["match_type"] == "regex"
        # 规则没有无限量词、回溯引用或任意跨全文的前瞻。
        assert not any(token in item["keyword"] for token in ("*", "+", "(?=", "(?<=", "\\1"))
        assert all(hits([item], text) for text in ADS[index * 3:index * 3 + 3])
        assert not any(hits([item], text) for text in NORMAL)
    assert not any(hits(ITEMS, text) for text in DEFAULT_FALSE_POSITIVES + MISSES)
    assert all(hits(ITEMS, text) for text in QUOTED_FALSE_POSITIVES)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["text", "caption"])
async def test_baseline_then_real_import_and_message_flow(db, monkeypatch, field):
    db.upsert_user(99, "owner", "Owner")
    tid = db.add_tenant("offline-test-token", 99)
    other_tid = db.add_tenant("offline-other-token", 99)
    baseline = db.get_filters(tid)
    assert [r["keyword"] for r in baseline] == DEFAULT_FILTER_KEYWORDS
    assert counts(baseline) == {
        "ads": 2, "normal": 0, "default_false_positives": 4,
        "quoted_false_positives": 0, "misses": 0,
    }
    mod = make_module(db)
    mod.tenant_id = tid
    db.set_setting(tid, SK_ANTIFLOOD, "0")  # 隔离词包；不改变真实租户设置。
    before_settings = db.get_setting(tid, SK_FILTER_AUTO_BAN)
    for phase in ("baseline", "imported"):
        if phase == "imported":
            await import_pack(monkeypatch, tid)
        rows = db.get_filters(tid)
        if phase == "imported":
            assert len(rows) == len(baseline) + len(ITEMS)
            assert counts(rows) == {
                "ads": 25, "normal": 0, "default_false_positives": 4,
                "quoted_false_positives": 2, "misses": 0,
            }
        print(f"SAMPLE_ONLY {field} {phase}: {counts(rows)}")
        for texts in GROUPS.values():
            for text in texts:
                msg = FakeMessage(1, **{field: text})
                expected = hits(rows, text)
                ctx = make_ctx(FakeBot())
                if expected:
                    with pytest.raises(ApplicationHandlerStop):
                        await mod.on_message(make_update(7, msg), ctx)
                    assert db.get_intercept_logs(tid)[0]["reason"] == "filter"
                else:
                    await mod.on_message(make_update(7, msg), ctx)
                assert bool(msg.replies) is expected
                assert not db.is_banned(tid, 7)
                assert not ctx.bot.calls  # 不调用外部账号或服务。
    assert db.get_setting(tid, SK_FILTER_AUTO_BAN) == before_settings
    assert not db.get_bool_setting(tid, SK_FILTER_AUTO_BAN, False)
    assert len(db.get_filters(other_tid)) == len(DEFAULT_FILTER_KEYWORDS)
    assert all(log["auto_banned"] == 0 for log in db.get_intercept_logs(tid))


def test_separator_and_distance_boundaries():
    for sep in (" ", "\t", "\n", "\u200b", "\u200c", "\u200d", "\ufeff"):
        assert hits(ITEMS, f"刷{sep * 3}单返佣")
        assert not hits(ITEMS, f"刷{sep * 4}单返佣")
    assert hits(ITEMS, "刷单" + "。" * 24 + "返佣")
    assert not hits(ITEMS, "刷单" + "。" * 25 + "返佣")
    for text in ("拉群", "兼职", "返佣", "私聊", "账号", "代理", "充值100", "https://example.invalid"):
        assert not hits(ITEMS, text)


def test_long_near_misses_finish_in_subprocess():
    # 子进程有硬超时，避免退化正则挂住整个 pytest；不是生产性能保证。
    script = r"""
import json, re, sys
items = json.load(open(sys.argv[1], encoding='utf-8'))['items']
texts = ['刷单' * 16000, '充值99999返' * 8000, '招代' * 16000, 'a' * 65536]
for item in items:
    pattern = re.compile(item['keyword'], re.I)
    for text in texts:
        assert pattern.search(text) is None
"""
    import sys

    subprocess.run([sys.executable, "-c", script, str(PACK)], check=True, timeout=5)
