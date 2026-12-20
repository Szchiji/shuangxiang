"""平台主机器人模块（机器人工厂）。

让任意用户通过指令用自己的 BotFather token 创建一个属于自己的双向私聊机器人：
  • /newbot <token>  —— 校验 token、登记并立即上线（也支持无参数引导态）
  • /mybots          —— 查看自己创建的机器人
  • /delbot <编号>   —— 停用并删除自己的机器人
新建的机器人会自动加载平台配置中的 tenant_modules（双向私聊 / 交互式自定义 / 自动回复）。

为了降低上手门槛并促进传播，本模块提供：
  • 内联按钮引导（如何创建 / 我的机器人 / 常见问题）；
  • 无参数引导态：发送 /newbot 后直接粘贴 Token 即可；
  • 创建成功后的新手引导与「分享我的机器人」按钮。
"""

import html
import json
import re
from urllib.parse import quote

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from core import ui
from core.base_module import BaseModule
from core.database import Database
from modules.customize_module import load_button_rows, parse_buttons

TOKEN_RE = re.compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")

# 平台级设置统一存于 tenant_kv 的 tenant_id=0 行（租户机器人共享同一数据库）。
PLATFORM_TID = 0
SK_PLATFORM_START_TEXT = "platform_start_text"          # 平台机器人自定义启动语
SK_PLATFORM_START_BTNS = "platform_start_buttons"       # 平台机器人启动语附加按钮(JSON)
SK_PLATFORM_BOT_USERNAME = "platform_bot_username"      # 超级管理员自定义的平台用户名
SK_PLATFORM_BOT_USERNAME_AUTO = "platform_bot_username_auto"  # 启动时自动探测的平台用户名


def platform_footer_username(db: Database) -> str:
    """返回要展示在租户启动信息底部的平台机器人用户名（去掉 @，可能为空）。

    优先使用超级管理员自定义值，其次回退到启动时自动探测到的真实用户名。
    """
    name = (db.get_setting(PLATFORM_TID, SK_PLATFORM_BOT_USERNAME, "")
            or db.get_setting(PLATFORM_TID, SK_PLATFORM_BOT_USERNAME_AUTO, "")
            or "")
    return name.lstrip("@").strip()

START_TEXT = (
    ui.section(
        "双向私聊机器人 · 工厂", emoji="🤖") + "\n\n"
    "用你自己的机器人 Token，几秒钟创建一个属于你的双向私聊机器人，"
    "支持 Topics 管理、自动回复与过滤、菜单、表单、数字商店等。\n\n"
    "点击下方按钮开始，或直接发送 `/newbot <你的Token>`。"
)

HELP_CREATE_TEXT = (
    ui.section("如何创建你的机器人", emoji="📖") + "\n\n"
    "1️⃣ 打开 @BotFather，发送 /newbot 创建机器人，复制它给你的 *Token*\n"
    "（形如 `123456:ABC-DEF1234ghIkl...`）\n"
    "2️⃣ 回到这里发送：`/newbot <你的Token>`\n"
    "   也可以先发送 /newbot，再把 Token 直接粘贴发过来。\n"
    "3️⃣ 创建成功后打开你的机器人，给它发 /start 即可开始使用。"
)

FAQ_TEXT = (
    ui.section("常见问题", emoji="❓") + "\n\n"
    "• *Token 在哪拿？* 找 @BotFather 创建机器人后会发给你。\n"
    "• *提示 Token 已被使用？* 同一个 Token 只能创建一个机器人，"
    "请到 @BotFather 用 /token 重置或换一个机器人。\n"
    "• *启动失败？* 多为 Token 失效或网络波动，稍后重试或更换 Token。\n"
    "• *如何多管理员协作？* 在你的机器人里使用 /setgroup 启用 Topics 模式。\n"
    "• *如何删除机器人？* 发送 /mybots，点击对应机器人的 🗑 删除按钮即可。"
)


def _botfather_button() -> InlineKeyboardButton:
    return InlineKeyboardButton("➡️ 打开 @BotFather", url="https://t.me/BotFather")


def _default_start_buttons() -> list:
    return [
        [InlineKeyboardButton("🪄 创建我的机器人", callback_data="pf:newbot")],
        [InlineKeyboardButton("📖 如何创建", callback_data="pf:create")],
        [InlineKeyboardButton("🤖 我的机器人", callback_data="pf:mybots")],
        [InlineKeyboardButton("❓ 常见问题", callback_data="pf:faq")],
    ]


