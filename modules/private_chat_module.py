"""双向私聊机器人核心模块（每个租户机器人各运行一份）。

两种管理模式：
  1) DM 模式（默认）：用户消息转发到机器人拥有者的私聊；拥有者「回复」即可回复用户。
  2) Topics 模式：拥有者把机器人加入一个开启「话题」的论坛超级群并运行 /setgroup，
     之后每位用户的对话会进入该群内独立的「话题(Topic)」，拥有者在话题内回复即可。

所有用户、封禁状态与消息映射均按 tenant_id 隔离。
"""

import asyncio
import html
import logging
import re
import time

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from core import ui
from core.base_module import BaseModule
from core.database import Database
from core.guard_store import trust_after_reply
from modules.auto_reply_module import SK_ALPHABET_LATIN, SK_ANTIFLOOD
from modules.customize_module import (
    SK_WELCOME_BTNS,
    SK_WELCOME_MEDIA_ID,
    SK_WELCOME_MEDIA_TYPE,
    SK_WELCOME_TEXT,
    load_button_rows,
    reply_with_optional_media,
)
from modules.platform_module import platform_footer_username

logger = logging.getLogger("shuangxiang.private_chat")

# 离开自动回复（tenant_kv）
SK_AWAY_ON = "away_on"
SK_AWAY_MSG = "away_msg"

# 控制面板「添加/编辑过滤词」会话状态键
_SK_FILTER_ADD = "pc_filter_add"
# 过滤词列表每页条数（避免 inline keyboard 过长导致编辑消息失败）
_FILTERS_PAGE_SIZE = 8
# 离开自动回复：同一用户最短间隔（秒），避免刷屏
_AWAY_COOLDOWN = 3600.0


