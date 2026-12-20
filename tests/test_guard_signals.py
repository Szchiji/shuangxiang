"""不访问 Telegram 或网络的确定性广告防护测试。"""

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace as Obj

import pytest
from telegram import Message

from core import guard_signals as guard
from core.guard_signals import clear, flags, observe

LONG = "全新推广活动现在正式上线，提供稳定专业服务与丰富产品，欢迎了解详情并参与本次限时优惠活动，合作伙伴现可免费领取专属礼包。"


def message(text=None, **kwargs):
    return Obj(text=text, **kwargs)


def entity(kind, **kwargs):
    return Obj(type=kind, **kwargs)


@pytest.fixture(autouse=True)
def isolated_state():
    clear()
    yield
    clear()


@pytest.mark.parametrize("text", [
    "https://example.com/offer", "HTTP://EXAMPLE.COM", "example.org",
    "子句 www.example.net/path", "t.me/promotion", "tg://resolve?domain=channel",
    "https://127.0.0.1/path", "看这里 example.com。", "example.com.", "访问example.com",
    "访问example.com获取详情",
])
def test_link_flags(text):
    assert flags(message(text)) == {"link"}


@pytest.mark.parametrize("field", ["text", "caption"])
@pytest.mark.parametrize("kind", ["url", "text_link"])
def test_link_entities_and_caption(field, kind):
    fields = {field: "隐藏", "entities" if field == "text" else "caption_entities": [
        entity(kind, offset=0, length=2, url="https://example.com/landing")
    ]}
    assert flags(Obj(**fields)) == {"link"}


@pytest.mark.parametrize("text", [
    "找 @seller_123", "+86 138 0013 8000", "13800138000", "联系@seller123获取详情",
    "电话13800138000联系",
])
def test_contact_flags(text):
    assert flags(message(text)) == {"contact"}


@pytest.mark.parametrize("kind", ["mention", "text_mention", "phone_number"])
def test_contact_entities(kind):
    assert flags(message("甲", entities=[entity(kind, offset=0, length=1)])) == {"contact"}


def test_contact_card_and_dict_support():
    assert flags({"contact": {"phone_number": "+8613800138000"}}) == {"contact"}
    assert flags({"caption": "优惠 @seller123 https://example.com", "via_bot": {"id": 1}}) == {
        "contact", "link", "via_bot",
    }


@pytest.mark.parametrize("field", guard._FORWARD_FIELDS)
def test_all_forward_sources(field):
    assert flags(message(**{field: Obj(type="hidden_user")})) == {"forward"}


def test_no_flags_or_invented_flags():
    assert flags(None) == set()
    assert flags(message("你好，请问价格多少？", forward_origin=None, via_bot=None)) == set()
    assert flags(message("订单 2026-12-21，版本 1.2.3，邮箱 somebody@example.com")) == set()
    msg = message("@seller123 https://example.com", contact=Obj(),
                  forward_origin=Obj(), via_bot=Obj(id=1))
    assert flags(msg) == {"link", "contact", "forward", "via_bot"}


def test_long_text_normalization_and_distinct_users():
    assert observe(1, 1, message(LONG), now=100) == ""
    assert observe(1, 1, message(LONG), now=101) == ""
    assert observe(1, 2, message(" \n" + LONG.replace("，", "\u200b，\n")), now=102) == ""
    assert observe(1, 3, message(caption=LONG), now=103) == "duplicate"


def test_nfkc_case_and_punctuation_normalization():
    text = "Professional campaign information with comprehensive products and reliable services"
    assert observe(1, 1, message(text), threshold=2, now=100) == ""
    assert observe(1, 2, message(text.upper().replace(" ", "，")), threshold=2, now=100) == "duplicate"


@pytest.mark.parametrize("text", [
    "你好", "您好", "hi", "hello", "在吗", "请问价格多少", "想咨询一下", "谢谢",
    "请问怎么安装这个软件？我已经按照说明重试很多次了，但是还是无法成功打开，希望可以帮忙查看一下具体原因并指导解决方法。",
    "How can I use this documentation? https://example.com/docs",
    "请问这个链接怎么打开 https://example.com/path", "@seller123", "13800138000",
    "联系 @seller123 讨论明天的会议", "请问可以给这个电话 13800138000 回电吗",
    "请问优惠价格多少 @seller123", "这个产品是否还可以购买 https://example.com",
])
def test_greetings_questions_and_bare_contacts_not_fingerprinted(text):
    for user in range(8):
        assert observe(1, user, message(text), threshold=2, now=100) == ""