# ── 底部键盘菜单（持久 ReplyKeyboard）──────────────────────────
# 与主页内联按钮对应，让用户无需记忆指令即可在输入框下方快速操作。
MENU_NEWBOT = "🪄 创建机器人"
MENU_MYBOTS = "🤖 我的机器人"
MENU_CREATE = "📖 如何创建"
MENU_FAQ    = "❓ 常见问题"
MENU_HOME   = "🏠 主菜单"
MENU_ADMIN  = "⚙️ 平台设置"

# 底部菜单按钮文字 → 对应页面动作（与 on_callback 的 action 命名保持一致）。
_MENU_ACTIONS = {
    MENU_NEWBOT: "newbot",
    MENU_MYBOTS: "mybots",
    MENU_CREATE: "create",
    MENU_FAQ:    "faq",
    MENU_HOME:   "home",
    MENU_ADMIN:  "admin",
}


def _reply_keyboard(is_super_admin: bool = False) -> ReplyKeyboardMarkup:
    """构建平台机器人输入框下方的持久底部菜单。超级管理员额外显示「平台设置」。"""
    rows = [
        [KeyboardButton(MENU_NEWBOT), KeyboardButton(MENU_MYBOTS)],
        [KeyboardButton(MENU_CREATE), KeyboardButton(MENU_FAQ)],
    ]
    if is_super_admin:
        rows.append([KeyboardButton(MENU_HOME), KeyboardButton(MENU_ADMIN)])
    else:
        rows.append([KeyboardButton(MENU_HOME)])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True)


def _help_create_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_botfather_button()],
        [InlineKeyboardButton("🪄 我已拿到 Token，去创建", callback_data="pf:newbot")],
        [InlineKeyboardButton("⬅️ 返回", callback_data="pf:home")],
    ])


def _back_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("⬅️ 返回", callback_data="pf:home")],
    ])


def _await_token_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [_botfather_button()],
        [InlineKeyboardButton("⬅️ 返回", callback_data="pf:home")],
    ])


def _share_keyboard(username: str) -> InlineKeyboardMarkup:
    """生成「分享我的机器人」按钮（Telegram 转发卡片深链）。"""
    bot_url = f"https://t.me/{username}"
    text = quote(f"快来用我的机器人 @{username} 联系我吧！")
    share_url = f"https://t.me/share/url?url={quote(bot_url)}&text={text}"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔗 打开机器人", url=bot_url)],
        [InlineKeyboardButton("📣 分享我的机器人", url=share_url)],
    ])