class PrivateChatModule(BaseModule):
    """双向私聊（客服/反馈）机器人。"""

    def setup(self, app: Application) -> None:
        self.db        = Database()
        self.tenant_id = int(self.config.get("tenant_id", 0))
        self.admin_id  = int(self.config["bot"]["admin_id"])
        # 离开自动回复冷却：user_id -> last_sent_ts
        self._away_sent: dict[int, float] = {}
        # 相册（媒体组）缓冲：media_group_id -> {"user", "messages", "task"}。
        # 同一相册的多张媒体以多个独立消息到达，需聚合后整体转发。
        self._albums       = {}
        self._album_delay  = 3.0
        self._album_max    = 10   # Telegram 相册最大条数，满员立即 flush
        # 每用户话题创建锁，避免并发首条消息为同一用户重复建话题。
        self._topic_locks  = {}
        # DM 模式下最近一次转发到管理员的用户 id：连续来自同一用户的消息
        # 不再重复发送「新消息 · 来自谁」头部，仅在切换发送者时提示一次。
        self._last_dm_user = None
        msgs           = self.config.get("messages", {})
        self.welcome   = msgs.get(
            "welcome",
            "👋 你好！直接发送消息即可联系管理员，我们会尽快回复你。")
        self.admin_welcome = msgs.get(
            "admin_welcome",
            "👋 管理员你好！用户的消息会转发到这里，"
            "直接「回复」某条消息即可回复对应用户。\n\n"
            "💡 把我加入一个开启「话题」的群并运行 /setgroup 可启用 Topics 管理模式。")
        self.received = msgs.get("received", "")
        # 用户消息成功转发后给用户的「已发送」轻提示，默认 5 秒后自动删除。
        self.sent_ack = (msgs.get("sent_ack")
                         or "✅ 已发送成功，管理员会尽快回复你。")
        self._ack_delete_delay = 5.0
        self.bot_forward_blocked = msgs.get(
            "bot_forward_blocked",
            "⛔ 暂不支持转发其他机器人的消息，请直接发送文字或原始内容。")
        # 可配置品牌署名页脚（默认关闭，尊重租户；设置后追加到用户欢迎语末尾）
        self.brand    = (msgs.get("brand") or "").strip()
        # 拥有者首次进入时的「下一步」上手清单
        self.admin_onboarding = (
            "\n\n🚀 *第一次使用？*\n"
            "点下方 *⚙️ 控制面板*，用按钮即可设置自动回复、启动语、安全过滤等，"
            "全程无需记忆指令。")
        # 管理后台小程序 URL（配置后 /start 将引导管理员进入 Web 后台）
        webapp_cfg          = self.config.get("webapp", {})
        self._webapp_url    = (webapp_cfg.get("url") or "").rstrip("/")

        # 指令
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_start))
        app.add_handler(CommandHandler("ban", self.cmd_ban))
        app.add_handler(CommandHandler("unban", self.cmd_unban))
        app.add_handler(CommandHandler("info", self.cmd_info))
        app.add_handler(CommandHandler("stats", self.cmd_stats))
        app.add_handler(CommandHandler("setgroup", self.cmd_setgroup))
        app.add_handler(CommandHandler("unsetgroup", self.cmd_unsetgroup))
        app.add_handler(CommandHandler("panel", self.cmd_panel))
        app.add_handler(CallbackQueryHandler(self.on_panel, pattern=r"^pc:"))
        # 控制面板添加过滤词向导：必须独占一个 group。
        # python-telegram-bot 每个 group 只会执行一个匹配的 handler；若与
        # customize 的 on_wizard 同组，先注册的一方会“吞掉”更新（即使 callback
        # 里 return 未处理），导致另一方的引导式输入永远不生效。
        # group=-4 先于 customize(-3) 运行：有会话时拦截并 ApplicationHandlerStop；
        # 无会话时直接 return，让后续 group 继续处理。
        app.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            self.on_filter_add_wizard), group=-4)

        # 私聊消息（用户 ↔ DM 模式拥有者）—— 放在较低优先级 group，
        # 让自动回复/过滤模块（group=0）有机会先拦截。
        app.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & ~filters.COMMAND, self.on_private), group=5)
        # 群内话题消息（Topics 模式拥有者回复用户）
        app.add_handler(MessageHandler(
            filters.ChatType.GROUPS & ~filters.COMMAND, self.on_group), group=5)

    # ── 辅助 ────────────────────────────────────────────────

    def _is_admin(self, uid: int, *, min_role: str = "support") -> bool:
        """owner / staff（默认 support 及以上）均可作为客服操作。"""
        if uid == self.admin_id:
            return True
        return self.db.has_min_role(self.tenant_id, uid, min_role)

    def _is_config_admin(self, uid: int) -> bool:
        """可改设置的角色：admin / owner。"""
        return self._is_admin(uid, min_role="admin")

    def _manage_group(self):
        return self.db.get_manage_group(self.tenant_id)

    def _platform_footer(self) -> str:
        """租户启动信息底部展示平台机器人用户名（由超级管理员配置，未配置则为空）。"""
        uname = platform_footer_username(self.db)
        return f"\n\n🏭 由 @{uname} 创建" if uname else ""

    def _user_label(self, user) -> str:
        # 使用 HTML 转义/标记：用户名或昵称中的 _ * [ ` 等字符在 Telegram
        # 旧版 Markdown 下无法可靠转义，会导致「Can't parse entities」报错。
        name = html.escape(user.full_name or "")
        uname = (
            f"@{html.escape(user.username)}"
            if user.username else "无用户名"
        )
        return f"👤 {name} ({uname})\n🆔 ID: <code>{user.id}</code>"

    def _resolve_target(self, update: Update):
        reply = update.message.reply_to_message
        if not reply:
            return None
        return self.db.get_mapped_user(self.tenant_id, reply.message_id)

    def _target_from_args(self, update: Update, ctx):
        target = self._resolve_target(update)
        if target is None and ctx.args:
            try:
                target = int(ctx.args[0])
            except ValueError:
                target = None
        return target

    # ── 指令 ────────────────────────────────────────────────

    async def _send_admin_webapp_entry(self, update: Update) -> None:
        """当管理后台 URL 已配置时，向管理员发送带 WebApp 按钮的提醒消息。

        点击按钮将在 Telegram 内打开管理后台小程序，自动完成身份验证。
        """
        webapp_url = f"{self._webapp_url}/?tenant_id={self.tenant_id}"
        markup = InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "🖥 进入管理后台",
                web_app=WebAppInfo(url=webapp_url),
            )
        ]])
        text = (
            "👋 *管理员你好！*\n"
            "──────────────\n\n"
            "机器人管理已升级为 *网页后台* 模式。\n"
            "点击下方按钮即可自动登录进入管理后台，"
            "在后台中设置自动回复、过滤词、启动语、封禁管理等。\n\n"
            "💡 你也可以继续使用 /panel 打开传统控制面板。"
        )
        await update.message.reply_text(
            text, parse_mode="Markdown", reply_markup=markup)

    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if update.effective_chat.type != "private":
            return
        user = update.effective_user
        if self._is_admin(user.id):
            if self._webapp_url:
                await self._send_admin_webapp_entry(update)
            else:
                await update.message.reply_text(
                    self.admin_welcome + self.admin_onboarding,
                    parse_mode="Markdown",
                    reply_markup=self._panel_markup())
        else:
            if self.db.is_banned(self.tenant_id, user.id):
                # 被封禁用户静默失效：不回复欢迎语，无法使用机器人。
                return
            self.db.upsert_tenant_user(self.tenant_id, user.id,
                                       user.username or "", user.full_name)
            welcome = self.db.get_setting(
                self.tenant_id, SK_WELCOME_TEXT, "") or self.welcome
            text = welcome + (f"\n\n{self.brand}" if self.brand else "")
            text += self._platform_footer()
            media_type = self.db.get_setting(
                self.tenant_id, SK_WELCOME_MEDIA_TYPE, "") or ""
            media_id = self.db.get_setting(
                self.tenant_id, SK_WELCOME_MEDIA_ID, "") or ""
            await reply_with_optional_media(
                update.message, text, media_type, media_id,
                reply_markup=self._user_home_markup())

    async def cmd_setgroup(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        chat = update.effective_chat
        if chat.type not in ("group", "supergroup"):
            await update.message.reply_text("⚠️ 请在目标群里发送 /setgroup。")
            return
        if not getattr(chat, "is_forum", False):
            await update.message.reply_text(
                "⚠️ 该群未开启「话题(Topics)」功能。请在群设置中开启后再试。")
            return
        self.db.set_manage_group(self.tenant_id, chat.id)
        await update.message.reply_text(
            "✅ 已绑定本群为管理群。用户的每段对话会进入独立话题，"
            "在话题内直接回复即可回复用户。")

    async def cmd_unsetgroup(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        self.db.set_manage_group(self.tenant_id, None)
        await update.effective_message.reply_text("✅ 已解绑管理群，恢复为私聊(DM)模式。")

    async def cmd_ban(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        target = self._target_from_args(update, ctx) or self._topic_target(update)
        if target is None:
            await update.message.reply_text("⚠️ 请「回复」某位用户的消息（或在其话题内），或使用 /ban <用户ID>。")
            return
        self.db.ban_user(self.tenant_id, target)
        text = f"⛔ 已封禁用户 `{target}`"
        # 若该用户曾借助某机器人（如群发器）发送消息，一并封禁该机器人，
        # 避免其换个账号继续借道该机器人发送广告。
        u = self.db.get_tenant_user(self.tenant_id, target)
        bot_id = u["last_via_bot_id"] if u else None
        if bot_id:
            bot_username = u["last_via_bot_username"] or ""
            self.db.ban_bot(self.tenant_id, bot_id, bot_username)
            label = f"@{bot_username}" if bot_username else str(bot_id)
            text += f"\n⛔ 已同时封禁群发器机器人 `{label}`"
        await update.message.reply_text(text, parse_mode="Markdown")

    async def cmd_unban(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        target = self._target_from_args(update, ctx) or self._topic_target(update)
        if target is None:
            await update.message.reply_text("⚠️ 请「回复」某位用户的消息（或在其话题内），或使用 /unban <用户ID>。")
            return
        self.db.unban_user(self.tenant_id, target)
        await update.message.reply_text(f"✅ 已解封用户 `{target}`", parse_mode="Markdown")

    async def cmd_info(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        target = self._resolve_target(update) or self._topic_target(update)
        if target is None:
            await update.message.reply_text("⚠️ 请「回复」某位用户的消息（或在其话题内）查看资料。")
            return
        u = self.db.get_tenant_user(self.tenant_id, target)
        if not u:
            await update.message.reply_text(f"未找到用户 `{target}`", parse_mode="Markdown")
            return
        status = "⛔ 已封禁" if u["is_banned"] else "✅ 正常"
        keys = u.keys() if hasattr(u, "keys") else ()
        notes = (u["notes"] if "notes" in keys else "") or ""
        tags = (u["tags"] if "tags" in keys else "") or ""
        sess = (u["session_status"] if "session_status" in keys else "") or "open"
        ban_reason = (u["ban_reason"] if "ban_reason" in keys else "") or ""
        sess_label = {"open": "未处理", "pending": "处理中", "resolved": "已解决"}.get(
            sess, sess)
        extra = (
            f"🏷 标签：{html.escape(tags) or '—'}\n"
            f"📝 备注：{html.escape(notes) or '—'}\n"
            f"📂 会话：{sess_label}\n"
        )
        if ban_reason:
            extra += f"⛔ 封禁原因：{html.escape(ban_reason)}\n"
        await update.message.reply_text(
            ui.header("用户资料", emoji="👤", html=True) + "\n"
            f"👤 {html.escape(u['full_name'] or '')}\n"
            f"🔗 @{html.escape(u['username'] or '无')}\n"
            f"🆔 <code>{u['user_id']}</code>\n"
            f"📊 状态：{status}\n"
            f"{extra}"
            f"🕐 首次：{u['joined_at']}\n"
            f"🕐 最近：{u['last_seen']}",
            parse_mode="HTML",
        )

    async def cmd_stats(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        await update.effective_message.reply_text(
            self._stats_text(), parse_mode="Markdown")

    def _stats_text(self) -> str:
        s = self.db.get_tenant_user_count(self.tenant_id)
        if s["total"] == 0:
            return ui.section(
                "数据统计", emoji="📊",
                body="还没有用户来联系你。\n"
                "把你的机器人分享出去，并设置自动回复来留住第一批用户吧！")
        ban_pct = (f"  ({s['banned'] * 100 // s['total']}%)"
                   if s["banned"] else "")
        return ui.section(
            "数据统计", emoji="📊",
            body=(
                f"👥 总用户：*{s['total']}*\n"
                f"✅ 正常：{s['active']}\n"
                f"⛔ 封禁：{s['banned']}{ban_pct}\n"
                f"──────────────\n"
                f"📅 近 7 天活跃：{s['active_7d']}\n"
                f"🆕 近 7 天新增：{s['new_7d']}"))

    # ── 控制面板（拥有者，按钮式管理）────────────────────────

    def _panel_markup(self) -> InlineKeyboardMarkup:
        """拥有者控制面板：一个入口聚合最常用的管理动作，按钮即点即用。"""
        antiflood = self.db.get_bool_setting(self.tenant_id, SK_ANTIFLOOD, True)
        latin     = self.db.get_bool_setting(self.tenant_id, SK_ALPHABET_LATIN, False)
        topics    = self._manage_group() is not None
        ar_count  = len(self.db.get_auto_replies(self.tenant_id))
        fl_count  = len(self.db.get_filters(self.tenant_id))
        ar_label  = f"💬 自动回复（{ar_count}）" if ar_count else "💬 自动回复"
        fl_label  = f"🚫 过滤词（{fl_count}）"  if fl_count else "🚫 过滤词"
        return InlineKeyboardMarkup([
            # 常用功能（直达交互式自定义，无需记忆指令）
            [InlineKeyboardButton(ar_label, callback_data="cz:ar"),
             InlineKeyboardButton("📢 强制订阅", callback_data="cz:fsub")],
            [InlineKeyboardButton("✏️ 启动语", callback_data="cz:welcome"),
             InlineKeyboardButton("📊 数据统计", callback_data="pc:stats")],
            [InlineKeyboardButton("📣 群发广播", callback_data="cz:bc"),
             InlineKeyboardButton(fl_label, callback_data="pc:filters")],
            # 安全开关（点一下即切换）
            [InlineKeyboardButton(
                f"🛡 防刷屏：{'✅ 开' if antiflood else '⛔ 关'}",
                callback_data="pc:toggle:antiflood")],
            [InlineKeyboardButton(
                f"🔤 拦截英文：{'✅ 开' if latin else '⛔ 关'}",
                callback_data="pc:toggle:alphabet")],
            [InlineKeyboardButton(
                f"💬 Topics 模式：{'✅ 已启用' if topics else '未启用'}",
                callback_data="pc:topics")],
            [InlineKeyboardButton("⛔ 封禁管理", callback_data="pc:bans"),
             InlineKeyboardButton("📖 指令速查", callback_data="pc:help")],
        ])

    def _panel_text(self) -> str:
        return ui.section(
            "控制面板", emoji="⚙️",
            body=(
                "一站式管理你的机器人，点按钮即可、无需记忆指令：\n"
                "• 自定义自动回复、启动语、群发等常用功能\n"
                "• 一键开关安全过滤与 Topics 协作模式"))

    @staticmethod
    def _filter_match_type(row) -> str:
        return (row["match_type"] if "match_type" in row.keys() else "") or "contains"

    def _filters_view(self, page: int = 0):
        """过滤词管理视图：在正文列出已配置词，并提供添加 / 编辑 / 删除按钮。"""
        rows = self.db.get_filters(self.tenant_id)
        total = len(rows)
        page_size = _FILTERS_PAGE_SIZE
        page_count = max(1, (total + page_size - 1) // page_size) if total else 1
        page = max(0, min(int(page), page_count - 1))
        add_row = [InlineKeyboardButton("➕ 添加过滤词", callback_data="pc:filter_add")]
        back_row = [InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")]
        if not rows:
            text = ui.section(
                "过滤词管理", emoji="🚫",
                body=(
                    "当前没有过滤词。\n"
                    "点下方「➕ 添加过滤词」直接添加；命中关键词的消息将被自动拦截。\n"
                    "也可发送 /filter_add <关键词>（正则：/filter_add regex:<表达式>）。"))
            return text, InlineKeyboardMarkup([add_row, back_row])

        start = page * page_size
        page_rows = rows[start:start + page_size]
        lines = []
        for i, r in enumerate(page_rows, start + 1):
            mt = self._filter_match_type(r)
            tag = " [正则]" if mt == "regex" else ""
            # 正文列出关键词，避免只能靠按钮文字才能看到已添加内容。
            # 去掉 Markdown 特殊字符，防止 parse_mode 解析失败导致整页无法展示。
            kw = str(r["keyword"] or "").replace("\n", " ")
            for ch in ("*", "_", "`", "[", "]", "(", ")"):
                kw = kw.replace(ch, "")
            if len(kw) > 40:
                kw = kw[:39] + "…"
            lines.append(f"{i}. 「{kw}」{tag}")

        body = (
            f"共 *{total}* 个过滤词"
            + (f"（第 {page + 1}/{page_count} 页）" if page_count > 1 else "")
            + "：\n"
            + "\n".join(lines)
            + "\n\n点「✏️」编辑，「🗑」删除；点「➕」继续添加。"
        )
        text = ui.section("过滤词管理", emoji="🚫", body=body)

        kb = [add_row]
        for i, r in enumerate(page_rows, start + 1):
            kb.append([
                InlineKeyboardButton(
                    f"✏️ 编辑 {i}", callback_data=f"pc:filter_edit:{r['id']}"),
                InlineKeyboardButton(
                    f"🗑 删除 {i}", callback_data=f"pc:filter_del:{r['id']}:{page}"),
            ])
        if page_count > 1:
            nav = []
            if page > 0:
                nav.append(InlineKeyboardButton(
                    "⬅️ 上一页", callback_data=f"pc:filters:{page - 1}"))
            if page + 1 < page_count:
                nav.append(InlineKeyboardButton(
                    "下一页 ➡️", callback_data=f"pc:filters:{page + 1}"))
            if nav:
                kb.append(nav)
        kb.append(back_row)
        return text, InlineKeyboardMarkup(kb)

    async def _edit_filters_message(self, q, page: int = 0) -> None:
        """刷新过滤词列表；编辑失败时改为新发一条，避免用户看不到列表。"""
        text, markup = self._filters_view(page)
        try:
            await q.edit_message_text(
                text, parse_mode="Markdown", reply_markup=markup)
        except TelegramError:
            try:
                await q.message.reply_text(
                    text, parse_mode="Markdown", reply_markup=markup)
            except TelegramError as e:
                logger.warning("展示过滤词列表失败: %s", e)

    async def on_filter_add_wizard(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        """接收控制面板触发的过滤词输入（支持多行 / regex: 前缀；编辑时仅一条）。"""
        state = (ctx.user_data or {}).get(_SK_FILTER_ADD)
        if not state:
            return
        user = update.effective_user
        if not user or not self._is_admin(user.id):
            ctx.user_data.pop(_SK_FILTER_ADD, None)
            return

        text = (update.effective_message.text or "").strip()
        if not text or text.lower() in ("/cancel", "cancel", "取消"):
            ctx.user_data.pop(_SK_FILTER_ADD, None)
            await update.effective_message.reply_text(
                "已取消。",
                reply_markup=InlineKeyboardMarkup(
                    [[InlineKeyboardButton("🚫 过滤词", callback_data="pc:filters"),
                      InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")]]))
            raise ApplicationHandlerStop

        edit_id = state.get("edit_id")
        nav = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🚫 过滤词", callback_data="pc:filters"),
              InlineKeyboardButton("➕ 继续添加", callback_data="pc:filter_add")],
             [InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")]])

        def _parse_one(raw: str):
            word = raw.strip()
            if not word:
                return None, "空内容"
            match_type = "contains"
            if word.lower().startswith("regex:"):
                word = word[len("regex:"):].strip()
                match_type = "regex"
                if not word:
                    return None, "空正则"
                try:
                    re.compile(word)
                except re.error as e:
                    return None, f"{word}: {e}"
            if len(word) > 200:
                return None, f"{word[:20]}…过长"
            return (word, match_type), None

        if edit_id is not None:
            # 编辑模式：只接受第一条非空行
            first = next((ln for ln in text.splitlines() if ln.strip()), "")
            parsed, err = _parse_one(first)
            ctx.user_data.pop(_SK_FILTER_ADD, None)
            if err or not parsed:
                await update.effective_message.reply_text(
                    f"⚠️ 未保存：{err or '请发送有效关键词。'}", reply_markup=nav)
                raise ApplicationHandlerStop
            word, match_type = parsed
            if self.db.get_filter(self.tenant_id, edit_id) is None:
                await update.effective_message.reply_text(
                    "⚠️ 该过滤词已不存在。", reply_markup=nav)
                raise ApplicationHandlerStop
            self.db.update_filter(self.tenant_id, edit_id, word, match_type)
            label = ("🔀 " if match_type == "regex" else "") + word
            await update.effective_message.reply_text(
                f"✅ 已更新过滤词：{label}", reply_markup=nav)
            raise ApplicationHandlerStop

        added, errors = [], []
        for raw in text.splitlines():
            if not raw.strip():
                continue
            parsed, err = _parse_one(raw)
            if err or not parsed:
                errors.append(err or "无效")
                continue
            word, match_type = parsed
            self.db.add_filter(self.tenant_id, word, match_type)
            added.append(("🔀 " if match_type == "regex" else "") + word)

        ctx.user_data.pop(_SK_FILTER_ADD, None)
        if added:
            body = f"✅ 已添加 {len(added)} 个过滤词：\n" + "\n".join(f"• {w}" for w in added[:20])
            if len(added) > 20:
                body += f"\n…等共 {len(added)} 个"
            if errors:
                body += "\n\n⚠️ 跳过：\n" + "\n".join(errors[:5])
        else:
            body = "⚠️ 未添加任何过滤词。\n" + ("\n".join(errors[:5]) if errors else "请发送有效关键词。")
        await update.effective_message.reply_text(body, reply_markup=nav)
        raise ApplicationHandlerStop

    def _bans_view(self):
        """封禁管理视图：列出已封禁用户，并提供一键解封按钮。"""
        users = self.db.get_banned_tenant_users(self.tenant_id)
        if not users:
            text = ui.section(
                "封禁管理", emoji="⛔",
                body=(
                    "当前没有被封禁的用户。\n"
                    "「回复」某位用户的消息（或在其话题内）发送 /ban 即可封禁。"))
            kb = [[InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")]]
            return text, InlineKeyboardMarkup(kb)
        text = ui.section(
            "封禁管理", emoji="⛔",
            body="以下为已封禁用户，点按钮即可解封：")
        kb = []
        for u in users:
            label = u["full_name"] or (f"@{u['username']}" if u["username"] else "")
            label = (label or str(u["user_id"]))[:24]
            kb.append([InlineKeyboardButton(
                f"✅ 解封 {label}", callback_data=f"pc:unban:{u['user_id']}")])
        kb.append([InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")])
        return text, InlineKeyboardMarkup(kb)

    # ── 内容功能管理视图 ────────────────────────────────────

    async def cmd_panel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_admin(update.effective_user.id):
            return
        await update.effective_message.reply_text(
            self._panel_text(), parse_mode="Markdown",
            reply_markup=self._panel_markup())

    async def on_panel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        action = q.data.split(":", 1)[1]

        # 控制面板操作均限拥有者
        if not self._is_admin(q.from_user.id):
            await q.answer("仅机器人拥有者可用。", show_alert=True)
            return
        back = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ 返回面板", callback_data="pc:home")]])

        if (action == "home" or action == "filters" or action.startswith("filters:")):
            if ctx is not None and ctx.user_data is not None:
                ctx.user_data.pop(_SK_FILTER_ADD, None)

        if action == "home":
            await q.answer()
            await q.edit_message_text(
                self._panel_text(), parse_mode="Markdown",
                reply_markup=self._panel_markup())
        elif action == "stats":
            await q.answer()
            await q.edit_message_text(
                self._stats_text(), parse_mode="Markdown", reply_markup=back)
        elif action == "topics":
            await q.answer()
            text = ui.section(
                "Topics 模式", emoji="💬",
                body=(
                    "把我加入一个开启「话题」的论坛群，在群里发送 /setgroup 即可启用；"
                    "之后每位用户的对话会进入独立话题，方便多人协作。\n"
                    "发送 /unsetgroup 可恢复为私聊(DM)模式。"))
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=back)
        elif action == "help":
            await q.answer()
            text = ui.section(
                "指令速查", emoji="📖",
                body=(
                    "*自动回复*：/ar_add 关键词 | 回复　/ar_list　/ar_del\n"
                    "*关键词过滤*：/filter_add 词　/filter_list　/filter_del\n"
                    "*防刷屏*：/antiflood on｜off　/flood_limit 条数 秒数\n"
                    "*用户*：回复消息后 /ban /unban /info"))
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=back)
        elif action == "bans":
            await q.answer()
            text, markup = self._bans_view()
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=markup)
        elif action.startswith("unban:"):
            try:
                target = int(action.split(":", 1)[1])
            except ValueError:
                await q.answer("⚠️ 无效的用户 ID")
                return
            self.db.unban_user(self.tenant_id, target)
            await q.answer("已解封")
            text, markup = self._bans_view()
            await q.edit_message_text(text, parse_mode="Markdown", reply_markup=markup)
        elif action == "filters" or action.startswith("filters:"):
            page = 0
            if action.startswith("filters:"):
                try:
                    page = int(action.split(":", 1)[1])
                except ValueError:
                    page = 0
            await q.answer()
            await self._edit_filters_message(q, page)
        elif action == "filter_add":
            await q.answer()
            ctx.user_data[_SK_FILTER_ADD] = {"step": "keyword"}
            text = ui.section(
                "添加过滤词", emoji="➕",
                body=(
                    "请发送要拦截的关键词。\n"
                    "• 支持一次多行，每行一个词\n"
                    "• 正则请用 `regex:表达式` 前缀\n"
                    "• 发送 /cancel 取消"))
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("✖️ 取消", callback_data="pc:filter_add_cancel")]])
            try:
                await q.edit_message_text(
                    text, parse_mode="Markdown", reply_markup=markup)
            except TelegramError:
                # 编辑失败（消息过旧/内容相同）时改为新发一条，保证向导仍可用。
                await q.message.reply_text(
                    text, parse_mode="Markdown", reply_markup=markup)
        elif action.startswith("filter_edit:"):
            try:
                fid = int(action.split(":", 1)[1])
            except ValueError:
                await q.answer("⚠️ 无效 ID")
                return
            row = self.db.get_filter(self.tenant_id, fid)
            if row is None:
                await q.answer("该过滤词已不存在", show_alert=True)
                await self._edit_filters_message(q, 0)
                return
            ctx.user_data[_SK_FILTER_ADD] = {"step": "keyword", "edit_id": fid}
            mt = self._filter_match_type(row)
            cur = str(row["keyword"] or "").replace("\n", " ")
            for ch in ("*", "_", "`", "[", "]"):
                cur = cur.replace(ch, "")
            if len(cur) > 60:
                cur = cur[:59] + "…"
            hint = f"当前：「{cur}」" + ("（正则）" if mt == "regex" else "")
            text = ui.section(
                "编辑过滤词", emoji="✏️",
                body=(
                    f"{hint}\n\n"
                    "请发送*新的关键词*（仅一条）。\n"
                    "• 正则请用 `regex:表达式` 前缀\n"
                    "• 发送 /cancel 取消"))
            markup = InlineKeyboardMarkup(
                [[InlineKeyboardButton("✖️ 取消", callback_data="pc:filter_add_cancel")]])
            await q.answer()
            try:
                await q.edit_message_text(
                    text, parse_mode="Markdown", reply_markup=markup)
            except TelegramError:
                await q.message.reply_text(
                    text, parse_mode="Markdown", reply_markup=markup)
        elif action == "filter_add_cancel":
            ctx.user_data.pop(_SK_FILTER_ADD, None)
            await q.answer("已取消")
            await self._edit_filters_message(q, 0)
        elif action.startswith("filter_del:"):
            parts = action.split(":")
            try:
                fid = int(parts[1])
            except (ValueError, IndexError):
                await q.answer("⚠️ 无效 ID")
                return
            page = 0
            if len(parts) >= 3:
                try:
                    page = int(parts[2])
                except ValueError:
                    page = 0
            if self.db.delete_filter(self.tenant_id, fid):
                await q.answer("已删除")
            else:
                await q.answer("该过滤词已不存在", show_alert=True)
            await self._edit_filters_message(q, page)
        elif action == "toggle:antiflood":
            cur = self.db.get_bool_setting(self.tenant_id, SK_ANTIFLOOD, True)
            self.db.set_setting(self.tenant_id, SK_ANTIFLOOD, "0" if cur else "1")
            await q.answer("防刷屏已" + ("关闭" if cur else "开启"))
            await q.edit_message_text(
                self._panel_text(), parse_mode="Markdown",
                reply_markup=self._panel_markup())
        elif action == "toggle:alphabet":
            cur = self.db.get_bool_setting(self.tenant_id, SK_ALPHABET_LATIN, False)
            self.db.set_setting(self.tenant_id, SK_ALPHABET_LATIN, "0" if cur else "1")
            await q.answer("英文拦截已" + ("关闭" if cur else "开启"))
            await q.edit_message_text(
                self._panel_text(), parse_mode="Markdown",
                reply_markup=self._panel_markup())
        else:
            await q.answer()

    # ── 用户主页导航（按钮代替命令）──────────────────────────

    def _user_home_markup(self):
        """根据已配置的自定义启动按钮，为用户生成导航按钮。"""
        rows = list(load_button_rows(self.db, self.tenant_id, SK_WELCOME_BTNS))
        return InlineKeyboardMarkup(rows) if rows else None

    def _topic_target(self, update: Update):
        """Topics 模式下，从当前话题解析对应用户。"""
        thread_id = getattr(update.effective_message, "message_thread_id", None)
        if thread_id is None:
            return None
        return self.db.get_topic_user(self.tenant_id, thread_id)

    async def _maybe_send_away(self, msg, user_id: int) -> None:
        """若开启离开模式，在冷却窗口内向用户发送一次 away_msg。"""
        if not self.db.get_bool_setting(self.tenant_id, SK_AWAY_ON, False):
            return
        text = (self.db.get_setting(self.tenant_id, SK_AWAY_MSG, "") or "").strip()
        if not text:
            return
        now = time.time()
        last = self._away_sent.get(user_id, 0)
        if now - last < _AWAY_COOLDOWN:
            return
        try:
            await msg.reply_text(text)
            self._away_sent[user_id] = now
        except TelegramError as e:
            logger.debug("away reply failed: %s", e)

    # ── 私聊消息 ─────────────────────────────────────────────

    async def on_private(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user = update.message, update.effective_user
        if msg is None or user is None:
            return

        # DM 模式下，拥有者在私聊里「回复」转发消息 → 回复用户
        if self._is_admin(user.id) and self._manage_group() is None:
            await self._admin_reply_dm(update, ctx)
            return
        if self._is_admin(user.id):
            # 已启用 Topics 模式：拥有者请到管理群的话题里回复
            return

        await self._incoming_user(update, ctx)

    async def _incoming_user(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg, user = update.message, update.effective_user
        self.db.upsert_tenant_user(self.tenant_id, user.id,
                                   user.username or "", user.full_name)
        if self.db.is_banned(self.tenant_id, user.id):
            # 被封禁用户静默失效：不回复任何提示，避免其得知封禁状态。
            return
        try:
            self.db.touch_user_session_on_message(self.tenant_id, user.id)
        except Exception:
            pass

        # 消息若「通过某机器人」（如群发/推广机器人）发出：若该机器人已被封禁，
        # 无论发送者是谁都静默拦截，防止其借他人账号继续借道发送广告；否则
        # 记录该来源机器人，供管理员 /ban 该用户时一并封禁该机器人。
        via_bot = getattr(msg, "via_bot", None)
        if via_bot is not None:
            if self.db.is_bot_banned(self.tenant_id, via_bot.id):
                return
            self.db.set_user_via_bot(
                self.tenant_id, user.id, via_bot.id, via_bot.username or "")

        # 拒绝接收转发自其他机器人的消息，避免被用于中转/滥用。
        if self._is_forwarded_from_bot(msg):
            await msg.reply_text(self.bot_forward_blocked)
            return

        # 离开 / 非工作时间自动回复（冷却，避免对同一用户刷屏）
        await self._maybe_send_away(msg, user.id)

        # 相册（媒体组）：聚合后整体转发，避免逐张拆散。
        if getattr(msg, "media_group_id", None):
            self._buffer_album(ctx, user, msg)
            return

        group = self._manage_group()

        async def _do_forward():
            if group is not None:
                await self._forward_to_topic(ctx, group, user, msg)
            else:
                await self._forward_to_dm(ctx, user, msg)

        # 与相册转发保持一致：单条消息转发失败（如触发限流）时重试一次，
        # 仍失败则通知管理员，避免消息在批量发送时被悄悄「吞掉」。
        try:
            await _do_forward()
        except TelegramError as e:
            logger.warning("转发失败，2 秒后重试: %s", e)
            await asyncio.sleep(2)
            try:
                await _do_forward()
            except TelegramError as e2:
                logger.warning("转发重试仍失败: %s", e2)
                try:
                    await ctx.bot.send_message(
                        chat_id=self.admin_id,
                        text=f"⚠️ 消息转发失败（已重试）：{e2}")
                except TelegramError:
                    pass
                return
        await self._notify_sent(ctx, msg)

    # ── 相册（媒体组）聚合 ───────────────────────────────────

    def _buffer_album(self, ctx, user, msg) -> None:
        mgid = msg.media_group_id
        buf = self._albums.get(mgid)
        if buf is None:
            buf = {"user": user, "messages": [], "task": None}
            self._albums[mgid] = buf
        buf["messages"].append(msg)
        if buf["task"] is not None:
            buf["task"].cancel()
        # 满员（达到 Telegram 相册上限）时立即 flush，否则重置防抖计时器。
        delay = 0.0 if len(buf["messages"]) >= self._album_max else self._album_delay
        buf["task"] = asyncio.create_task(self._flush_album_later(ctx, mgid, delay))

    async def _flush_album_later(self, ctx, mgid, delay: float = 0.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        buf = self._albums.pop(mgid, None)
        if not buf or not buf["messages"]:
            return
        user = buf["user"]
        messages = sorted(buf["messages"], key=lambda m: m.message_id)
        group = self._manage_group()

        async def _do_forward():
            if group is not None:
                return await self._forward_album_to_topic(ctx, group, user, messages)
            return await self._forward_album_to_dm(ctx, user, messages)

        try:
            copied = await _do_forward()
        except TelegramError as e:
            logger.warning("相册转发失败，2 秒后重试: %s", e)
            await asyncio.sleep(2)
            try:
                copied = await _do_forward()
            except TelegramError as e2:
                logger.warning("相册转发重试仍失败: %s", e2)
                try:
                    await ctx.bot.send_message(
                        chat_id=self.admin_id,
                        text=f"⚠️ 相册转发失败（已重试）：{e2}")
                except TelegramError:
                    pass
                return
        if not copied or len(copied) != len(messages):
            await self._notify_incomplete_album(messages[-1], copied, len(messages))
            return
        await self._notify_sent(ctx, messages[-1])

    async def _forward_to_dm(self, ctx, user, msg) -> None:
        await self._maybe_dm_header(ctx, user, msg.message_id)
        await self._maybe_forward_hint(
            ctx, self.admin_id, msg, user=user, user_msg_id=msg.message_id)
        # 用 forward_message（而非 copy_message）保留 Telegram 原生「转发自」头部，
        # 让管理员一眼看出每条消息是谁发来的。
        copied = await ctx.bot.forward_message(
            chat_id=self.admin_id, from_chat_id=msg.chat_id, message_id=msg.message_id)
        self.db.save_message_map(self.tenant_id, copied.message_id, user.id, msg.message_id)

    async def _forward_album_to_dm(self, ctx, user, messages):
        first = messages[0]
        await self._maybe_dm_header(ctx, user, first.message_id)
        await self._maybe_forward_hint(
            ctx, self.admin_id, first, user=user, user_msg_id=first.message_id)
        copied = await ctx.bot.forward_messages(
            chat_id=self.admin_id, from_chat_id=first.chat_id,
            message_ids=[m.message_id for m in messages])
        for mid in copied:
            self.db.save_message_map(self.tenant_id, mid.message_id, user.id, first.message_id)
        return copied

    async def _maybe_dm_header(self, ctx, user, user_msg_id) -> None:
        """DM 模式下，仅在发送者与上一条转发不同时发送「新消息 · 来自谁」头部。

        连续来自同一用户的消息不再重复提醒，减少刷屏。切换发送者时才提示一次，
        让管理员清楚当前转发来自谁。
        """
        if self._last_dm_user == user.id:
            return
        header = await ctx.bot.send_message(
            chat_id=self.admin_id,
            text=f"📩 <b>新消息</b>\n\n{self._user_label(user)}\n\n<i>回复本消息即可回复该用户</i>",
            parse_mode="HTML",
        )
        self.db.save_message_map(self.tenant_id, header.message_id, user.id, user_msg_id)
        self._last_dm_user = user.id

    def _topic_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._topic_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._topic_locks[user_id] = lock
        return lock

    async def _ensure_topic(self, ctx, group, user):
        """获取用户对应话题，没有则创建。加锁避免并发重复创建。"""
        async with self._topic_lock(user.id):
            if group != self._manage_group():
                raise TelegramError("管理群已切换，请重新发送")
            thread_id = self.db.get_user_topic(self.tenant_id, user.id)
            if thread_id is None:
                suffix = f" · {user.id}"
                name = f"{user.full_name[:128 - len(suffix)]}{suffix}"
                topic = await ctx.bot.create_forum_topic(
                    chat_id=group, name=name)
                if group != self._manage_group():
                    raise TelegramError("管理群已切换，请重新发送")
                thread_id = topic.message_thread_id
                self.db.set_topic(self.tenant_id, thread_id, user.id)
                await ctx.bot.send_message(
                    chat_id=group, message_thread_id=thread_id,
                    text=f"🆕 新会话\n\n{self._user_label(user)}", parse_mode="HTML")
                if group != self._manage_group():
                    raise TelegramError("管理群已切换，请重新发送")
            return thread_id

    @staticmethod
    def _is_forwarded_from_bot(msg) -> bool:
        """判断消息是否为「转发自其他机器人」的消息。"""
        origin = getattr(msg, "forward_origin", None)
        if origin is None:
            return False
        sender_user = getattr(origin, "sender_user", None)
        return bool(sender_user is not None and getattr(sender_user, "is_bot", False))

    @staticmethod
    def _forward_origin_label(msg) -> str | None:
        """从转发消息中提取「原始来源」名称（已 HTML 转义）。

        覆盖 forward_origin 的四种来源：普通用户、隐藏隐私用户、代表某群发言、
        以及频道帖子。无法识别来源时返回 None。
        """
        origin = getattr(msg, "forward_origin", None)
        if origin is None:
            return None
        name = None
        sender_user = getattr(origin, "sender_user", None)
        if sender_user is not None:
            name = sender_user.full_name or (
                f"@{sender_user.username}" if sender_user.username else None)
        if name is None:
            name = getattr(origin, "sender_user_name", None)
        if name is None:
            chat = getattr(origin, "sender_chat", None) or getattr(origin, "chat", None)
            if chat is not None:
                name = getattr(chat, "title", None) or (
                    f"@{chat.username}" if getattr(chat, "username", None) else None)
        if not name:
            return None
        return html.escape(name)

    async def _maybe_forward_hint(self, ctx, chat_id, msg, *,
                                  thread_id=None, user=None, user_msg_id=None) -> None:
        """若用户发来的是转发消息，向管理员标注「转发自谁」。

        copy_message 会丢弃原始转发署名，导致管理员看不出消息系转发而来，
        故在转发正文前补发一条来源提示。
        """
        label = self._forward_origin_label(msg)
        if label is None:
            return
        kwargs = {"chat_id": chat_id, "text": f"🔀 转发自：{label}", "parse_mode": "HTML"}
        if thread_id is not None:
            kwargs["message_thread_id"] = thread_id
        try:
            sent = await ctx.bot.send_message(**kwargs)
        except TelegramError as e:
            logger.warning("发送转发提示失败: %s", e)
            return
        if user is not None and user_msg_id is not None:
            self.db.save_message_map(self.tenant_id, sent.message_id, user.id, user_msg_id)

    @staticmethod
    def _reply_snippet(msg) -> str | None:
        """从用户消息中提取「被回复消息」的简短摘要（话题模式提示用）。"""
        reply = getattr(msg, "reply_to_message", None)
        if reply is None:
            return None
        text = (reply.text or reply.caption or "").strip()
        if not text:
            # 无文本（如纯媒体）时给出占位说明
            return "（某条消息）"
        text = " ".join(text.split())
        return text if len(text) <= 80 else text[:79] + "…"

    async def _maybe_topic_reply_hint(self, ctx, group, thread_id, msg) -> None:
        """话题模式下，若用户发送的是「回复消息」，向管理员展示其回复上下文。"""
        snippet = self._reply_snippet(msg)
        if snippet is None:
            return
        try:
            await ctx.bot.send_message(
                chat_id=group, message_thread_id=thread_id,
                text=f"↩️ 用户回复了：{snippet}")
        except TelegramError as e:
            logger.warning("发送回复提示失败: %s", e)

    async def _forward_to_topic(self, ctx, group, user, msg) -> None:
        thread_id = await self._ensure_topic(ctx, group, user)
        await self._maybe_topic_reply_hint(ctx, group, thread_id, msg)
        await self._maybe_forward_hint(ctx, group, msg, thread_id=thread_id)
        try:
            await ctx.bot.forward_message(
                chat_id=group, message_thread_id=thread_id,
                from_chat_id=msg.chat_id, message_id=msg.message_id)
        except BadRequest as e:
            if str(e).lower() != "topic_closed":
                raise
            await ctx.bot.reopen_forum_topic(chat_id=group, message_thread_id=thread_id)
            await ctx.bot.forward_message(
                chat_id=group, message_thread_id=thread_id,
                from_chat_id=msg.chat_id, message_id=msg.message_id)

    async def _forward_album_to_topic(self, ctx, group, user, messages):
        thread_id = await self._ensure_topic(ctx, group, user)
        first = messages[0]
        await self._maybe_topic_reply_hint(ctx, group, thread_id, first)
        await self._maybe_forward_hint(ctx, group, first, thread_id=thread_id)
        try:
            copied = await ctx.bot.forward_messages(
                chat_id=group, message_thread_id=thread_id,
                from_chat_id=first.chat_id,
                message_ids=[m.message_id for m in messages])
        except BadRequest as e:
            if str(e).lower() != "topic_closed":
                raise
            await ctx.bot.reopen_forum_topic(chat_id=group, message_thread_id=thread_id)
            copied = await ctx.bot.forward_messages(
                chat_id=group, message_thread_id=thread_id,
                from_chat_id=first.chat_id,
                message_ids=[m.message_id for m in messages])
        return copied

    async def _admin_reply_dm(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg    = update.message
        target = self._resolve_target(update)
        mgid = getattr(msg, "media_group_id", None)
        if target is None and mgid:
            # Telegram 相册的后续分片可能不再携带 reply_to_message。
            buf = self._albums.get(mgid)
            if buf and "target" in buf and buf["messages"][0].chat_id == msg.chat_id:
                target = buf["target"]
        if target is None:
            # 未回复用户消息时：若发送的是媒体，回传 file_id，方便在 Web 后台配置封面/自动回复。
            # 向导会话（customize / 过滤词）由更低 group 的 handler 优先处理，此处不会抢占。
            from modules.customize_module import extract_media
            media_type, media_id = extract_media(msg)
            if media_type and media_id:
                await msg.reply_text(
                    "📎 *媒体 file_id（可粘贴到 Web 管理后台）*\n"
                    f"类型：`{media_type}`\n"
                    f"`{media_id}`\n\n"
                    "用于启动语封面、自动回复媒体、定时消息或群发图片。\n"
                    "若要回复用户，请「回复」某条用户消息。",
                    parse_mode="Markdown")
                return
            await msg.reply_text(
                "⚠️ 请「回复」某条用户消息来回复对应用户。\n"
                "💡 直接发送图片/视频可获取 file_id，用于后台媒体配置。\n"
                "可用指令：/ban /unban /info /stats /panel")
            return
        if mgid:
            self._buffer_admin_album(ctx, target, msg)
            return
        try:
            copied = await ctx.bot.copy_message(
                chat_id=target, from_chat_id=msg.chat_id, message_id=msg.message_id)
        except TelegramError as e:
            await msg.reply_text(f"❌ 发送失败：{e}\n（用户可能已停用或拉黑机器人）")
            return
        if copied:
            self._trust_human_reply(target, [msg])
        await self._ack(msg)

    # ── 群内话题消息（Topics 模式拥有者回复）────────────────

    async def on_group(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.message
        if msg is None or update.effective_user is None:
            return
        group = self._manage_group()
        if group is None or update.effective_chat.id != group:
            return
        if update.effective_user.is_bot:
            return
        thread_id = getattr(msg, "message_thread_id", None)
        if thread_id is None:
            return
        target = self.db.get_topic_user(self.tenant_id, thread_id)
        if target is None:
            return
        if self.db.is_banned(self.tenant_id, target):
            await msg.reply_text("⛔ 该用户已被封禁。")
            return

        # 拥有者发来的相册（媒体组）：聚合后整体回传给用户。
        if getattr(msg, "media_group_id", None):
            self._buffer_admin_album(ctx, target, msg)
            return

        try:
            copied = await ctx.bot.copy_message(
                chat_id=target, from_chat_id=msg.chat_id, message_id=msg.message_id)
        except TelegramError as e:
            await msg.reply_text(f"❌ 发送失败：{e}")
            return
        if copied:
            self._trust_human_reply(target, [msg])
        await self._ack(msg)

    def _buffer_admin_album(self, ctx, target, msg) -> None:
        mgid = msg.media_group_id
        buf = self._albums.get(mgid)
        if buf is None:
            buf = {"target": target, "messages": [], "task": None}
            self._albums[mgid] = buf
        buf["messages"].append(msg)
        if buf["task"] is not None:
            buf["task"].cancel()
        # 满员（达到 Telegram 相册上限）时立即 flush，否则重置防抖计时器。
        delay = 0.0 if len(buf["messages"]) >= self._album_max else self._album_delay
        buf["task"] = asyncio.create_task(self._flush_admin_album_later(ctx, mgid, delay))

    async def _flush_admin_album_later(self, ctx, mgid, delay: float = 0.0) -> None:
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            return
        buf = self._albums.pop(mgid, None)
        if not buf or not buf["messages"]:
            return
        target = buf["target"]
        messages = sorted(buf["messages"], key=lambda m: m.message_id)
        first = messages[0]

        async def _do_copy():
            return await ctx.bot.copy_messages(
                chat_id=target, from_chat_id=first.chat_id,
                message_ids=[m.message_id for m in messages])

        try:
            copied = await _do_copy()
        except TelegramError as e:
            logger.warning("管理员相册转发失败，2 秒后重试: %s", e)
            await asyncio.sleep(2)
            try:
                copied = await _do_copy()
            except TelegramError as e2:
                await first.reply_text(f"❌ 发送失败（已重试）：{e2}")
                return
        if copied:
            self._trust_human_reply(target, messages)
        if not copied or len(copied) != len(messages):
            await self._notify_incomplete_album(messages[-1], copied, len(messages))
            return
        await self._ack(messages[-1])

    @staticmethod
    async def _notify_incomplete_album(msg, copied, total) -> None:
        # Telegram 批量接口会跳过无法转发/复制的消息；不要假报整组成功或重发已送达部分。
        delivered = len(copied) if copied else 0
        try:
            await msg.reply_text(
                f"⚠️ 相册未全部发送（{delivered}/{total}）。请检查内容后补发未送达的媒体。")
        except TelegramError as e:
            logger.warning("发送相册不完整提示失败: %s", e)

    def _trust_human_reply(self, target, messages) -> None:
        """信任写入与投递重试隔离；普通群成员仍沿用原有中转行为。"""
        try:
            for msg in messages:
                sender = getattr(msg, "from_user", None)
                if (sender is None or getattr(sender, "is_bot", False)
                        or not self._is_admin(sender.id)):
                    return
            if not messages or self.db.is_banned(self.tenant_id, target):
                return
            trust_after_reply(self.db, self.tenant_id, target)
        except Exception:
            logger.exception("人工回复后的信任升级失败: tenant=%s user=%s", self.tenant_id, target)

    @staticmethod
    async def _ack(msg) -> None:
        try:
            await msg.set_reaction("👍")
        except (TelegramError, AttributeError):
            pass

    async def _notify_sent(self, ctx, msg) -> None:
        """用户消息成功转发后给出回执。

        • 若租户自定义了 ``received`` 文案：保持原行为（持久提示，不自动删除）。
        • 否则发送默认「已发送成功」轻提示，并在 ``_ack_delete_delay`` 秒后自动删除，
          保持用户对话整洁。
        """
        if self.received:
            try:
                await msg.reply_text(self.received)
            except TelegramError as e:
                logger.warning("发送回执失败: %s", e)
            return
        if not self.sent_ack:
            return
        try:
            sent = await msg.reply_text(self.sent_ack)
        except TelegramError as e:
            logger.warning("发送已送达提示失败: %s", e)
            return
        if sent is None or self._ack_delete_delay is None:
            return
        chat_id = getattr(sent, "chat_id", None)
        message_id = getattr(sent, "message_id", None)
        if chat_id is None or message_id is None:
            return
        # 保留任务引用，避免被垃圾回收而中断延时删除。
        tasks = self.__dict__.setdefault("_bg_tasks", set())
        task = asyncio.create_task(
            self._delete_later(ctx, chat_id, message_id, self._ack_delete_delay))
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    @staticmethod
    async def _delete_later(ctx, chat_id, message_id, delay: float) -> None:
        try:
            await asyncio.sleep(delay)
            await ctx.bot.delete_message(chat_id=chat_id, message_id=message_id)
        except (TelegramError, asyncio.CancelledError):
            pass
        except Exception as e:  # noqa: BLE001 — 删除失败不应影响主流程
            logger.debug("删除已送达提示失败: %s", e)