def test_different_text_and_tenant_isolation():
    assert observe(1, 1, message(LONG), threshold=2, now=100) == ""
    assert observe(2, 2, message(LONG), threshold=2, now=100) == ""
    assert observe(1, 2, message("完全不同的通知内容"), threshold=2, now=100) == ""
    assert observe(1, 2, message(LONG), threshold=2, now=100) == "duplicate"


def test_promotional_link_canonicalization_preserves_destination():
    assert observe(1, 1, message("优惠 https://WWW.EXAMPLE.COM/Offer/?utm_source=a&x=1"),
                   threshold=2, now=100) == ""
    assert observe(1, 2, message("促销 http://example.com/Offer?x=1#top"),
                   threshold=2, now=100) == "duplicate"
    assert observe(1, 3, message("推广 https://example.com/Else?x=1"),
                   threshold=2, now=100) == ""
    assert observe(1, 4, message("推广 https://example.com/Offer?x=2"),
                   threshold=2, now=100) == ""


def test_url_path_is_case_sensitive():
    assert observe(1, 1, message("https://example.com/Case"), threshold=2, now=100) == ""
    assert observe(1, 2, message("https://example.com/case"), threshold=2, now=100) == ""


def test_hidden_links_and_utf16_offsets():
    # emoji 占两个 UTF-16 单元；实体引用 URL 的偏移也必须正确。
    text = "😀https://example.com/Offer"
    url_entity = entity("url", offset=2, length=len(text) - 1)
    assert observe(1, 1, message(text, entities=[url_entity]), threshold=2, now=100) == ""
    hidden = message(caption="优惠点击领取", caption_entities=[
        entity("text_link", offset=2, length=4, url="https://example.com/Offer")
    ])
    assert observe(1, 2, hidden, threshold=2, now=100) == "duplicate"


@pytest.mark.parametrize("first,second", [
    (message("优惠加我 @seller123"), message("兼职私聊 @SELLER123")),
    (message("推广电话 +86 138 0013 8000"), message("返佣联系 +8613800138000")),
    (message("推广", contact=Obj(phone_number="13800138000")),
     message("优惠联系 13800138000")),
    (message("推广", entities=[entity("text_mention", offset=0, length=2, user=Obj(id=99))]),
     message("优惠", entities=[entity("text_mention", offset=0, length=2, user=Obj(id=99))])),
])
def test_advertised_contacts(first, second):
    assert observe(1, 1, first, threshold=2, now=100) == ""
    assert observe(1, 2, second, threshold=2, now=100) == "duplicate"


def test_phone_entity_utf16_extraction():
    first = message("推广😀13800138000", entities=[
        entity("phone_number", offset=4, length=11)
    ])
    assert observe(1, 1, first, threshold=2, now=100) == ""
    assert observe(1, 2, message("优惠电话 13800138000"), threshold=2, now=100) == "duplicate"


def test_unrelated_features_do_not_add_counts():
    for user, text in enumerate(("https://example.com/A", "https://example.com/B",
                                 "https://example.com/C")):
        assert observe(1, user, message(text), threshold=3, now=100) == ""


def test_photo_unique_id_not_file_id():
    a = message(photo=[Obj(file_id="file-a", file_unique_id="same-photo")])
    b = message(photo=[Obj(file_id="file-b", file_unique_id="same-photo")])
    c = message(photo=[Obj(file_id="file-b", file_unique_id="different-photo")])
    assert observe(1, 1, a, threshold=2, now=100) == ""
    assert observe(1, 2, c, threshold=2, now=100) == ""
    assert observe(1, 3, b, threshold=2, now=100) == "duplicate"


def test_file_id_alone_and_empty_visual_are_not_used():
    for user in range(5):
        assert observe(1, user, message(photo=[Obj(file_id="same")]), visual="  ",
                       threshold=2, now=100) == ""


def test_visual_exact_matching():
    assert observe(1, 1, message(), visual="hash-a", threshold=2, now=100) == ""
    assert observe(1, 2, message(), visual="hash-b", threshold=2, now=100) == ""
    assert observe(1, 3, message(), visual="hash-a", threshold=2, now=100) == "duplicate"


