"""Telegram 广告信号；纯内存、无网络 IO，不负责封禁或读取租户配置。

本地 threshold 计入当前用户；联防阈值独立固定为 3 个租户。同一特征分别
计数，不拼凑无关特征。调用者关闭本地去重时可忽略 duplicate，但仍应调用
observe 并处理 network。network=False 调用会撤回该租户既往联防贡献。
"""

import math
import re
import secrets
import time
import unicodedata
from collections import OrderedDict
from hashlib import blake2b
from threading import RLock
from urllib.parse import parse_qsl, urlencode, urlsplit

_MAX_BUCKETS = 4096
_MAX_MEMBERS = 20
_MAX_FEATURES = 32
_SWEEP_INTERVAL = 30
_KEY = secrets.token_bytes(32)
_LOCK = RLock()
# 键和成员均为进程随机密钥摘要，不保存原文、链接、电话或明文用户 ID。
_BUCKETS: OrderedDict[tuple[str, bytes, bytes], OrderedDict[bytes, tuple[float, float]]] = (
    OrderedDict()
)
# 仅为仍留有联防贡献的租户保存引用数，生命周期、上限均受桶约束。
_NETWORK_TENANTS: dict[bytes, int] = {}
_last_sweep: float | None = None

_URL = re.compile(
    r"[a-z][a-z0-9+.-]{1,15}://[^\s<>\"'，。！？；、]+"
    r"|(?<![a-z0-9_@.-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:xn--[a-z0-9-]+|[a-z]{2,63})(?![a-z0-9_-]|\.[a-z0-9])"
    r"(?::\d{1,5})?(?:[/#?][^\s<>\"'，。！？；、]*)?",
    re.I,
)
_MENTION = re.compile(r"(?<![a-z0-9_@])@[a-z][a-z0-9_]{2,31}(?![a-z0-9_])", re.I)
_PHONE = re.compile(r"(?<![a-z0-9_])\+?\d(?:[ ()-]*\d){6,14}(?![a-z0-9_])", re.I)
_AD = re.compile(
    r"广告|推广|促销|优惠|返利|返佣|赚钱|兼职|招商|代理招募|引流|加微|加v|"
    r"加我|私聊|接单|业务合作|免费领取|限时|注册.{0,8}(?:送|领)|"
    r"欢迎(?:访问|加入)|点击(?:链接|领取)|购买|下单|领福利|"
    r"\b(?:sale|discount|promo|buy|earn|join|click|affiliate|giveaway)\b",
    re.I,
)
_QUESTION = re.compile(
    r"请问|想问|想咨询|咨询一下|咨询下|怎么|如何|能否|可否|是否|多少钱|价格多少|有没有|"
    r"\b(?:how|what|where|when|why|can\s+(?:i|you)|could\s+you)\b",
    re.I,
)
_FORWARD_FIELDS = (
    "forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
    "forward_date", "forward_signature", "forward_from_message_id", "is_automatic_forward",
)


def _get(obj, name, default=None):
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _visible(value: str) -> str:
    return "".join(
        c for c in unicodedata.normalize("NFKC", value)
        if unicodedata.category(c) != "Cf"
    )


def _normal(value: str) -> str:
    return _visible(value).casefold()


def _entity_text(text, entity):
    # Telegram 的偏移和长度单位为 UTF-16 code unit，而非 Python 字符。
    offset, length = _get(entity, "offset", 0), _get(entity, "length", 0)
    if not isinstance(offset, int) or not isinstance(length, int) or offset < 0 or length < 0:
        return ""
    return text.encode("utf-16-le")[offset * 2:(offset + length) * 2].decode(
        "utf-16-le", errors="ignore"
    )


def _phones(text):
    result = set()
    for match in _PHONE.finditer(text):
        if re.search(r'(?:订单号?|工单号?|单号|编号|流水号|交易号|订单编号|order\s*(?:id|no)?)\s*[:：#-]?\s*$',
                     text[max(0, match.start() - 24):match.start()], re.I):
            continue
        value = match.group().strip()
        digits = re.sub(r"\D", "", value)
        if 7 <= len(digits) <= 15 and not re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", value):
            result.add(digits)
    return result