class PlatformModule(BaseModule):

    def setup(self, app: Application) -> None:
        self.db = Database()
        self.super_admin = int(self.config["bot"]["admin_id"])
        app.add_handler(CommandHandler("start", self.cmd_start))
        app.add_handler(CommandHandler("help", self.cmd_start))
        app.add_handler(CommandHandler("newbot", self.cmd_newbot))
        app.add_handler(CommandHandler("mybots", self.cmd_mybots))
        app.add_handler(CommandHandler("delbot", self.cmd_delbot))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CallbackQueryHandler(self.on_callback, pattern=r"^pf:"))
        # 无参数引导态：用户发送 /newbot 后，直接粘贴的 Token 文本由此捕获。
        app.add_handler(MessageHandler(
            filters.ChatType.PRIVATE & filters.TEXT & ~filters.COMMAND,
            self.on_text), group=9)

    def _is_super_admin(self, uid: int) -> bool:
        return uid == self.super_admin

    async def cmd_cancel(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        cleared = ctx.user_data.pop("pf_admin_flow", None) is not None
        if ctx.chat_data.pop("awaiting_token", None):
            cleared = True
        if cleared:
            await update.effective_message.reply_text("已取消当前操作。")

    def _start_text(self) -> str:
        return self.db.get_setting(
            PLATFORM_TID, SK_PLATFORM_START_TEXT, "") or START_TEXT

    def _home_markup(self, user_id: int | None = None) -> InlineKeyboardMarkup:
        """平台启动面板：内置按钮 + 超级管理员自定义的附加按钮（及管理入口）。"""
        rows = _default_start_buttons()
        rows += load_button_rows(self.db, PLATFORM_TID, SK_PLATFORM_START_BTNS)
        if user_id is not None and self._is_super_admin(user_id):
            rows.append([InlineKeyboardButton(
                "⚙️ 平台设置", callback_data="pf:admin")])
        return InlineKeyboardMarkup(rows)

    async def cmd_start(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.chat_data.pop("awaiting_token", None)
        ctx.user_data.pop("pf_admin_flow", None)
        u = update.effective_user
        self.db.upsert_user(u.id, u.username or "", u.full_name)
        await update.message.reply_text(
            self._start_text(), parse_mode="Markdown",
            reply_markup=self._home_markup(u.id))
        # 安装/刷新输入框下方的持久底部菜单（独立一条消息，因每条消息只能携带一种键盘）。
        await update.message.reply_text(
            "📋 底部菜单已就绪，点击下方按钮即可快速操作 👇",
            reply_markup=_reply_keyboard(self._is_super_admin(u.id)))

    # ── 内联按钮回调 ────────────────────────────────────────

    async def on_callback(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        q = update.callback_query
        action = q.data.split(":", 1)[1]
        if action in {"home", "create", "faq", "mybots", "newbot"}:
            ctx.chat_data.pop("awaiting_token", None)
            ctx.user_data.pop("pf_admin_flow", None)
        if action == "home":
            await q.answer()
            ctx.chat_data["awaiting_token"] = False
            ctx.user_data.pop("pf_admin_flow", None)
            await q.edit_message_text(
                self._start_text(), parse_mode="Markdown",
                reply_markup=self._home_markup(q.from_user.id))
        elif action == "create":
            await q.answer()
            await q.edit_message_text(
                HELP_CREATE_TEXT, parse_mode="Markdown",
                reply_markup=_help_create_keyboard())
        elif action == "faq":
            await q.answer()
            await q.edit_message_text(
                FAQ_TEXT, parse_mode="Markdown", reply_markup=_back_keyboard())
        elif action == "mybots":
            await q.answer()
            text, markup = self._mybots_view(q.from_user.id)
            await q.edit_message_text(
                text, parse_mode="HTML", reply_markup=markup)
        elif action.startswith("delask:"):
            await self._on_delete_ask(q, action)
        elif action.startswith("delyes:"):
            await self._on_delete_confirm(q, ctx, action)
        elif action == "newbot":
            await q.answer()
            ctx.chat_data["awaiting_token"] = True
            await q.edit_message_text(
                "🪄 请把从 @BotFather 拿到的 *Token* 直接发给我即可。\n"
                "（形如 `123456:ABC-DEF1234ghIkl...`）",
                parse_mode="Markdown", reply_markup=_await_token_keyboard())
        elif action.startswith("admin"):
            await self._on_admin(q, ctx, action)
        else:
            await q.answer()

    # ── 平台设置（仅超级管理员）─────────────────────────────

    def _admin_markup(self) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup([
            [InlineKeyboardButton("✏️ 自定义启动信息", callback_data="pf:admin:text")],
            [InlineKeyboardButton("🔘 启动信息按钮", callback_data="pf:admin:btns")],
            [InlineKeyboardButton("🏷 平台用户名（租户底部署名）",
                                  callback_data="pf:admin:uname")],
            [InlineKeyboardButton("🏥 租户健康", callback_data="pf:admin:health")],
            [InlineKeyboardButton("⬅️ 返回", callback_data="pf:home")],
        ])

    def _admin_text(self) -> str:
        btn_rows = load_button_rows(self.db, PLATFORM_TID, SK_PLATFORM_START_BTNS)
        btns = "、".join(b.text for row in btn_rows for b in row) or "（无）"
        custom = self.db.get_setting(PLATFORM_TID, SK_PLATFORM_START_TEXT, "")
        uname = platform_footer_username(self.db)
        uname_line = f"@{html.escape(uname)}" if uname else "（未设置）"
        stats = self.db.platform_stats()
        return (
            ui.section("平台设置", emoji="⚙️", html=True) + "\n\n"
            f"启动信息：{'已自定义' if custom else '默认'}\n"
            f"启动按钮：{html.escape(btns)}\n"
            f"平台用户名：{uname_line}\n"
            f"──────────────\n"
            f"租户：{stats['tenants_total']}（活跃 {stats['tenants_active']} / "
            f"异常 {stats['tenants_unhealthy']}）\n"
            f"终端用户合计：{stats['users_total']}")

    def _health_text(self) -> str:
        stats = self.db.platform_stats()
        rows, _total = self.db.list_platform_tenants(limit=15, offset=0)
        lines = []
        for r in rows:
            uname = r["bot_username"] or r["bot_name"] or f"#{r['id']}"
            flag = "✅" if r["is_active"] and not r["last_error"] else (
                "⏸" if not r["is_active"] else "⚠️")
            err = f" · {r['last_error']}" if r["last_error"] else ""
            lines.append(
                f"{flag} #{r['id']} @{html.escape(str(uname))} "
                f"用户{r['user_count'] or 0}{html.escape(err[:60])}")
        body = "\n".join(lines) if lines else "暂无租户。"
        return (
            ui.section("租户健康", emoji="🏥", html=True) + "\n\n"
            f"活跃 {stats['tenants_active']} / 停用 {stats['tenants_inactive']} / "
            f"异常 {stats['tenants_unhealthy']}\n"
            f"──────────────\n"
            f"{body}\n\n"
            "（仅展示最近 15 个；完整列表见 Web 平台 API）")

    async def _on_admin(self, q, ctx, action: str) -> None:
        if not self._is_super_admin(q.from_user.id):
            await q.answer("仅平台超级管理员可用。", show_alert=True)
            return
        ctx.chat_data.pop("awaiting_token", None)
        ctx.user_data.pop("pf_admin_flow", None)
        if action == "admin":
            ctx.user_data.pop("pf_admin_flow", None)
            await q.answer()
            await q.edit_message_text(
                self._admin_text(), parse_mode="HTML",
                reply_markup=self._admin_markup())
        elif action == "admin:text":
            ctx.user_data["pf_admin_flow"] = "text"
            await q.answer()
            cur = self.db.get_setting(
                PLATFORM_TID, SK_PLATFORM_START_TEXT, "") or "（未设置，使用默认）"
            await q.edit_message_text(
                "✏️ <b>自定义启动信息</b>\n\n请发送新的启动信息文本。\n\n"
                f"当前：\n{html.escape(cur)}\n\n发送 /cancel 取消。",
                parse_mode="HTML")
        elif action == "admin:btns":
            ctx.user_data["pf_admin_flow"] = "btns"
            await q.answer()
            await q.edit_message_text(
                "🔘 *设置启动信息按钮*\n\n每行一个或多个按钮，格式：\n`按钮文字 - 链接`\n\n"
                "例如：\n`官方频道 - https://t.me/yourchannel`\n\n"
                "💡 用 `&&` 可在一行放多个按钮：\n`频道 - https://t.me/a && 客服 - https://t.me/b`\n\n"
                "发送「清空」可移除全部自定义按钮，发送 /cancel 取消。",
                parse_mode="Markdown")
        elif action == "admin:uname":
            ctx.user_data["pf_admin_flow"] = "uname"
            await q.answer()
            await q.edit_message_text(
                "🏷 *平台用户名*\n\n该用户名会显示在每个租户机器人启动信息的最下方。\n"
                "请发送平台机器人的用户名（可带或不带 @）。\n\n"
                "发送「清空」可恢复为自动探测的真实用户名，发送 /cancel 取消。",
                parse_mode="Markdown")
        elif action == "admin:health":
            ctx.user_data.pop("pf_admin_flow", None)
            await q.answer()
            await q.edit_message_text(
                self._health_text(), parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🔄 刷新", callback_data="pf:admin:health")],
                    [InlineKeyboardButton("⬅️ 返回平台设置", callback_data="pf:admin")],
                ]))
        else:
            await q.answer()

    # ── 无参数引导态：粘贴 Token ─────────────────────────────

    async def on_text(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        text = (update.message.text or "").strip()
        # 底部菜单按钮优先处理：点击即跳转对应页面，并清理进行中的引导态。
        action = _MENU_ACTIONS.get(text)
        if action:
            ctx.chat_data["awaiting_token"] = False
            ctx.user_data.pop("pf_admin_flow", None)
            if action == "admin" and not self._is_super_admin(
                    update.effective_user.id):
                action = "home"
            await self._send_menu_page(update, ctx, action)
            return
        flow = ctx.user_data.get("pf_admin_flow")
        if flow and self._is_super_admin(update.effective_user.id):
            await self._handle_admin_input(update, ctx, flow)
            return
        if not ctx.chat_data.get("awaiting_token"):
            return
        token = text
        if not TOKEN_RE.match(token):
            return  # 非 Token 文本，忽略，等待用户重新发送或使用按钮
        ctx.chat_data["awaiting_token"] = False
        await self._create_bot(update, ctx, token)

    async def _send_menu_page(self, update: Update,
                              ctx: ContextTypes.DEFAULT_TYPE, action: str) -> None:
        """底部菜单按钮对应的页面，复用主页 / 我的机器人 / 帮助 / 设置等视图。"""
        msg = update.message
        uid = update.effective_user.id
        if action == "newbot":
            ctx.chat_data["awaiting_token"] = True
            await msg.reply_text(
                "🪄 请把从 @BotFather 拿到的 *Token* 直接发给我即可。\n"
                "（形如 `123456:ABC-DEF1234ghIkl...`）",
                parse_mode="Markdown", reply_markup=_await_token_keyboard())
        elif action == "mybots":
            mtext, markup = self._mybots_view(uid)
            await msg.reply_text(mtext, parse_mode="HTML", reply_markup=markup)
        elif action == "create":
            await msg.reply_text(
                HELP_CREATE_TEXT, parse_mode="Markdown",
                reply_markup=_help_create_keyboard())
        elif action == "faq":
            await msg.reply_text(
                FAQ_TEXT, parse_mode="Markdown", reply_markup=_back_keyboard())
        elif action == "admin":
            await msg.reply_text(
                self._admin_text(), parse_mode="HTML",
                reply_markup=self._admin_markup())
        else:  # home
            await msg.reply_text(
                self._start_text(), parse_mode="Markdown",
                reply_markup=self._home_markup(uid))

    async def _handle_admin_input(self, update: Update,
                                  ctx: ContextTypes.DEFAULT_TYPE, flow: str) -> None:
        ctx.user_data.pop("pf_admin_flow", None)
        text = (update.message.text or "").strip()
        back = InlineKeyboardMarkup(
            [[InlineKeyboardButton("⬅️ 返回平台设置", callback_data="pf:admin")]])
        if flow == "text":
            if not text:
                await update.message.reply_text(
                    "⚠️ 启动信息不能为空，已取消。", reply_markup=back)
                return
            self.db.set_setting(PLATFORM_TID, SK_PLATFORM_START_TEXT, text)
            await update.message.reply_text("✅ 启动信息已更新。", reply_markup=back)
        elif flow == "btns":
            if text == "清空":
                self.db.set_setting(PLATFORM_TID, SK_PLATFORM_START_BTNS, "")
                await update.message.reply_text(
                    "✅ 已清空启动信息按钮。", reply_markup=back)
                return
            rows = parse_buttons(text)
            if not rows:
                await update.message.reply_text(
                    "⚠️ 未识别到有效按钮（格式：文字 - 链接，链接需以 http/https 开头），已取消。",
                    reply_markup=back)
                return
            self.db.set_setting(PLATFORM_TID, SK_PLATFORM_START_BTNS,
                                json.dumps(rows, ensure_ascii=False))
            await update.message.reply_text(
                f"✅ 已设置 {sum(len(r) for r in rows)} 个启动信息按钮。",
                reply_markup=back)
        elif flow == "uname":
            if text == "清空":
                self.db.set_setting(PLATFORM_TID, SK_PLATFORM_BOT_USERNAME, "")
                await update.message.reply_text(
                    "✅ 已恢复为自动探测的平台用户名。", reply_markup=back)
                return
            uname = text.lstrip("@").strip()
            if not uname:
                await update.message.reply_text(
                    "⚠️ 用户名不能为空，已取消。", reply_markup=back)
                return
            self.db.set_setting(PLATFORM_TID, SK_PLATFORM_BOT_USERNAME, uname)
            await update.message.reply_text(
                f"✅ 平台用户名已设置为 @{uname}。", reply_markup=back)

    # ── 创建机器人 ──────────────────────────────────────────

    async def cmd_newbot(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.chat_data.pop("awaiting_token", None)
        ctx.user_data.pop("pf_admin_flow", None)
        u = update.effective_user
        self.db.upsert_user(u.id, u.username or "", u.full_name)

        token = (ctx.args[0].strip() if ctx.args else "")
        if not token:
            # 无参数 → 进入引导态，等待用户粘贴 Token
            ctx.chat_data["awaiting_token"] = True
            await update.message.reply_text(
                "🪄 请把从 @BotFather 拿到的 *Token* 直接发给我即可。\n"
                "（形如 `123456:ABC-DEF1234ghIkl...`）",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[_botfather_button()]]))
            return
        await self._create_bot(update, ctx, token)

    async def _create_bot(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE,
                          token: str) -> None:
        u = update.effective_user
        if not TOKEN_RE.match(token):
            await update.message.reply_text(
                "⚠️ Token 格式不正确。它应形如 `123456:ABC-DEF...`，"
                "请从 @BotFather 复制完整 Token 后重试。",
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup([[_botfather_button()]]))
            return
        if self.db.get_tenant_by_token(token):
            await update.message.reply_text(
                "⚠️ 该 Token 已被使用。每个 Token 只能创建一个机器人，"
                "请到 @BotFather 用 /token 重置，或换一个机器人后重试。",
                reply_markup=InlineKeyboardMarkup([[_botfather_button()]]))
            return

        tm = ctx.application.bot_data.get("tenant_manager")
        if tm is None:
            await update.message.reply_text("❌ 创建服务暂不可用，请稍后重试。")
            return
        await update.message.reply_text("⏳ 正在校验 Token 并启动你的机器人...")
        try:
            me = await tm.validate_token(token)
        except Exception:
            await update.message.reply_text(
                "❌ Token 无效或无法连接 Telegram。\n"
                "请检查：① Token 是否完整复制；② 该机器人是否未被删除；"
                "③ 稍后重试。",
                reply_markup=InlineKeyboardMarkup([[_botfather_button()]]))
            return

        tid = self.db.add_tenant(
            token, u.id, bot_id=me.id,
            bot_username=me.username or "", bot_name=me.full_name or "")
        tenant = self.db.get_tenant(tid)
        try:
            ok = await tm.start_tenant(tenant)
        except Exception:
            # 模块加载等非 Telegram 异常也可能中断启动；不保留虚假的活跃状态。
            self.db.deactivate_tenant(tid)
            try:
                await tm.stop_tenant(tid)
            except Exception:
                pass  # 保留停用记录，仍可通过 /mybots 管理。
            ok = False
        if ok:
            uname = me.username or ""
            bot_link = f"https://t.me/{uname}"
            uname_html = html.escape(uname)
            await update.message.reply_text(
                f'✅ <b>创建成功！</b> 你的机器人：<a href="{bot_link}">@{uname_html}</a>\n\n'
                "🚀 <b>接下来三步上手：</b>\n"
                f'1️⃣ 点击上方链接打开 <a href="{bot_link}">@{uname_html}</a>，'
                "发送 <code>/start</code> 测试收发\n"
                "2️⃣ 发送 <code>/settings</code> 打开设置面板：自定义启动语、按钮、"
                "自动回复与强制订阅\n"
                "3️⃣ 发送 <code>/broadcast</code> 可一键群发给全部用户\n\n"
                "💡 进阶：把我加入论坛群后发送 <code>/setgroup</code> 可启用 Topics 多人协作。\n"
                "把机器人分享给朋友，让更多人来联系你 👇",
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=_share_keyboard(uname))
        else:
            self.db.deactivate_tenant(tid)
            await update.message.reply_text(
                "❌ 机器人启动失败，已停用。请在 /mybots 中删除该记录后重试，或更换 Token。",
                reply_markup=InlineKeyboardMarkup([[_botfather_button()]]))

    # ── 我的机器人 ──────────────────────────────────────────

    @staticmethod
    def _tenant_label(tenant) -> str:
        """机器人的友好名称：优先 @用户名，其次显示名，最后兜底文案。"""
        if tenant is None:
            return "该机器人"
        username = tenant["bot_username"] or ""
        if username:
            return f"@{username}"
        return tenant["bot_name"] or "该机器人"

    def _mybots_view(self, user_id: int):
        rows = self.db.get_user_tenants(user_id)
        if not rows:
            return (
                "你还没有机器人。点击下方按钮，几秒钟创建你的第一个机器人 👇",
                InlineKeyboardMarkup([
                    [InlineKeyboardButton("➕ 创建我的机器人", callback_data="pf:newbot")],
                    [InlineKeyboardButton("📖 如何创建", callback_data="pf:create")],
                ]),
            )
        lines = [
            f"#{r['id']}. @{html.escape(r['bot_username'] or '')}"
            f"（{html.escape(r['bot_name'] or '')}）"
            f"{' · 已停用' if not r['is_active'] else ''}"
            for r in rows
        ]
        buttons = []
        for r in rows:
            row = []
            if r["bot_username"]:
                row.append(InlineKeyboardButton(
                    f"📣 分享 @{r['bot_username']}",
                    url=f"https://t.me/{r['bot_username']}"))
            row.append(InlineKeyboardButton(
                f"🗑 删除 {self._tenant_label(r)}", callback_data=f"pf:delask:{r['id']}"))
            buttons.append(row)
        buttons.append(
            [InlineKeyboardButton("➕ 再创建一个", callback_data="pf:newbot")])
        return (
            ui.header("我的机器人", emoji="🤖", html=True) + "\n"
            + "\n".join(lines)
            + "\n\n点击 🗑 删除按钮即可移除对应机器人。",
            InlineKeyboardMarkup(buttons),
        )

    def _delete_confirm_view(self, tid: int, label: str | None = None):
        label = label or self._tenant_label(self.db.get_tenant(tid))
        return (
            f"⚠️ 确认删除机器人 {label}？此操作不可恢复，"
            "机器人将立即下线且其数据会被清除。",
            InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ 确认删除",
                                      callback_data=f"pf:delyes:{tid}")],
                [InlineKeyboardButton("⬅️ 取消", callback_data="pf:mybots")],
            ]),
        )

    async def _delete_tenant(self, ctx: ContextTypes.DEFAULT_TYPE,
                             tid: int) -> None:
        tm = ctx.application.bot_data.get("tenant_manager")
        if tm:
            await tm.stop_tenant(tid)
        self.db.delete_tenant(tid)

    async def _on_delete_ask(self, q, action: str) -> None:
        tid = int(action.split(":", 1)[1])
        tenant = self.db.get_tenant(tid)
        if not tenant or tenant["owner_user_id"] != q.from_user.id:
            await q.answer("未找到该机器人，或它不属于你。", show_alert=True)
            return
        await q.answer()
        text, markup = self._delete_confirm_view(tid, self._tenant_label(tenant))
        await q.edit_message_text(text, reply_markup=markup)

    async def _on_delete_confirm(self, q, ctx: ContextTypes.DEFAULT_TYPE,
                                 action: str) -> None:
        tid = int(action.split(":", 1)[1])
        tenant = self.db.get_tenant(tid)
        if not tenant or tenant["owner_user_id"] != q.from_user.id:
            await q.answer("未找到该机器人，或它不属于你。", show_alert=True)
            return
        await q.answer()
        label = self._tenant_label(tenant)
        try:
            await self._delete_tenant(ctx, tid)
        except Exception:
            await q.edit_message_text(
                "❌ 删除失败，请稍后重试。", reply_markup=_back_keyboard())
            return
        text, markup = self._mybots_view(q.from_user.id)
        await q.edit_message_text(
            f"✅ 已删除机器人 {html.escape(label)}。\n\n" + text,
            parse_mode="HTML", reply_markup=markup)

    async def cmd_mybots(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.chat_data.pop("awaiting_token", None)
        ctx.user_data.pop("pf_admin_flow", None)
        text, markup = self._mybots_view(update.effective_user.id)
        await update.message.reply_text(
            text, parse_mode="HTML", reply_markup=markup)

    async def cmd_delbot(self, update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        if not ctx.args or not ctx.args[0].isdigit():
            await update.message.reply_text("请在 /mybots 里点击 🗑 删除按钮来移除机器人。")
            return
        tid    = int(ctx.args[0])
        tenant = self.db.get_tenant(tid)
        if not tenant or tenant["owner_user_id"] != update.effective_user.id:
            await update.message.reply_text("⚠️ 未找到该机器人，或它不属于你。")
            return
        label = self._tenant_label(tenant)
        try:
            await self._delete_tenant(ctx, tid)
        except Exception:
            await update.message.reply_text("❌ 删除失败，请稍后重试。")
            return
        await update.message.reply_text(f"✅ 已删除机器人 {label}。")