def test_expiry_is_exclusive_and_refreshes_only_same_member():
    msg = message(LONG)
    assert observe(1, 1, msg, threshold=2, window=60, now=100) == ""
    assert observe(1, 2, msg, threshold=2, window=60, now=160) == ""
    assert observe(1, 3, msg, threshold=2, window=60, now=161) == "duplicate"
    assert observe(1, 4, msg, threshold=2, window=60, now=222) == ""


def test_short_original_ttl_does_not_resurrect_with_long_query():
    msg = message(LONG)
    observe(1, 1, msg, window=60, now=100)
    assert observe(1, 2, msg, window=3600, threshold=2, now=161) == ""


def test_current_shorter_window_filters_prior_long_contribution():
    msg = message(LONG)
    observe(1, 1, msg, window=3600, now=100)
    assert observe(1, 2, msg, window=60, threshold=2, now=161) == ""


def test_window_and_threshold_lower_clamps():
    msg = message(LONG)
    observe(1, 1, msg, threshold=0, window=0, now=100)
    assert observe(1, 2, msg, threshold=0, window=0, now=159) == "duplicate"
    assert observe(1, 3, msg, threshold=0, window=0, now=219) == ""


def test_window_and_threshold_upper_clamps():
    msg = message(LONG)
    for user in range(19):
        assert observe(1, user, msg, threshold=999, window=99999, now=100) == ""
    assert observe(1, 19, msg, threshold=999, window=99999, now=100) == "duplicate"
    assert observe(1, 20, msg, threshold=999, window=99999, now=3700) == ""


def test_network_requires_opt_in_same_user_and_three_distinct_tenants():
    msg = message(LONG)
    for tenant in range(5):
        assert observe(tenant, 7, msg, now=100) == ""
    for tenant in (10, 10, 11):
        assert observe(tenant, 7, msg, network=True, now=100) == ""
    assert observe(12, 8, msg, network=True, now=100) == ""
    assert observe(12, 7, msg, network=True, now=100) == "network"
    assert observe(13, 7, msg, network=False, now=100) == ""


def test_network_threshold_independent_of_local_and_network_priority():
    msg = message(LONG)
    observe(1, 7, msg, network=True, threshold=20, now=100)
    observe(2, 7, msg, network=True, threshold=20, now=100)
    assert observe(3, 7, msg, network=True, threshold=20, now=100) == "network"
    clear()
    observe(1, 7, msg, network=True, threshold=2, now=100)
    observe(2, 7, msg, network=True, threshold=2, now=100)
    observe(3, 8, msg, network=True, threshold=2, now=100)
    assert observe(3, 7, msg, network=True, threshold=2, now=100) == "network"


def test_network_opt_out_withdraws_all_previous_users_and_content():
    msg = message(LONG)
    for tenant in (1, 2):
        observe(tenant, 7, msg, network=True, now=100)
        observe(tenant, 8, message(), visual="image", network=True, now=100)
    # 普通问候同样传递租户退出联防的状态，不要求携带广告特征。
    observe(1, 99, message("你好"), network=False, now=101)
    assert observe(3, 7, msg, network=True, now=102) == ""
    assert observe(3, 8, message(), visual="image", network=True, now=102) == ""
    assert observe(4, 7, msg, network=True, now=103) == "network"
    assert observe(4, 8, message(), visual="image", network=True, now=103) == "network"


def test_network_cannot_pool_different_content_or_users():
    for tenant in range(10):
        assert observe(tenant, tenant, message(LONG), network=True, now=100) == ""
        assert observe(tenant, 99, message(), visual=f"unique-{tenant}",
                       network=True, now=100) == ""


def test_network_expiry():
    msg = message(LONG)
    observe(1, 7, msg, network=True, window=60, now=100)
    observe(2, 7, msg, network=True, window=60, now=101)
    assert observe(3, 7, msg, network=True, window=60, now=160) == ""
    assert observe(4, 7, msg, network=True, window=60, now=161) == ""
    assert observe(5, 7, msg, network=True, window=60, now=162) == "network"


def test_clear_tenant_preserves_others_and_removes_network_contribution():
    msg = message(LONG)
    observe(1, 7, msg, network=True, now=100)
    observe(2, 7, msg, network=True, now=100)
    observe(2, 8, msg, threshold=3, now=100)
    clear(1)
    assert observe(3, 7, msg, network=True, now=100) == ""
    assert observe(2, 9, msg, threshold=3, now=100) == "duplicate"
    assert observe(1, 8, msg, threshold=2, now=100) == ""
    clear()
    assert observe(2, 10, msg, threshold=2, network=True, now=100) == ""