def _signals(msg):
    result, links, contacts, texts = set(), set(), set(), []
    for field, entity_field in (("text", "entities"), ("caption", "caption_entities")):
        text = _get(msg, field) or ""
        texts.append(text)
        clean = _visible(text)
        links.update(m.group() for m in _URL.finditer(clean))
        contacts.update(m.group().casefold() for m in _MENTION.finditer(clean))
        contacts.update(_phones(clean))
        for entity in (_get(msg, entity_field) or ())[:128]:
            kind = _get(entity, "type")
            value = _entity_text(text, entity)
            if kind in ("url", "text_link"):
                result.add("link")
                target = _get(entity, "url") if kind == "text_link" else value
                if target:
                    links.add(target)
            elif kind in ("mention", "text_mention", "phone_number"):
                result.add("contact")
                if kind == "text_mention":
                    user_id = _get(_get(entity, "user"), "id")
                    if user_id is not None:
                        contacts.add(f"user:{user_id}")
                elif kind == "phone_number":
                    contacts.update(_phones(_normal(value)))
                elif value:
                    contacts.add(_normal(value))
    card = _get(msg, "contact")
    if card is not None:
        result.add("contact")
        number = _get(card, "phone_number") or ""
        contacts.update(_phones(number))
    if links:
        result.add("link")
    if contacts:
        result.add("contact")
    if any(_get(msg, name) for name in _FORWARD_FIELDS):
        result.add("forward")
    if _get(msg, "via_bot"):
        result.add("via_bot")
    return result, "\n".join(texts), links, contacts


def flags(msg) -> set[str]:
    """提取 text/caption、实体、名片、现代/旧版转发字段及 via_bot 的四类信号。"""
    return _signals(msg)[0]


def _digest(kind, value):
    return blake2b(
        (kind + "\0" + str(value)).encode(), key=_KEY, digest_size=16
    ).digest()


