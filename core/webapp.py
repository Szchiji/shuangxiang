"""Web admin backend for bot management (Telegram Mini App).

Provides an aiohttp web server that serves a Telegram WebApp-based admin panel,
allowing bot admins to manage their bots via a browser interface instead of
private chat commands.

Authentication uses Telegram's WebApp initData HMAC-SHA256 validation:
https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from urllib.parse import parse_qsl

import aiohttp as _aiohttp
from aiohttp import web

from core import guard_store
from core.database import Database
from modules.auto_reply_module import (
    _FLOOD_MAX_MSGS_DEFAULT,
    _FLOOD_WINDOW_DEFAULT,
    SK_ALPHABET_LATIN,
    SK_ANTIFLOOD,
    SK_BLOCK_VIA_BOT,
    SK_FILTER_AUTO_BAN,
    SK_FLOOD_MAX_MSGS,
    SK_FLOOD_WINDOW,
    clamp_flood_limit,
)
from modules.customize_module import (
    SK_FORCE_SUB,
    SK_FORCE_SUB_MSG,
    SK_FORCE_SUB_ON,
    SK_WELCOME_BTNS,
    SK_WELCOME_MEDIA_ID,
    SK_WELCOME_MEDIA_TYPE,
    SK_WELCOME_TEXT,
    parse_buttons,
)

logger = logging.getLogger("shuangxiang.webapp")

# Directory that contains static assets (index.html, app.js, style.css)
_WEBAPP_DIR = os.path.join(os.path.dirname(__file__), "..", "webapp")

# Maximum age (seconds) of a valid initData auth_date. Rejects replayed tokens.
_INIT_DATA_MAX_AGE = 3600  # 1 hour

# Allowed values for auto-reply match_type.
_VALID_MATCH_TYPES = frozenset({"contains", "ci_contains", "exact", "startswith", "regex"})

_PLATFORM_TOKEN = web.AppKey("platform_token", str)
_PLATFORM_ADMIN_ID = web.AppKey("platform_admin_id", int | None)

# Allowed values for filter-word match_type (subset of auto-reply types).
_VALID_FILTER_MATCH_TYPES = frozenset({"contains", "regex"})

# Allowed values for scheduled-message target_type / msg_type.
_VALID_TARGET_TYPES = frozenset({"group", "channel"})
_VALID_SCHEDULED_MSG_TYPES = frozenset({"text", "photo", "video", "document"})

# Allowed media types for welcome / auto-reply covers (empty = clear / none).
_VALID_MEDIA_TYPES = frozenset({
    "", "photo", "video", "animation", "document", "audio", "voice",
})

# In-memory broadcast job progress (job_id -> status dict). Process-local.
_broadcast_jobs: dict[str, dict] = {}


# ── Telegram initData validation ─────────────────────────────────────────────

def _verify_init_data(init_data: str, bot_token: str) -> dict | None:
    """Validate Telegram WebApp initData. Returns parsed params dict or None."""
    try:
        params = dict(parse_qsl(init_data, keep_blank_values=True))
    except Exception:
        return None
    received_hash = params.pop("hash", None)
    if not received_hash:
        return None
    data_check = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None
    # Reject stale tokens to prevent replay attacks.
    try:
        auth_date = int(params.get("auth_date", "0"))
    except (ValueError, TypeError):
        return None
    if time.time() - auth_date > _INIT_DATA_MAX_AGE:
        return None
    return params


def _extract_tg_user(params: dict) -> dict | None:
    """Extract the Telegram user object from parsed initData params."""
    try:
        return json.loads(params.get("user", "{}")) or None
    except Exception:
        return None


def _clean_text(value, *, max_len: int, allow_empty: bool = True) -> str | None:
    if value is None:
        s = ""
    elif isinstance(value, str):
        s = value.strip()
    else:
        return None
    if not allow_empty and not s:
        return None
    if len(s) > max_len:
        return None
    return s


def _button_rows_to_text(raw) -> str:
    if not raw:
        return ""
    try:
        rows = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    lines = []
    for row in rows or []:
        if not isinstance(row, list):
            continue
        parts = []
        for btn in row:
            if not isinstance(btn, dict):
                continue
            text = _clean_text(btn.get("text", ""), max_len=80, allow_empty=False)
            url = _clean_text(btn.get("url", ""), max_len=500, allow_empty=False)
            if text is None or url is None:
                continue
            parts.append(f"{text} - {url}")
        if parts:
            lines.append(" && ".join(parts))
    return "\n".join(lines)


def _normalize_button_text(raw, *, max_len: int) -> str:
    text = _clean_text(raw, max_len=max_len)
    if text is None:
        raise ValueError("button text invalid")
    if not text:
        return ""
    try:
        rows = parse_buttons(text)
    except Exception as e:
        raise ValueError("buttons invalid") from e
    if not rows:
        raise ValueError("buttons invalid")
    return json.dumps(rows, ensure_ascii=False)


def _normalize_button_payload(raw, *, max_len: int) -> str:
    if raw is None:
        return ""
    if isinstance(raw, list):
        text = _button_rows_to_text(raw)
        if raw and not text:
            raise ValueError("buttons invalid")
        return _normalize_button_text(text, max_len=max_len)
    if not isinstance(raw, str):
        raise ValueError("buttons invalid")
    stripped = raw.strip()
    if not stripped:
        return ""
    try:
        parsed = json.loads(stripped)
    except ValueError:
        pass
    else:
        if not isinstance(parsed, list):
            raise ValueError("buttons invalid")
        return _normalize_button_payload(parsed, max_len=max_len)
    return _normalize_button_text(raw, max_len=max_len)


def _normalize_chat(chat: str):
    chat = (chat or "").strip()
    if not chat:
        return None
    if chat.lstrip("-").isdigit():
        return int(chat)
    return chat if chat.startswith("@") else "@" + chat


def _default_join_url(chat) -> str:
    chat = str(chat or "").strip()
    if chat.startswith("@"):
        return "https://t.me/" + chat[1:]
    return ""


def _normalize_start_at(raw) -> str | None:
    """把前端传入的开始时间（如 datetime-local 的 ``YYYY-MM-DDTHH:MM``）规范化为
    ``YYYY-MM-DD HH:MM:SS``；空值返回 None（表示立即生效）。"""
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("T", " ")
    if len(s) == 16:  # YYYY-MM-DD HH:MM
        s += ":00"
    try:
        from datetime import datetime as _dt
        _dt.strptime(s, "%Y-%m-%d %H:%M:%S")
    except ValueError as e:
        raise ValueError("start_at invalid") from e
    return s


def _force_sub_rows_to_text(raw) -> str:
    if not raw:
        return ""
    try:
        rows = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return ""
    lines = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        title = _clean_text(row.get("title", ""), max_len=80)
        chat = _normalize_chat(str(row.get("chat", "")))
        url = _clean_text(row.get("url", ""), max_len=500, allow_empty=False)
        if title is None or chat is None or url is None:
            continue
        lines.append(f"{title or str(chat)} | {chat} | {url}")
    return "\n".join(lines)


def _normalize_force_sub_text(raw, *, max_len: int) -> str:
    text = _clean_text(raw, max_len=max_len)
    if text is None:
        raise ValueError("force_sub_text invalid")
    if not text:
        return ""
    channels = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) == 1:
            title, chat, url = "", parts[0], ""
        else:
            title, chat = parts[0], parts[1]
            url = parts[2] if len(parts) > 2 else ""
        chat_norm = _normalize_chat(chat)
        if chat_norm is None:
            raise ValueError("force_sub_text invalid")
        title = title or str(chat_norm)
        url = url or _default_join_url(chat_norm)
        if not url.startswith(("http://", "https://", "tg://")):
            raise ValueError("force_sub_text invalid")
        channels.append({"title": title, "chat": str(chat_norm), "url": url})
    return json.dumps(channels, ensure_ascii=False)


# ── Middleware ────────────────────────────────────────────────────────────────

@web.middleware
async def _tenant_middleware(request: web.Request, handler):
    """Parse tenant_id from path for /api/{tenant_id}/** routes (not platform)."""
    if request.path.startswith("/api/") and not request.path.startswith("/api/platform"):
        raw = (request.match_info.get("tenant_id")
               or request.rel_url.query.get("tenant_id", ""))
        try:
            request["tenant_id"] = int(raw)
        except (ValueError, TypeError):
            return web.json_response(
                {"error": "missing or invalid tenant_id"}, status=400)
    return await handler(request)


# ── Auth helper ───────────────────────────────────────────────────────────────

# Role ranks: support < admin < owner
_ROLE_RANK = {"support": 1, "admin": 2, "owner": 3}

# Settings keys for away auto-reply (must match modules.private_chat_module)
SK_AWAY_ON = "away_on"
SK_AWAY_MSG = "away_msg"


def _auth(request: web.Request, *, min_role: str = "support"):
    """Verify initData and return the tenant db row.

    Allows tenant owner or staff with at least *min_role*.
    Sets ``request['auth_user_id']`` and ``request['auth_role']``.
    Raises HTTPForbidden if authentication or authorisation fails.
    """
    db = Database()
    tenant = db.get_tenant(request["tenant_id"])
    if tenant is None:
        raise web.HTTPForbidden(reason="unknown tenant")
    init_data = (request.headers.get("X-Init-Data", "")
                 or request.rel_url.query.get("init_data", ""))
    params = _verify_init_data(init_data, tenant["token"])
    if params is None:
        raise web.HTTPForbidden(reason="invalid init_data")
    user = _extract_tg_user(params)
    if not user or not user.get("id"):
        raise web.HTTPForbidden(reason="invalid user")
    uid = int(user["id"])
    role = db.get_user_role(tenant["id"], uid)
    if role is None:
        raise web.HTTPForbidden(reason="not authorized")
    need = _ROLE_RANK.get(min_role, 99)
    if _ROLE_RANK.get(role, 0) < need:
        raise web.HTTPForbidden(reason="insufficient role")
    request["auth_user_id"] = uid
    request["auth_role"] = role
    return tenant


def _platform_auth(request: web.Request):
    """Auth for /api/platform/* using the platform bot token + super admin id."""
    token = request.app.get(_PLATFORM_TOKEN) or ""
    admin_id = request.app.get(_PLATFORM_ADMIN_ID)
    if not token or not admin_id:
        raise web.HTTPForbidden(reason="platform api disabled")
    init_data = (request.headers.get("X-Init-Data", "")
                 or request.rel_url.query.get("init_data", ""))
    params = _verify_init_data(init_data, token)
    if params is None:
        raise web.HTTPForbidden(reason="invalid init_data")
    user = _extract_tg_user(params)
    if not user or int(user.get("id") or 0) != int(admin_id):
        raise web.HTTPForbidden(reason="not platform admin")
    request["auth_user_id"] = int(user["id"])
    return user


# ── API handlers ──────────────────────────────────────────────────────────────

async def _guard(request: web.Request):
    edit = request.method == 'POST'
    tid = _auth(request, min_role='admin' if edit else 'support')['id']
    db = Database()
    if edit:
        try:
            body = await request.json()
        except (ValueError, TypeError):
            return web.json_response({'error': '无效的 JSON'}, status=400)
        try:
            if not isinstance(body, dict):
                raise ValueError('请求内容必须是对象')
            if request.path.endswith('/user'):
                uid, action = body.get('user_id'), body.get('action')
                guard_store.manage(db, tid, uid, action)
                detail = f'{action}: {uid}'
            else:
                from core.guard_signals import clear
                cfg = guard_store.configure(db, tid, body)
                clear(tid)
                detail = f"{cfg['mode']}, action={cfg['action']}, network={cfg['network']}"
            db.add_audit_log(tid, 'guard', actor_id=request['auth_user_id'], detail=detail)
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
    return web.json_response(guard_store.dashboard(db, tid, request['auth_role'] != 'support'))


async def _get_settings(request: web.Request):
    tenant = _auth(request, min_role="support")
    tid, db = tenant["id"], Database()
    welcome_btns = db.get_setting(tid, SK_WELCOME_BTNS, "") or ""
    force_sub = db.get_setting(tid, SK_FORCE_SUB, "") or ""
    force_sub_channels: list = []
    if force_sub:
        try:
            parsed = json.loads(force_sub)
            if isinstance(parsed, list):
                force_sub_channels = parsed
        except ValueError:
            pass
    manage_group = db.get_manage_group(tid)
    return web.json_response({
        "welcome_text":        db.get_setting(tid, SK_WELCOME_TEXT, "") or "",
        "welcome_btns":        welcome_btns,
        "welcome_btns_text":   _button_rows_to_text(welcome_btns),
        "welcome_media_type":  db.get_setting(tid, SK_WELCOME_MEDIA_TYPE, "") or "",
        "welcome_media_id":    db.get_setting(tid, SK_WELCOME_MEDIA_ID, "") or "",
        "force_sub":           force_sub,
        "force_sub_text":      _force_sub_rows_to_text(force_sub),
        "force_sub_channels":  force_sub_channels,
        "force_sub_msg":       db.get_setting(tid, SK_FORCE_SUB_MSG, "") or "",
        "antiflood":           db.get_bool_setting(tid, SK_ANTIFLOOD, True),
        "alphabet_latin":      db.get_bool_setting(tid, SK_ALPHABET_LATIN, False),
        "filter_auto_ban":     db.get_bool_setting(tid, SK_FILTER_AUTO_BAN, False),
        "block_via_bot":       db.get_bool_setting(tid, SK_BLOCK_VIA_BOT, False),
        "flood_max_msgs":      db.get_int_setting(tid, SK_FLOOD_MAX_MSGS, _FLOOD_MAX_MSGS_DEFAULT),
        "flood_window":        db.get_int_setting(tid, SK_FLOOD_WINDOW, int(_FLOOD_WINDOW_DEFAULT)),
        "force_sub_on":        db.get_bool_setting(tid, SK_FORCE_SUB_ON, False),
        "away_on":             db.get_bool_setting(tid, SK_AWAY_ON, False),
        "away_msg":            db.get_setting(tid, SK_AWAY_MSG, "") or "",
        "manage_group":        manage_group,
        "topics_enabled":      manage_group is not None,
        "bot_username":        tenant["bot_username"] or "",
        "bot_name":            tenant["bot_name"] or "",
        "auth_role":           request.get("auth_role", "owner"),
        "auth_user_id":        request.get("auth_user_id"),
    })


async def _post_settings(request: web.Request):
    tenant = _auth(request, min_role="admin")
    tid, db = tenant["id"], Database()
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "settings must be an object"}, status=400)
    updates = {}
    if SK_WELCOME_TEXT in body:
        welcome_text = _clean_text(body[SK_WELCOME_TEXT], max_len=4000)
        if welcome_text is None:
            return web.json_response({"error": "welcome_text invalid"}, status=400)
        updates[SK_WELCOME_TEXT] = welcome_text
    if SK_WELCOME_MEDIA_TYPE in body or SK_WELCOME_MEDIA_ID in body:
        media_type = _clean_text(
            body.get(SK_WELCOME_MEDIA_TYPE,
                     db.get_setting(tid, SK_WELCOME_MEDIA_TYPE, "") or ""),
            max_len=32)
        media_id = _clean_text(
            body.get(SK_WELCOME_MEDIA_ID,
                     db.get_setting(tid, SK_WELCOME_MEDIA_ID, "") or ""),
            max_len=500)
        if media_type is None or media_id is None:
            return web.json_response({"error": "welcome media invalid"}, status=400)
        if media_type not in _VALID_MEDIA_TYPES:
            return web.json_response(
                {"error": f"welcome_media_type must be one of "
                          f"{sorted(t for t in _VALID_MEDIA_TYPES if t)} or empty"},
                status=400)
        if media_id and not media_type:
            return web.json_response(
                {"error": "welcome_media_type required when media_id is set"},
                status=400)
        if media_type and not media_id:
            return web.json_response(
                {"error": "welcome_media_id required when media_type is set"},
                status=400)
        updates[SK_WELCOME_MEDIA_TYPE] = media_type
        updates[SK_WELCOME_MEDIA_ID] = media_id
    if "welcome_btns_text" in body:
        try:
            buttons_json = _normalize_button_text(body["welcome_btns_text"], max_len=2000)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        updates[SK_WELCOME_BTNS] = buttons_json
    elif SK_WELCOME_BTNS in body:
        try:
            buttons_json = _normalize_button_payload(body[SK_WELCOME_BTNS], max_len=2000)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        updates[SK_WELCOME_BTNS] = buttons_json
    if "force_sub_text" in body:
        try:
            force_sub_json = _normalize_force_sub_text(body["force_sub_text"], max_len=5000)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        updates[SK_FORCE_SUB] = force_sub_json
    if SK_FORCE_SUB_MSG in body:
        fsub_msg = _clean_text(body[SK_FORCE_SUB_MSG], max_len=500)
        if fsub_msg is None:
            return web.json_response({"error": "force_sub_msg invalid (max 500 chars)"}, status=400)
        updates[SK_FORCE_SUB_MSG] = fsub_msg
    for key in (SK_ANTIFLOOD, SK_ALPHABET_LATIN, SK_FORCE_SUB_ON,
                SK_FILTER_AUTO_BAN, SK_BLOCK_VIA_BOT, SK_AWAY_ON):
        if key in body:
            updates[key] = "1" if body[key] else "0"
    if SK_AWAY_MSG in body:
        away_msg = _clean_text(body[SK_AWAY_MSG], max_len=1000)
        if away_msg is None:
            return web.json_response({"error": "away_msg invalid"}, status=400)
        updates[SK_AWAY_MSG] = away_msg
    if SK_FLOOD_MAX_MSGS in body or SK_FLOOD_WINDOW in body:
        try:
            raw_n = int(body.get(
                SK_FLOOD_MAX_MSGS,
                db.get_int_setting(tid, SK_FLOOD_MAX_MSGS, _FLOOD_MAX_MSGS_DEFAULT)))
            raw_w = int(body.get(
                SK_FLOOD_WINDOW,
                db.get_int_setting(tid, SK_FLOOD_WINDOW, int(_FLOOD_WINDOW_DEFAULT))))
        except (TypeError, ValueError):
            return web.json_response({"error": "flood limit must be integers"}, status=400)
        n, w = clamp_flood_limit(raw_n, raw_w)
        updates[SK_FLOOD_MAX_MSGS] = n
        updates[SK_FLOOD_WINDOW] = w
    db.set_settings(tid, updates)
    return web.json_response({"ok": True})


async def _get_stats(request: web.Request):
    tenant = _auth(request)
    return web.json_response(Database().get_tenant_user_count(tenant["id"]))


async def _get_auto_replies(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_auto_replies(tenant["id"])
    return web.json_response([
        {
            **dict(r),
            "buttons_text": _button_rows_to_text(r["buttons"] or ""),
        }
        for r in rows
    ])


def _parse_auto_reply_body(body: dict) -> dict:
    """Validate auto-reply payload. Raises ValueError on invalid input."""
    keyword = _clean_text(body.get("keyword", ""), max_len=200, allow_empty=False)
    reply = _clean_text(body.get("reply", ""), max_len=4000, allow_empty=False)
    if keyword is None or reply is None:
        raise ValueError("keyword (max 200) and reply (max 4000) required")
    match_type = str(body.get("match_type", "contains"))
    if match_type not in _VALID_MATCH_TYPES:
        raise ValueError(f"match_type must be one of {sorted(_VALID_MATCH_TYPES)}")
    if match_type == "regex":
        try:
            re.compile(keyword)
        except re.error as e:
            raise ValueError(f"invalid regex: {e}") from e
    buttons_json = _normalize_button_text(body.get("buttons_text", ""), max_len=2000)
    stop = 1 if body.get("stop") else 0
    media_type = _clean_text(body.get("media_type", ""), max_len=32)
    media_id = _clean_text(body.get("media_id", ""), max_len=500)
    if media_type is None or media_id is None:
        raise ValueError("media invalid")
    if media_type not in _VALID_MEDIA_TYPES:
        raise ValueError(
            f"media_type must be one of {sorted(t for t in _VALID_MEDIA_TYPES if t)} or empty")
    if media_id and not media_type:
        raise ValueError("media_type required when media_id is set")
    if media_type and not media_id:
        raise ValueError("media_id required when media_type is set")
    return {
        "keyword": keyword,
        "reply": reply,
        "match_type": match_type,
        "stop": stop,
        "buttons": buttons_json,
        "media_type": media_type,
        "media_id": media_id,
    }


async def _post_auto_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        fields = _parse_auto_reply_body(body if isinstance(body, dict) else {})
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    rid = Database().add_auto_reply(tenant["id"], **fields)
    return web.json_response({"id": rid})


async def _put_auto_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        rid = int(request.match_info["rid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        fields = _parse_auto_reply_body(body if isinstance(body, dict) else {})
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    Database().update_auto_reply(tenant["id"], rid, **fields)
    return web.json_response({"ok": True})


async def _delete_auto_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        rid = int(request.match_info["rid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    Database().delete_auto_reply(tenant["id"], rid)
    return web.json_response({"ok": True})


# ── 过滤词 ────────────────────────────────────────────────────────────────────

def _parse_filter_keyword(body: dict) -> tuple[str, str]:
    """Validate filter keyword payload. Returns (keyword, match_type).

    Raises ValueError with a user-facing message on invalid input.
    """
    keyword = _clean_text(body.get("keyword", ""), max_len=200, allow_empty=False)
    if keyword is None:
        raise ValueError("keyword required (max 200 chars)")
    match_type = str(body.get("match_type", "contains") or "contains").strip().lower()
    if match_type not in _VALID_FILTER_MATCH_TYPES:
        raise ValueError(
            f"match_type must be one of {sorted(_VALID_FILTER_MATCH_TYPES)}")
    if match_type == "regex":
        try:
            re.compile(keyword)
        except re.error as e:
            raise ValueError(f"invalid regex: {e}") from e
    return keyword, match_type


async def _get_filters(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_filters(tenant["id"])
    return web.json_response([dict(r) for r in rows])


async def _post_filter(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "invalid JSON object"}, status=400)
    try:
        keyword, match_type = _parse_filter_keyword(body)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    try:
        fid = Database().add_filter(tenant["id"], keyword, match_type)
    except Exception:
        logger.exception("添加过滤词失败 tenant=%s", tenant["id"])
        return web.json_response({"error": "failed to save filter"}, status=500)
    if not fid:
        return web.json_response({"error": "failed to save filter"}, status=500)
    return web.json_response({"ok": True, "id": fid, "keyword": keyword, "match_type": match_type})


async def _put_filter(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        fid = int(request.match_info["fid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "invalid JSON object"}, status=400)
    try:
        keyword, match_type = _parse_filter_keyword(body)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    db = Database()
    if db.get_filter(tenant["id"], fid) is None:
        return web.json_response({"error": "filter not found"}, status=404)
    try:
        ok = db.update_filter(tenant["id"], fid, keyword, match_type)
    except Exception:
        logger.exception("更新过滤词失败 tenant=%s fid=%s", tenant["id"], fid)
        return web.json_response({"error": "failed to update filter"}, status=500)
    if not ok:
        return web.json_response({"error": "filter not found"}, status=404)
    return web.json_response({
        "ok": True, "id": fid, "keyword": keyword, "match_type": match_type,
    })


async def _delete_filter(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        fid = int(request.match_info["fid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    if not Database().delete_filter(tenant["id"], fid):
        return web.json_response({"error": "filter not found"}, status=404)
    return web.json_response({"ok": True})


# ── 定时消息 ──────────────────────────────────────────────────────────────────

def _scheduled_message_to_json(r) -> dict:
    return {
        **dict(r),
        "buttons_text": _button_rows_to_text(r["buttons"] or ""),
    }


def _parse_scheduled_message_body(body: dict):
    """校验并规范化定时消息表单，返回 kwargs 供 add/update_scheduled_message 使用。

    校验失败抛出 ``ValueError``。
    """
    if not isinstance(body, dict):
        raise ValueError("JSON object required")
    target_type = str(body.get("target_type", "group"))
    if target_type not in _VALID_TARGET_TYPES:
        raise ValueError(f"target_type must be one of {sorted(_VALID_TARGET_TYPES)}")
    target_chat_id = _normalize_chat(str(body.get("target_chat_id", "")))
    if target_chat_id is None:
        raise ValueError("target_chat_id required")
    target_name = _clean_text(body.get("target_name", ""), max_len=200)
    if target_name is None:
        raise ValueError("target_name invalid (max 200 chars)")

    msg_type = str(body.get("msg_type", "text"))
    if msg_type not in _VALID_SCHEDULED_MSG_TYPES:
        raise ValueError(f"msg_type must be one of {sorted(_VALID_SCHEDULED_MSG_TYPES)}")
    content = _clean_text(body.get("content", ""), max_len=4000)
    media_id = _clean_text(body.get("media_id", ""), max_len=500)
    if content is None or media_id is None:
        raise ValueError("content or media_id invalid")
    if msg_type == "text" and not content:
        raise ValueError("content required for text messages")
    if msg_type in ("photo", "video", "document") and not media_id:
        raise ValueError("media_id required for photo/video/document messages")

    remark = _clean_text(body.get("remark", ""), max_len=200)
    if remark is None:
        raise ValueError("remark invalid (max 200 chars)")
    if "buttons_text" in body:
        buttons_json = _normalize_button_text(body["buttons_text"], max_len=2000)
    else:
        # Older exports store the keyboard as serialized JSON instead of text.
        buttons_json = _normalize_button_payload(body.get("buttons", ""), max_len=2000)

    try:
        interval_minutes = int(body.get("interval_minutes", 60))
        from datetime import datetime, timedelta, timezone
        datetime.now(timezone.utc) + timedelta(minutes=interval_minutes)
    except OverflowError:
        raise ValueError("interval_minutes out of range") from None
    except (TypeError, ValueError):
        raise ValueError("interval_minutes must be an integer") from None
    if interval_minutes < 1:
        raise ValueError("interval_minutes must be >= 1")

    repeat = 1 if body.get("repeat", True) else 0
    delete_previous = 1 if body.get("delete_previous", False) else 0
    start_at = _normalize_start_at(body.get("start_at"))
    next_run_at = start_at  # 留空表示立即生效（下次轮询即发送）

    return {
        "target_type":      target_type,
        "target_chat_id":   target_chat_id,
        "target_name":      target_name,
        "msg_type":         msg_type,
        "content":          content,
        "media_id":         media_id,
        "buttons":          buttons_json,
        "remark":           remark,
        "interval_minutes": interval_minutes,
        "repeat":           repeat,
        "delete_previous":  delete_previous,
        "start_at":         start_at,
        "next_run_at":      next_run_at,
    }


async def _get_scheduled_messages(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_scheduled_messages(tenant["id"])
    return web.json_response([_scheduled_message_to_json(r) for r in rows])


async def _post_scheduled_message(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        fields = _parse_scheduled_message_body(body)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    sid = Database().add_scheduled_message(tenant["id"], **fields)
    return web.json_response({"id": sid})


async def _put_scheduled_message(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        sid = int(request.match_info["sid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    existing = Database().get_scheduled_message(tenant["id"], sid)
    if existing is None:
        return web.json_response({"error": "not found"}, status=404)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    try:
        fields = _parse_scheduled_message_body(body)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    # Saving content/remarks must not make a running schedule immediately due.
    if fields["start_at"] == existing["start_at"]:
        fields["next_run_at"] = existing["next_run_at"]
    Database().update_scheduled_message(tenant["id"], sid, **fields)
    return web.json_response({"ok": True})


async def _delete_scheduled_message(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        sid = int(request.match_info["sid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    Database().delete_scheduled_message(tenant["id"], sid)
    return web.json_response({"ok": True})


async def _post_scheduled_messages_bulk_delete(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    ids = body.get("ids", [])
    if not isinstance(ids, list):
        return web.json_response({"error": "ids must be a list"}, status=400)
    try:
        ids = [int(i) for i in ids]
    except (TypeError, ValueError):
        return web.json_response({"error": "ids must be integers"}, status=400)
    deleted = Database().delete_scheduled_messages(tenant["id"], ids)
    return web.json_response({"ok": True, "deleted": deleted})


async def _post_scheduled_message_toggle(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        sid = int(request.match_info["sid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    if Database().get_scheduled_message(tenant["id"], sid) is None:
        return web.json_response({"error": "not found"}, status=404)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    Database().set_scheduled_message_enabled(
        tenant["id"], sid, bool(body.get("enabled", True)))
    return web.json_response({"ok": True})


async def _get_scheduled_messages_export(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_scheduled_messages(tenant["id"])
    items = []
    for r in rows:
        d = dict(r)
        d.pop("id", None)
        d.pop("tenant_id", None)
        d.pop("last_message_id", None)
        d.pop("last_sent_at", None)
        d.pop("next_run_at", None)
        d.pop("created_at", None)
        items.append(d)
    return web.json_response(
        {"items": items},
        headers={"Content-Disposition":
                 'attachment; filename="scheduled_messages.json"'})


async def _post_scheduled_messages_import(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    items = body.get("items") if isinstance(body, dict) else body
    if not isinstance(items, list):
        return web.json_response({"error": "items must be a list"}, status=400)
    db = Database()
    imported = 0
    errors = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"#{idx}: invalid item")
            continue
        try:
            fields = _parse_scheduled_message_body(item)
            enabled = item.get("enabled", True)
            if not isinstance(enabled, (bool, int)) or enabled not in (0, 1):
                raise ValueError("enabled must be a boolean or 0/1")
        except ValueError as e:
            errors.append(f"#{idx}: {e}")
            continue
        db.add_scheduled_message(tenant["id"], **fields, enabled=int(enabled))
        imported += 1
    return web.json_response({"ok": True, "imported": imported, "errors": errors})


def _user_row_json(r) -> dict:
    keys = r.keys() if hasattr(r, "keys") else ()
    def _get(name, default=None):
        return r[name] if name in keys else default
    return {
        "user_id":   r["user_id"],
        "username":  r["username"] or "",
        "full_name": r["full_name"] or "",
        "is_banned": bool(r["is_banned"]) if "is_banned" in keys else False,
        "joined_at": _get("joined_at"),
        "last_seen": _get("last_seen"),
        "notes": _get("notes") or "",
        "tags": _get("tags") or "",
        "session_status": _get("session_status") or "open",
        "ban_reason": _get("ban_reason") or "",
        "assigned_to": _get("assigned_to"),
    }


async def _get_banned(request: web.Request):
    tenant = _auth(request, min_role="support")
    rows = Database().get_banned_tenant_users(tenant["id"], limit=200)
    return web.json_response([_user_row_json(r) for r in rows])


async def _get_users(request: web.Request):
    """Search / list recent tenant users (for ban helpers & ops)."""
    tenant = _auth(request, min_role="support")
    q = request.rel_url.query.get("q", "")
    try:
        limit = int(request.rel_url.query.get("limit", "50"))
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(request.rel_url.query.get("offset", "0"))
    except (TypeError, ValueError):
        offset = 0
    only_active = request.rel_url.query.get("only_active", "").lower() in (
        "1", "true", "yes")
    session_status = (request.rel_url.query.get("session_status") or "").strip() or None
    db = Database()
    rows = db.search_tenant_users(
        tenant["id"], q, limit=limit, offset=offset,
        only_active=only_active, session_status=session_status)
    total = db.count_tenant_users(
        tenant["id"], q, only_active=only_active, session_status=session_status)
    limit = max(1, min(limit, 200))
    offset = max(0, offset)
    return web.json_response({
        "items": [_user_row_json(r) for r in rows],
        "total": total,
        "limit": limit,
        "offset": offset,
    })


async def _get_user_detail(request: web.Request):
    tenant = _auth(request, min_role="support")
    try:
        uid = int(request.match_info["uid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid uid"}, status=400)
    row = Database().get_tenant_user(tenant["id"], uid)
    if row is None:
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response(_user_row_json(row))


async def _patch_user(request: web.Request):
    tenant = _auth(request, min_role="support")
    try:
        uid = int(request.match_info["uid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid uid"}, status=400)
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    kwargs = {}
    for key in ("notes", "tags", "session_status", "ban_reason"):
        if key in body:
            kwargs[key] = body[key]
    if "assigned_to" in body:
        kwargs["assigned_to"] = body["assigned_to"]
    if not kwargs:
        return web.json_response({"error": "no fields"}, status=400)
    db = Database()
    try:
        db.update_tenant_user_profile(tenant["id"], uid, **kwargs)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    db.add_audit_log(
        tenant["id"], "user_update",
        actor_id=request.get("auth_user_id"),
        detail=f"uid={uid} fields={','.join(kwargs)}")
    row = db.get_tenant_user(tenant["id"], uid)
    return web.json_response({"ok": True, "user": _user_row_json(row) if row else None})


async def _post_ban(request: web.Request):
    tenant = _auth(request, min_role="support")
    try:
        uid = int(request.match_info["uid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid uid"}, status=400)
    if uid <= 0:
        return web.json_response({"error": "invalid uid"}, status=400)
    reason = ""
    try:
        body = await request.json()
        if isinstance(body, dict):
            reason = _clean_text(body.get("reason", ""), max_len=200) or ""
    except Exception:
        pass
    db = Database()
    db.ban_user(tenant["id"], uid, reason=reason)
    db.add_audit_log(
        tenant["id"], "ban",
        actor_id=request.get("auth_user_id"),
        detail=f"uid={uid} reason={reason}")
    return web.json_response({"ok": True, "user_id": uid, "is_banned": True})


async def _get_intercept_logs(request: web.Request):
    tenant = _auth(request)
    reason = (request.rel_url.query.get("reason") or "").strip() or None
    try:
        limit = int(request.rel_url.query.get("limit", "100"))
    except (TypeError, ValueError):
        limit = 100
    try:
        offset = int(request.rel_url.query.get("offset", "0"))
    except (TypeError, ValueError):
        offset = 0
    db = Database()
    rows = db.get_intercept_logs(
        tenant["id"], limit=limit, offset=offset, reason=reason)
    total = db.count_intercept_logs(tenant["id"], reason=reason)
    return web.json_response({
        "items": [dict(r) for r in rows],
        "total": total,
        "limit": max(1, min(limit, 500)),
        "offset": max(0, offset),
        "reason": reason,
    })


async def _do_broadcast(
    job_id: str,
    user_ids: list, token: str, text: str, *,
    photo: str | None = None,
    reply_markup: dict | None = None,
    silent: bool = False,
) -> None:
    """Send message to all user_ids concurrently (max 20 at a time) using the Bot API.

    When *photo* is provided a photo message is sent (caption = text).
    *reply_markup* adds inline keyboard buttons.
    *silent* disables sound/vibration notifications.
    Progress is written into ``_broadcast_jobs[job_id]``.
    """
    job = _broadcast_jobs.get(job_id)
    if job is not None:
        job["status"] = "running"
        job["started_at"] = time.time()

    if photo:
        api_method = "sendPhoto"
        base_payload: dict = {"photo": photo, "parse_mode": "HTML"}
        if text:
            base_payload["caption"] = text
    else:
        api_method = "sendMessage"
        base_payload = {"text": text, "parse_mode": "HTML"}

    if reply_markup:
        base_payload["reply_markup"] = reply_markup
    if silent:
        base_payload["disable_notification"] = True

    api_url = f"https://api.telegram.org/bot{token}/{api_method}"
    success = 0
    failed = 0
    done = 0
    recipients = iter(user_ids)
    status = "done"
    error = None

    async def _worker(session):
        nonlocal success, failed, done
        for uid in recipients:
            ok = False
            try:
                async with session.post(
                    api_url,
                    json={**base_payload, "chat_id": uid},
                    timeout=_aiohttp.ClientTimeout(total=10),
                ) as resp:
                    data = await resp.json()
                    ok = isinstance(data, dict) and data.get("ok") is True
            except Exception:
                ok = False
            # No await between counter updates: these are atomic on the event loop.
            done += 1
            if ok:
                success += 1
            else:
                failed += 1
            if job is not None:
                job["done"] = done
                job["success"] = success
                job["failed"] = failed

    try:
        if user_ids:
            async with _aiohttp.ClientSession() as session:
                # Bound tasks as well as requests; do not enqueue one task per user.
                workers = [asyncio.create_task(_worker(session))
                           for _ in range(min(20, len(user_ids)))]
                try:
                    await asyncio.gather(*workers)
                finally:
                    for worker in workers:
                        if not worker.done():
                            worker.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
    except asyncio.CancelledError:
        status = "cancelled"
        error = "broadcast cancelled"
        raise
    except Exception:
        status = "failed"
        error = "broadcast failed"
        # Do not log HTTP exception details, which may contain the bot token.
        logger.error("Web broadcast job failed: %s", job_id)
    finally:
        if job is not None:
            job["status"] = status
            if error:
                job["error"] = error
            job["done"] = done
            job["success"] = success
            job["failed"] = failed
            job["finished_at"] = time.time()


async def _post_broadcast(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"error": "JSON object required"}, status=400)
    text = _clean_text(body.get("text", ""), max_len=4096)
    if text is None:
        return web.json_response({"error": "text too long (max 4096 chars)"}, status=400)
    # photo accepts a public http(s) URL or a Telegram file_id.
    photo = _clean_text(body.get("photo", ""), max_len=500)
    if photo is None:
        return web.json_response({"error": "photo url/file_id too long"}, status=400)
    if photo and len(text) > 1024:
        return web.json_response({"error": "photo caption too long (max 1024 chars)"}, status=400)
    if not text and not photo:
        return web.json_response({"error": "text or photo required"}, status=400)
    silent = bool(body.get("silent", False))
    # Parse optional inline keyboard
    reply_markup: dict | None = None
    buttons_raw = body.get("buttons", "")
    if buttons_raw:
        try:
            buttons_json = _normalize_button_text(buttons_raw, max_len=2000)
        except ValueError as e:
            return web.json_response({"error": str(e)}, status=400)
        if buttons_json:
            try:
                rows = json.loads(buttons_json)
                inline_keyboard = [
                    [{"text": btn["text"], "url": btn["url"]} for btn in row]
                    for row in rows
                ]
            except (KeyError, TypeError, ValueError):
                return web.json_response({"error": "buttons invalid"}, status=400)
            reply_markup = {"inline_keyboard": inline_keyboard}
    user_ids = Database().get_tenant_user_ids(tenant["id"], only_active=True)
    import uuid
    job_id = uuid.uuid4().hex
    _broadcast_jobs[job_id] = {
        "id": job_id,
        "tenant_id": tenant["id"],
        "status": "queued",
        "total": len(user_ids),
        "done": 0,
        "success": 0,
        "failed": 0,
        "created_at": time.time(),
    }
    # Bound memory: drop oldest finished jobs beyond a soft limit.
    if len(_broadcast_jobs) > 100:
        finished = sorted(
            (j for j in _broadcast_jobs.values()
             if j.get("status") in {"done", "failed", "cancelled"}),
            key=lambda j: j.get("finished_at") or j.get("created_at") or 0,
        )
        for old in finished[: max(0, len(_broadcast_jobs) - 80)]:
            _broadcast_jobs.pop(old["id"], None)
    job = _broadcast_jobs[job_id]

    def _finished(task):
        job.pop("_task", None)
        if task.cancelled():
            job.update(status="cancelled", error="broadcast cancelled", finished_at=time.time())
        elif task.exception() is not None:
            job.update(status="failed", error="broadcast failed", finished_at=time.time())

    task = asyncio.create_task(_do_broadcast(
        job_id, user_ids, tenant["token"], text,
        photo=photo or None,
        reply_markup=reply_markup,
        silent=silent,
    ))
    job["_task"] = task  # Keep a strong reference until completion.
    task.add_done_callback(_finished)
    return web.json_response({
        "ok": True,
        "queued": len(user_ids),
        "job_id": job_id,
    }, status=202)


async def _get_broadcast_job(request: web.Request):
    tenant = _auth(request)
    job_id = request.match_info.get("job_id", "")
    job = _broadcast_jobs.get(job_id)
    if job is None or job.get("tenant_id") != tenant["id"]:
        return web.json_response({"error": "job not found"}, status=404)
    return web.json_response({
        "id": job["id"],
        "status": job.get("status", "unknown"),
        "total": job.get("total", 0),
        "done": job.get("done", 0),
        "success": job.get("success", 0),
        "failed": job.get("failed", 0),
        **({"error": job["error"]} if job.get("error") else {}),
    })


async def _get_broadcast_estimate(request: web.Request):
    """Return how many active users a broadcast would reach."""
    tenant = _auth(request)
    user_ids = Database().get_tenant_user_ids(tenant["id"], only_active=True)
    return web.json_response({"active_users": len(user_ids)})


async def _post_unban(request: web.Request):
    tenant = _auth(request, min_role="support")
    try:
        uid = int(request.match_info["uid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid uid"}, status=400)
    db = Database()
    db.unban_user(tenant["id"], uid)
    db.add_audit_log(
        tenant["id"], "unban",
        actor_id=request.get("auth_user_id"), detail=f"uid={uid}")
    return web.json_response({"ok": True})


# ── Quick replies ─────────────────────────────────────────────────────────────

def _parse_quick_reply_body(body: dict) -> dict:
    title = _clean_text(body.get("title", ""), max_len=80, allow_empty=False)
    content = _clean_text(body.get("content", ""), max_len=4000, allow_empty=False)
    if title is None or content is None:
        raise ValueError("title and content required")
    try:
        sort_order = int(body.get("sort_order", 0) or 0)
    except (TypeError, ValueError) as e:
        raise ValueError("sort_order must be int") from e
    return {"title": title, "content": content, "sort_order": sort_order}


async def _get_quick_replies(request: web.Request):
    tenant = _auth(request, min_role="support")
    rows = Database().get_quick_replies(tenant["id"])
    return web.json_response([
        {
            "id": r["id"],
            "title": r["title"],
            "content": r["content"],
            "sort_order": r["sort_order"] or 0,
        }
        for r in rows
    ])


async def _post_quick_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
        fields = _parse_quick_reply_body(body)
    except Exception as e:
        return web.json_response({"error": str(e) or "invalid"}, status=400)
    qid = Database().add_quick_reply(tenant["id"], **fields)
    return web.json_response({"ok": True, "id": qid}, status=201)


async def _put_quick_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        qid = int(request.match_info["qid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    try:
        body = await request.json()
        fields = _parse_quick_reply_body(body)
    except Exception as e:
        return web.json_response({"error": str(e) or "invalid"}, status=400)
    if not Database().update_quick_reply(tenant["id"], qid, **fields):
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response({"ok": True})


async def _delete_quick_reply(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        qid = int(request.match_info["qid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid id"}, status=400)
    if not Database().delete_quick_reply(tenant["id"], qid):
        return web.json_response({"error": "not found"}, status=404)
    return web.json_response({"ok": True})


# ── Staff ─────────────────────────────────────────────────────────────────────

async def _get_staff(request: web.Request):
    tenant = _auth(request, min_role="admin")
    return web.json_response({"items": Database().list_staff(tenant["id"])})


async def _post_staff(request: web.Request):
    tenant = _auth(request, min_role="owner")
    try:
        body = await request.json()
        uid = int(body.get("user_id"))
        role = (body.get("role") or "support").strip()
        username = _clean_text(body.get("username", ""), max_len=64) or ""
        full_name = _clean_text(body.get("full_name", ""), max_len=120) or ""
    except Exception:
        return web.json_response({"error": "invalid body"}, status=400)
    if uid <= 0:
        return web.json_response({"error": "invalid user_id"}, status=400)
    db = Database()
    existing = next((s for s in db.list_staff(tenant["id"]) if s["user_id"] == uid), None)
    if existing:
        if "username" not in body:
            username = existing["username"]
        if "full_name" not in body:
            full_name = existing["full_name"]
    try:
        db.upsert_staff(tenant["id"], uid, role=role,
                        username=username, full_name=full_name)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=400)
    db.add_audit_log(
        tenant["id"], "staff_add",
        actor_id=request.get("auth_user_id"),
        detail=f"uid={uid} role={role}")
    return web.json_response({"ok": True})


async def _delete_staff(request: web.Request):
    tenant = _auth(request, min_role="owner")
    try:
        uid = int(request.match_info["uid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid uid"}, status=400)
    db = Database()
    if not db.remove_staff(tenant["id"], uid):
        return web.json_response({"error": "not found"}, status=404)
    db.add_audit_log(
        tenant["id"], "staff_remove",
        actor_id=request.get("auth_user_id"), detail=f"uid={uid}")
    return web.json_response({"ok": True})


async def _get_audit_logs(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        limit = int(request.rel_url.query.get("limit", "50"))
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(request.rel_url.query.get("offset", "0"))
    except (TypeError, ValueError):
        offset = 0
    rows, total = Database().get_audit_logs(tenant["id"], limit=limit, offset=offset)
    return web.json_response({
        "items": [dict(r) for r in rows],
        "total": total,
        "limit": max(1, min(limit, 200)),
        "offset": max(0, offset),
    })


# ── Platform ops ──────────────────────────────────────────────────────────────

async def _platform_get_stats(request: web.Request):
    _platform_auth(request)
    return web.json_response(Database().platform_stats())


async def _platform_list_tenants(request: web.Request):
    _platform_auth(request)
    try:
        limit = int(request.rel_url.query.get("limit", "100"))
    except (TypeError, ValueError):
        limit = 100
    try:
        offset = int(request.rel_url.query.get("offset", "0"))
    except (TypeError, ValueError):
        offset = 0
    rows, total = Database().list_platform_tenants(limit=limit, offset=offset)
    items = []
    for r in rows:
        items.append({
            "id": r["id"],
            "bot_id": r["bot_id"],
            "bot_username": r["bot_username"] or "",
            "bot_name": r["bot_name"] or "",
            "owner_user_id": r["owner_user_id"],
            "is_active": bool(r["is_active"]),
            "created_at": r["created_at"],
            "last_error": r["last_error"] or "",
            "last_health_at": r["last_health_at"],
            "user_count": r["user_count"] or 0,
            "active_today": r["active_today"] or 0,
            "healthy": not bool(r["last_error"]),
        })
    return web.json_response({
        "items": items,
        "total": total,
        "limit": max(1, min(limit, 500)),
        "offset": max(0, offset),
    })


async def _platform_deactivate_tenant(request: web.Request):
    _platform_auth(request)
    try:
        tid = int(request.match_info["tid"])
    except (ValueError, KeyError):
        return web.json_response({"error": "invalid tid"}, status=400)
    db = Database()
    tenant = db.get_tenant(tid)
    if tenant is None:
        return web.json_response({"error": "not found"}, status=404)
    db.deactivate_tenant(tid)
    db.set_tenant_health(tid, last_error="deactivated by platform admin")
    db.add_audit_log(
        tid, "platform_deactivate",
        actor_id=request.get("auth_user_id"), detail="via platform api")
    return web.json_response({"ok": True, "id": tid, "is_active": False})


async def _get_filters_export(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_filters(tenant["id"])
    items = [{"keyword": r["keyword"], "match_type": r["match_type"] or "contains"}
             for r in rows]
    return web.json_response(
        {"items": items},
        headers={"Content-Disposition": 'attachment; filename="filters.json"'})


async def _post_filters_import(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    items = body.get("items") if isinstance(body, dict) else body
    if not isinstance(items, list):
        return web.json_response({"error": "items must be a list"}, status=400)
    db = Database()
    imported = 0
    errors = []
    for idx, item in enumerate(items):
        if isinstance(item, str):
            item = {"keyword": item, "match_type": "contains"}
        if not isinstance(item, dict):
            errors.append(f"#{idx}: invalid item")
            continue
        try:
            keyword, match_type = _parse_filter_keyword(item)
        except ValueError as e:
            errors.append(f"#{idx}: {e}")
            continue
        try:
            db.add_filter(tenant["id"], keyword, match_type)
            imported += 1
        except Exception:
            errors.append(f"#{idx}: failed to save")
    return web.json_response({"ok": True, "imported": imported, "errors": errors})


async def _get_auto_replies_export(request: web.Request):
    tenant = _auth(request)
    rows = Database().get_auto_replies(tenant["id"])
    items = []
    for r in rows:
        items.append({
            "keyword": r["keyword"],
            "reply": r["reply"],
            "match_type": r["match_type"] or "contains",
            "stop": bool(r["stop"]),
            "buttons_text": _button_rows_to_text(r["buttons"] or ""),
            "media_type": r["media_type"] or "",
            "media_id": r["media_id"] or "",
        })
    return web.json_response(
        {"items": items},
        headers={"Content-Disposition": 'attachment; filename="auto_replies.json"'})


async def _post_auto_replies_import(request: web.Request):
    tenant = _auth(request, min_role="admin")
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "invalid JSON"}, status=400)
    items = body.get("items") if isinstance(body, dict) else body
    if not isinstance(items, list):
        return web.json_response({"error": "items must be a list"}, status=400)
    db = Database()
    imported = 0
    errors = []
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"#{idx}: invalid item")
            continue
        try:
            fields = _parse_auto_reply_body(item)
        except ValueError as e:
            errors.append(f"#{idx}: {e}")
            continue
        db.add_auto_reply(tenant["id"], **fields)
        imported += 1
    return web.json_response({"ok": True, "imported": imported, "errors": errors})


# ── Static files ──────────────────────────────────────────────────────────────

async def _serve_index(_request: web.Request):
    path = os.path.join(_WEBAPP_DIR, "index.html")
    if not os.path.exists(path):
        raise web.HTTPNotFound()
    with open(path, encoding="utf-8") as f:
        body = f.read()
    # Mini App webviews cache aggressively; never cache the shell HTML so
    # ?v= cache-bust on JS/CSS always takes effect after deploy.
    return web.Response(
        text=body,
        content_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@web.middleware
async def _static_no_cache_middleware(request: web.Request, handler):
    """Discourage long-lived caching of /static assets in Telegram WebView."""
    resp = await handler(request)
    if request.path.startswith("/static/"):
        # Short private cache + must-revalidate so versioned URLs refresh quickly
        # without fully disabling browser cache for bandwidth.
        resp.headers["Cache-Control"] = "private, max-age=60, must-revalidate"
    return resp


# ── Application factory / runner ──────────────────────────────────────────────

def create_app(*, platform_token: str | None = None,
               platform_admin_id: int | None = None) -> web.Application:
    """Build and return the aiohttp Application (not yet running)."""
    app = web.Application(middlewares=[_tenant_middleware, _static_no_cache_middleware])
    app[_PLATFORM_TOKEN] = platform_token or ""
    app[_PLATFORM_ADMIN_ID] = platform_admin_id

    # Serve the admin panel SPA
    app.router.add_get("/", _serve_index)
    app.router.add_get("/index.html", _serve_index)

    # Static assets (JS / CSS served from the webapp/ directory)
    if os.path.isdir(_WEBAPP_DIR):
        app.router.add_static("/static", _WEBAPP_DIR)

    # REST API endpoints
    app.router.add_get('/api/{tenant_id}/guard', _guard)
    app.router.add_post('/api/{tenant_id}/guard', _guard)
    app.router.add_post('/api/{tenant_id}/guard/user', _guard)
    app.router.add_get(
        "/api/{tenant_id}/settings",           _get_settings)
    app.router.add_post(
        "/api/{tenant_id}/settings",           _post_settings)
    app.router.add_get(
        "/api/{tenant_id}/stats",              _get_stats)
    app.router.add_get(
        "/api/{tenant_id}/auto_replies",       _get_auto_replies)
    app.router.add_post(
        "/api/{tenant_id}/auto_replies",       _post_auto_reply)
    app.router.add_put(
        "/api/{tenant_id}/auto_replies/{rid}", _put_auto_reply)
    app.router.add_delete(
        "/api/{tenant_id}/auto_replies/{rid}", _delete_auto_reply)
    app.router.add_get(
        "/api/{tenant_id}/auto_replies/export", _get_auto_replies_export)
    app.router.add_post(
        "/api/{tenant_id}/auto_replies/import", _post_auto_replies_import)
    app.router.add_get(
        "/api/{tenant_id}/filters",            _get_filters)
    app.router.add_post(
        "/api/{tenant_id}/filters",            _post_filter)
    app.router.add_put(
        "/api/{tenant_id}/filters/{fid}",      _put_filter)
    app.router.add_delete(
        "/api/{tenant_id}/filters/{fid}",      _delete_filter)
    app.router.add_get(
        "/api/{tenant_id}/filters/export",     _get_filters_export)
    app.router.add_post(
        "/api/{tenant_id}/filters/import",     _post_filters_import)
    app.router.add_get(
        "/api/{tenant_id}/banned",             _get_banned)
    app.router.add_get(
        "/api/{tenant_id}/users",              _get_users)
    app.router.add_get(
        "/api/{tenant_id}/users/{uid}",        _get_user_detail)
    app.router.add_patch(
        "/api/{tenant_id}/users/{uid}",        _patch_user)
    app.router.add_get(
        "/api/{tenant_id}/intercept_logs",     _get_intercept_logs)
    app.router.add_post(
        "/api/{tenant_id}/ban/{uid}",          _post_ban)
    app.router.add_post(
        "/api/{tenant_id}/unban/{uid}",        _post_unban)
    app.router.add_get(
        "/api/{tenant_id}/broadcast/estimate", _get_broadcast_estimate)
    app.router.add_get(
        "/api/{tenant_id}/broadcast/{job_id}", _get_broadcast_job)
    app.router.add_post(
        "/api/{tenant_id}/broadcast",          _post_broadcast)
    app.router.add_get(
        "/api/{tenant_id}/scheduled_messages",              _get_scheduled_messages)
    app.router.add_post(
        "/api/{tenant_id}/scheduled_messages",              _post_scheduled_message)
    app.router.add_get(
        "/api/{tenant_id}/scheduled_messages/export",       _get_scheduled_messages_export)
    app.router.add_post(
        "/api/{tenant_id}/scheduled_messages/import",       _post_scheduled_messages_import)
    app.router.add_post(
        "/api/{tenant_id}/scheduled_messages/bulk_delete",  _post_scheduled_messages_bulk_delete)
    app.router.add_put(
        "/api/{tenant_id}/scheduled_messages/{sid}",        _put_scheduled_message)
    app.router.add_delete(
        "/api/{tenant_id}/scheduled_messages/{sid}",        _delete_scheduled_message)
    app.router.add_post(
        "/api/{tenant_id}/scheduled_messages/{sid}/toggle", _post_scheduled_message_toggle)
    app.router.add_get(
        "/api/{tenant_id}/quick_replies",           _get_quick_replies)
    app.router.add_post(
        "/api/{tenant_id}/quick_replies",           _post_quick_reply)
    app.router.add_put(
        "/api/{tenant_id}/quick_replies/{qid}",     _put_quick_reply)
    app.router.add_delete(
        "/api/{tenant_id}/quick_replies/{qid}",     _delete_quick_reply)
    app.router.add_get(
        "/api/{tenant_id}/staff",                   _get_staff)
    app.router.add_post(
        "/api/{tenant_id}/staff",                   _post_staff)
    app.router.add_delete(
        "/api/{tenant_id}/staff/{uid}",             _delete_staff)
    app.router.add_get(
        "/api/{tenant_id}/audit_logs",              _get_audit_logs)

    # Platform-level (super admin) — no tenant_id in path
    app.router.add_get("/api/platform/stats", _platform_get_stats)
    app.router.add_get("/api/platform/tenants", _platform_list_tenants)
    app.router.add_post(
        "/api/platform/tenants/{tid}/deactivate", _platform_deactivate_tenant)

    return app


async def start_webapp(
    host: str,
    port: int,
    *,
    platform_token: str | None = None,
    platform_admin_id: int | None = None,
) -> web.AppRunner:
    """Start the web admin server. Returns the runner for graceful shutdown."""
    app = create_app(
        platform_token=platform_token,
        platform_admin_id=platform_admin_id,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    logger.info("管理后台已启动 http://%s:%d", host, port)
    return runner