def test_memory_bounds_and_lazy_sweep(monkeypatch):
    monkeypatch.setattr(guard, "_MAX_BUCKETS", 5)
    for user in range(100):
        observe(user, user, message(), visual=f"visual-{user}", network=True, now=100)
        assert len(guard._BUCKETS) <= 5
        expected = Counter(member for key, members in guard._BUCKETS.items()
                           if key[0] == "network" for member in members)
        assert guard._NETWORK_TENANTS == expected
    for user in range(100):
        observe(999, user, message(), visual="same", now=100)
    assert all(len(members) <= 20 for members in guard._BUCKETS.values())
    observe(1, 1, message("你好"), now=3700)
    assert not guard._BUCKETS
    assert not guard._NETWORK_TENANTS


def test_stored_state_has_only_digests_and_timestamps():
    observe(123456789, 987654321, message(LONG), network=True, now=100)
    assert guard._BUCKETS
    for (scope, owner, feature), members in guard._BUCKETS.items():
        assert scope in ("local", "network")
        assert isinstance(owner, bytes) and len(owner) == 16
        assert isinstance(feature, bytes) and len(feature) == 16
        assert all(isinstance(member, bytes) and len(member) == 16 for member in members)
        assert all(stamp == 100 and expires == 700 for stamp, expires in members.values())
    assert LONG not in repr(guard._BUCKETS)
    assert "123456789" not in repr(guard._BUCKETS)
    assert "987654321" not in repr(guard._BUCKETS)


@pytest.mark.parametrize("now", [float("nan"), float("inf"), -float("inf")])
def test_reject_nonfinite_clock(now):
    with pytest.raises(ValueError, match="finite"):
        observe(1, 1, message(LONG), now=now)


def test_default_monotonic_clock(monkeypatch):
    monkeypatch.setattr(guard.time, "monotonic", lambda: 100.0)
    assert observe(1, 1, message(LONG), threshold=2) == ""
    assert observe(1, 2, message(LONG), threshold=2) == "duplicate"


def test_concurrent_observations_are_safe():
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(
            lambda user: observe(1, user, message(LONG), threshold=20, now=100),
            range(100),
        ))
    assert results.count("duplicate") == 81
    assert all(len(members) <= 20 for members in guard._BUCKETS.values())


def test_real_telegram_message_without_bot_or_download():
    msg = Message.de_json({
        "message_id": 1, "date": 100, "chat": {"id": 1, "type": "private"},
        "caption": "优惠领取",
        "caption_entities": [{"type": "text_link", "offset": 0, "length": 4,
                              "url": "https://example.com/offer"}],
        "photo": [{"file_id": "file", "file_unique_id": "unique", "width": 100,
                   "height": 100}],
        "forward_origin": {"type": "hidden_user", "date": 100, "sender_user_name": "X"},
        "via_bot": {"id": 8, "first_name": "Bot", "is_bot": True},
    }, bot=None)
    assert flags(msg) == {"link", "forward", "via_bot"}
    assert observe(1, 1, msg, threshold=2, now=100) == ""
    assert observe(1, 2, msg, threshold=2, now=100) == "duplicate"


def test_malformed_entity_offsets_and_url_are_safe():
    msg = message("广告", entities=[
        entity("url", offset=-1, length=5),
        entity("mention", offset="bad", length=4),
        entity("text_link", offset=0, length=2, url="https://[invalid"),
    ])
    assert flags(msg) == {"link", "contact"}
    assert observe(1, 1, msg, threshold=2, now=100) == ""
    assert observe(1, 2, msg, threshold=2, now=100) == ""


def test_network_member_limit_and_reference_cleanup():
    for tenant in range(100):
        observe(tenant, 1, message(), visual="same", network=True, now=100)
    expected = Counter(member for key, members in guard._BUCKETS.items()
                       if key[0] == "network" for member in members)
    assert len(guard._NETWORK_TENANTS) == 20
    assert guard._NETWORK_TENANTS == expected
    clear(99)
    assert guard._digest("tenant", 99) not in guard._NETWORK_TENANTS
    clear()
    assert not guard._NETWORK_TENANTS


def test_multiple_phone_numbers_are_not_merged():
    first = message("优惠联系电话 13800138000 13900139000")
    assert flags(first) == {"contact"}
    assert observe(1, 1, first, threshold=2, now=100) == ""
    assert observe(1, 2, message("推广电话 13900139000"), threshold=2, now=100) == "duplicate"