def _canonical_url(value):
    value = unicodedata.normalize("NFKC", value).strip().rstrip(".,!?:;，。！？；、)]}）】")
    try:
        parsed = urlsplit(value if "://" in value else "https://" + value)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        if not host:
            return ""
        port = parsed.port
        default_port = {"http": 80, "https": 443}.get(parsed.scheme)
        authority = host + (f":{port}" if port is not None and port != default_port else "")
        if parsed.scheme not in ("http", "https"):
            authority = parsed.scheme + "://" + authority
        query = sorted(
            (k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
            if not k.casefold().startswith("utm_") and k.casefold() not in ("gclid", "fbclid")
        )
        return authority + parsed.path.rstrip("/") + ("?" + urlencode(query) if query else "")
    except ValueError:
        return ""


def _fingerprints(msg, visual):
    _, text, links, contacts = _signals(msg)
    text = _normal(text)
    advertising = bool(_AD.search(text))
    questioning = bool(_QUESTION.search(text))
    compact = re.sub(r"[\W_]+", "", text)
    features = []
    if not questioning:
        if len(compact) >= 48 and len(set(compact)) >= 12:
            features.append(_digest("text", compact))
        # 中文推广往往没有长文或链接，要求明显的推广特征才合并金额变体。
        if not links and re.search('日结|日赚|高薪招聘|兼职招募|领红包|免费领取|精准引流|'
                                   '高额返佣|免费空投|稳赚|刷单|佣金秒结|扫码入群', compact):
            template = re.sub(r'\d+', '#', compact)
            if len(template) >= 9 and len(set(template)) >= 7:
                features.append(_digest('campaign', template))
        # 短链接文案可参与去重；普通带链接的咨询不参与。
        remainder = _URL.sub("", text).strip()
        if advertising or len(re.sub(r"\W", "", remainder)) <= 16:
            for link in sorted(links)[:16]:
                canonical = _canonical_url(link)
                if canonical:
                    features.append(_digest("link", canonical))
    if advertising and not questioning:
        features.extend(_digest("contact", value) for value in sorted(contacts)[:8])
    photos = _get(msg, "photo") or ()
    if photos:
        unique_id = _get(photos[-1], "file_unique_id")
        if unique_id:
            features.append(_digest("photo", unique_id))
    if visual and visual.strip():
        features.append(_digest("visual", visual.strip()))
    return tuple(dict.fromkeys(features))[:_MAX_FEATURES]


def _forget(key, members, member):
    if member not in members:
        return
    del members[member]
    if key[0] == "network":
        remaining = _NETWORK_TENANTS[member] - 1
        if remaining:
            _NETWORK_TENANTS[member] = remaining
        else:
            del _NETWORK_TENANTS[member]


def _withdraw(tenant):
    if tenant not in _NETWORK_TENANTS:
        return
    for key, members in list(_BUCKETS.items()):
        if key[0] == "network":
            _forget(key, members, tenant)
            if not members:
                del _BUCKETS[key]


def _sweep(now):
    global _last_sweep
    if _last_sweep is not None and 0 <= now - _last_sweep < _SWEEP_INTERVAL:
        return
    for key, members in list(_BUCKETS.items()):
        for member, (_, expires) in list(members.items()):
            if expires <= now:
                _forget(key, members, member)
        if not members:
            del _BUCKETS[key]
    _last_sweep = now


def _record(key, member, now, window):
    members = _BUCKETS.get(key)
    if members is None:
        members = OrderedDict()
        _BUCKETS[key] = members
    _BUCKETS.move_to_end(key)
    for old_member, (_, expires) in list(members.items()):
        if expires <= now:
            _forget(key, members, old_member)
    if key[0] == "network" and member not in members:
        _NETWORK_TENANTS[member] = _NETWORK_TENANTS.get(member, 0) + 1
    members[member] = (now, now + window)
    members.move_to_end(member)
    while len(members) > _MAX_MEMBERS:
        _forget(key, members, next(iter(members)))
    while len(_BUCKETS) > _MAX_BUCKETS:
        old_key, old_members = _BUCKETS.popitem(last=False)
        if old_key[0] == "network":
            for old_member in list(old_members):
                _forget(old_key, old_members, old_member)
    return sum(now - window < stamp <= now and expires > now for stamp, expires in members.values())


def observe(
    tenant_id: int, user_id: int, msg, *, visual: str = "", window: int = 600,
    threshold: int = 3, network: bool = False, now: float | None = None,
) -> str:
    """返回 '' / duplicate / network；network 优先，且必须显式开启。

    window 钳制到 60..3600 秒；threshold 钳制到 2..20，仅影响本地去重。
    每个贡献按写入时 window 过期，查询同时受当前 window 限制。使用单调时钟，
    测试可传有限浮点 now（同一测试应采用同一时间轴）。过期项在后续调用惰性清理。
    最多 4096 个特征桶，每桶 20 个成员；压力下 LRU 淘汰只会造成漏判。
    """
    now = time.monotonic() if now is None else float(now)
    if not math.isfinite(now):
        raise ValueError("now must be finite")
    window = max(60, min(3600, int(window)))
    threshold = max(2, min(20, int(threshold)))
    tenant, user = _digest("tenant", tenant_id), _digest("user", user_id)
    features = _fingerprints(msg, visual)
    duplicate = shared = False
    with _LOCK:
        _sweep(now)
        if not network:
            _withdraw(tenant)
        for feature in features:
            duplicate |= _record(("local", tenant, feature), user, now, window) >= threshold
            if network:
                shared |= _record(("network", user, feature), tenant, now, window) >= 3
    return "network" if shared else "duplicate" if duplicate else ""


def clear(tenant_id: int | None = None):
    """清空全部状态，或移除指定租户的本地记录及所有联防贡献。"""
    global _last_sweep
    with _LOCK:
        if tenant_id is None:
            _BUCKETS.clear()
            _NETWORK_TENANTS.clear()
            _last_sweep = None
            return
        tenant = _digest("tenant", tenant_id)
        _withdraw(tenant)
        for key in list(_BUCKETS):
            if key[0] == "local" and key[1] == tenant:
                del _BUCKETS[key]
