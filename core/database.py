import json
import logging
import sqlite3
import threading
from contextlib import contextmanager

logger = logging.getLogger("shuangxiang.db")

# 新建/存量租户默认预置的过滤词（常见博彩/广告推广用语），降低管理员从零维护词库的成本。
# 均为 contains（大小写不敏感子串）匹配，管理员可用 /filter_del 按需删除。
DEFAULT_FILTER_KEYWORDS = [
    "菠菜", "博彩", "赌场", "老虎机", "PC28", "北京28", "幸运28",
    "彩票", "德州扑克", "百家乐", "首充", "首存", "反水", "返水",
    "上分", "包赢", "代理加盟", "招代理",
]

# 标记某租户是否已完成默认过滤词预置（防止重复插入 / 用户删除后被再次插入）。
_SK_DEFAULT_FILTERS_SEEDED = "default_filters_seeded"


class Database:
    """SQLite 单例。承载多租户机器人平台的全部数据。

    平台级： users
    租户级（均按 tenant_id 隔离）：
      • tenants        —— 用户创建的机器人
      • tenant_users   —— 各机器人下的终端用户（封禁状态等）
      • tenant_settings—— 各机器人设置（Topics 管理群等）
      • message_map    —— 「管理员侧消息 → 原始用户」映射
      • topic_map      —— 「论坛话题(thread) ↔ 用户」映射
      • auto_replies / filters        —— 自动回复 / 关键词过滤
      • scheduled_messages            —— 定时消息（定时发送到群组/频道）
    """

    _instance = None
    _lock = threading.Lock()

    def __new__(cls, db_path: str = "bot.db"):
        with cls._lock:
            if cls._instance is None:
                db = super().__new__(cls)
                db._db_path = db_path
                db._local = threading.local()
                try:
                    db._init_pragmas()
                    db._init_db()
                    db._migrate()
                    db._init_indexes()
                    db._seed_default_filters_for_all_tenants()
                except BaseException:
                    db.close()
                    raise
                cls._instance = db
        return cls._instance

    @contextmanager
    def _conn(self):
        """热路径每线程只保留一个空闲连接。不缓存权限、用户或配置数据。

        租出时立即移出空闲槽，嵌套使用不能提交外层事务。禁止在事务内 await。
        """
        conn = getattr(self._local, 'idle', None)
        self._local.idle = None
        try:
            if conn is None:
                conn = sqlite3.connect(self._db_path, timeout=30.0)
                conn.row_factory = sqlite3.Row
                conn.execute('PRAGMA foreign_keys=ON')
            with conn:  # 正常提交，异常/取消时回滚
                yield conn
        except BaseException:
            if conn is not None:
                conn.close()
            raise
        if self._local.idle is None:
            self._local.idle = conn
        else:
            conn.close()

    def close(self):
        """释放当前线程的空闲连接；下次访问时会重建。"""
        conn = getattr(self._local, 'idle', None)
        if conn is not None:
            self._local.idle = None
            conn.close()

    def _init_pragmas(self) -> None:
        """开启 WAL 等持久化 PRAGMA（WAL 为数据库级设置，仅需设置一次）。"""
        try:
            conn = sqlite3.connect(self._db_path, timeout=30.0)
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.commit()
            finally:
                conn.close()
        except sqlite3.Error as e:
            logger.warning("设置 WAL PRAGMA 失败: %s", e)

    def _init_db(self) -> None:
        with self._conn() as c:
            c.executescript("""
                CREATE TABLE IF NOT EXISTS users (
                    id        INTEGER PRIMARY KEY, username TEXT,
                    full_name TEXT,
                    joined_at TEXT DEFAULT (datetime('now')),
                    last_seen TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS tenants (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    token         TEXT NOT NULL UNIQUE,
                    bot_id        INTEGER,
                    bot_username  TEXT,
                    bot_name      TEXT,
                    owner_user_id INTEGER NOT NULL,
                    is_active     INTEGER DEFAULT 1,
                    created_at    TEXT DEFAULT (datetime('now')),
                    last_error    TEXT DEFAULT '',
                    last_health_at TEXT
                );
                CREATE TABLE IF NOT EXISTS tenant_settings (
                    tenant_id    INTEGER PRIMARY KEY,
                    manage_group INTEGER,
                    welcome      TEXT
                );
                CREATE TABLE IF NOT EXISTS tenant_users (
                    tenant_id INTEGER NOT NULL,
                    user_id   INTEGER NOT NULL,
                    username  TEXT,
                    full_name TEXT,
                    is_banned INTEGER DEFAULT 0,
                    joined_at TEXT DEFAULT (datetime('now')),
                    last_seen TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (tenant_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS message_map (
                    tenant_id    INTEGER NOT NULL DEFAULT 0,
                    admin_msg_id INTEGER NOT NULL,
                    user_id      INTEGER NOT NULL,
                    user_msg_id  INTEGER,
                    created_at   TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (tenant_id, admin_msg_id)
                );
                CREATE TABLE IF NOT EXISTS topic_map (
                    tenant_id INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    user_id   INTEGER NOT NULL,
                    PRIMARY KEY (tenant_id, thread_id)
                );
                CREATE TABLE IF NOT EXISTS archived_topics (
                    tenant_id INTEGER NOT NULL,
                    group_id  INTEGER NOT NULL,
                    thread_id INTEGER NOT NULL,
                    user_id   INTEGER NOT NULL,
                    PRIMARY KEY (tenant_id, group_id, thread_id)
                );
                CREATE TABLE IF NOT EXISTS auto_replies (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id  INTEGER NOT NULL,
                    keyword    TEXT NOT NULL,
                    reply      TEXT NOT NULL,
                    match_type TEXT DEFAULT 'contains',
                    stop       INTEGER DEFAULT 0,
                    buttons    TEXT DEFAULT '',
                    media_type TEXT DEFAULT '',
                    media_id   TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    updated_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS filters (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id  INTEGER NOT NULL,
                    keyword    TEXT NOT NULL,
                    match_type TEXT DEFAULT 'contains'
                );
                CREATE TABLE IF NOT EXISTS tenant_kv (
                    tenant_id INTEGER NOT NULL,
                    key       TEXT NOT NULL,
                    value     TEXT,
                    PRIMARY KEY (tenant_id, key)
                );
                CREATE TABLE IF NOT EXISTS banned_bots (
                    tenant_id  INTEGER NOT NULL,
                    bot_id     INTEGER NOT NULL,
                    username   TEXT,
                    banned_at  TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (tenant_id, bot_id)
                );
                CREATE TABLE IF NOT EXISTS intercept_logs (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id        INTEGER NOT NULL,
                    user_id          INTEGER,
                    username         TEXT,
                    full_name        TEXT,
                    reason           TEXT NOT NULL,
                    rule             TEXT DEFAULT '',
                    message_summary  TEXT DEFAULT '',
                    via_bot_id       INTEGER,
                    via_bot_username TEXT DEFAULT '',
                    auto_banned      INTEGER DEFAULT 0,
                    created_at       TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS guard_users (
                    tenant_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    verified INTEGER DEFAULT 0, trusted INTEGER DEFAULT 0,
                    restricted_until INTEGER DEFAULT 0, attempts INTEGER DEFAULT 0,
                    challenge TEXT DEFAULT '', expires INTEGER DEFAULT 0,
                    quota TEXT DEFAULT '[]', reason TEXT DEFAULT '', score INTEGER DEFAULT 0,
                    updated INTEGER DEFAULT 0, PRIMARY KEY (tenant_id, user_id)
                );
                CREATE INDEX IF NOT EXISTS idx_guard_recent ON guard_users(tenant_id, updated DESC);
                CREATE TABLE IF NOT EXISTS guard_daily (
                    tenant_id INTEGER PRIMARY KEY, day TEXT NOT NULL, events INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS scheduled_messages (
                    id               INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id        INTEGER NOT NULL,
                    target_type      TEXT NOT NULL DEFAULT 'group',
                    target_chat_id   TEXT NOT NULL,
                    target_name      TEXT DEFAULT '',
                    msg_type         TEXT NOT NULL DEFAULT 'text',
                    content          TEXT DEFAULT '',
                    media_id         TEXT DEFAULT '',
                    buttons          TEXT DEFAULT '',
                    remark           TEXT DEFAULT '',
                    interval_minutes INTEGER NOT NULL DEFAULT 60,
                    repeat           INTEGER NOT NULL DEFAULT 1,
                    delete_previous  INTEGER NOT NULL DEFAULT 0,
                    enabled          INTEGER NOT NULL DEFAULT 1,
                    start_at         TEXT,
                    next_run_at      TEXT,
                    last_message_id  INTEGER,
                    last_sent_at     TEXT,
                    created_at       TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS quick_replies (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id  INTEGER NOT NULL,
                    title      TEXT NOT NULL,
                    content    TEXT NOT NULL,
                    sort_order INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS tenant_staff (
                    tenant_id  INTEGER NOT NULL,
                    user_id    INTEGER NOT NULL,
                    role       TEXT NOT NULL DEFAULT 'support',
                    username   TEXT DEFAULT '',
                    full_name  TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now')),
                    PRIMARY KEY (tenant_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS audit_logs (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id  INTEGER NOT NULL,
                    actor_id   INTEGER,
                    action     TEXT NOT NULL,
                    detail     TEXT DEFAULT '',
                    created_at TEXT DEFAULT (datetime('now'))
                );
            """)
        logger.info("数据库初始化完成 (db=%s)", self._db_path)

    def _init_indexes(self) -> None:
        """在 _migrate() 之后创建高频查询索引（幂等，可重复执行）。

        须在迁移完成后执行，避免旧 schema 缺少目标列时报错。
        """
        try:
            with self._conn() as c:
                c.executescript("""
                    CREATE INDEX IF NOT EXISTS idx_tenants_owner
                        ON tenants(owner_user_id);
                    CREATE INDEX IF NOT EXISTS idx_auto_replies_tid
                        ON auto_replies(tenant_id);
                    CREATE INDEX IF NOT EXISTS idx_filters_tid
                        ON filters(tenant_id);
                    CREATE INDEX IF NOT EXISTS idx_tenant_users_banned
                        ON tenant_users(tenant_id, is_banned);
                    CREATE INDEX IF NOT EXISTS idx_tenant_users_last_seen
                        ON tenant_users(tenant_id, last_seen);
                    CREATE INDEX IF NOT EXISTS idx_topic_map_user
                        ON topic_map(tenant_id, user_id);
                    CREATE INDEX IF NOT EXISTS idx_message_map_tid
                        ON message_map(tenant_id);
                    CREATE INDEX IF NOT EXISTS idx_intercept_logs_tid
                        ON intercept_logs(tenant_id, id);
                    CREATE INDEX IF NOT EXISTS idx_scheduled_messages_tid
                        ON scheduled_messages(tenant_id, id);
                    CREATE INDEX IF NOT EXISTS idx_scheduled_messages_due
                        ON scheduled_messages(tenant_id, enabled, next_run_at);
                    CREATE INDEX IF NOT EXISTS idx_quick_replies_tid
                        ON quick_replies(tenant_id, sort_order, id);
                    CREATE INDEX IF NOT EXISTS idx_tenant_staff_tid
                        ON tenant_staff(tenant_id, role);
                    CREATE INDEX IF NOT EXISTS idx_audit_logs_tid
                        ON audit_logs(tenant_id, id);
                    CREATE INDEX IF NOT EXISTS idx_tenant_users_session
                        ON tenant_users(tenant_id, session_status);
                """)
        except sqlite3.Error as e:
            logger.warning("创建索引失败（不影响运行）: %s", e)

    def _migrate(self) -> None:
        """对早期版本创建的数据库补充后续新增的列 / 重建不兼容的旧表。

        ``CREATE TABLE IF NOT EXISTS`` 不会修改已存在的表，因此旧库可能：
          • 缺少诸如 ``tenants.bot_id`` 等后来新增的字段；
          • 残留早期 schema 的 ``tenants.admin_id NOT NULL`` 列——新版 INSERT 不再
            写入该列，导致 ``NOT NULL constraint failed: tenants.admin_id``。
        这里先重建带有遗留列的 tenants 表，再通过 PRAGMA table_info 检测缺失列并用
        ALTER TABLE ADD COLUMN 补齐（均为幂等，可重复执行）。
        """
        self._rebuild_legacy_tenants()
        expected_columns = {
            "tenants": [
                ("bot_id", "INTEGER"),
                ("bot_username", "TEXT"),
                ("bot_name", "TEXT"),
                ("is_active", "INTEGER DEFAULT 1"),
                ("created_at", "TEXT"),
                # 平台健康：最近启动/轮询错误信息
                ("last_error", "TEXT DEFAULT ''"),
                ("last_health_at", "TEXT"),
            ],
            "tenant_settings": [
                ("manage_group", "INTEGER"),
                ("welcome", "TEXT"),
            ],
            "auto_replies": [
                ("buttons", "TEXT DEFAULT ''"),
                ("media_type", "TEXT DEFAULT ''"),
                ("media_id", "TEXT DEFAULT ''"),
                ("created_at", "TEXT DEFAULT NULL"),
                ("updated_at", "TEXT DEFAULT NULL"),
            ],
            "tenant_users": [
                # 记录该用户最近一次「通过某机器人（如群发器）」发来消息时的
                # 来源机器人，供 /ban 时一并封禁该群发器机器人使用。
                ("last_via_bot_id", "INTEGER"),
                ("last_via_bot_username", "TEXT"),
                # 运营字段：备注 / 标签 / 会话状态 / 封禁原因 / 认领客服
                ("notes", "TEXT DEFAULT ''"),
                ("tags", "TEXT DEFAULT ''"),
                ("session_status", "TEXT DEFAULT 'open'"),
                ("ban_reason", "TEXT DEFAULT ''"),
                ("assigned_to", "INTEGER"),
            ],
            "filters": [
                # 支持正则匹配（同 auto_replies.match_type），覆盖变体广告文案。
                ("match_type", "TEXT DEFAULT 'contains'"),
            ],
        }
        with self._conn() as c:
            for table, columns in expected_columns.items():
                existing = {
                    row["name"]
                    for row in c.execute(f"PRAGMA table_info({table})").fetchall()
                }
                if not existing:
                    # 表不存在（理论上 _init_db 已创建），跳过。
                    continue
                for name, definition in columns:
                    if name not in existing:
                        c.execute(
                            f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
                        logger.info("数据库迁移：为 %s 增加列 %s", table, name)

    def _rebuild_legacy_tenants(self) -> None:
        """重建残留早期 ``admin_id`` 列的 tenants 表。

        早期版本的 ``tenants`` 表带有 ``admin_id NOT NULL`` 列；新版 ``add_tenant``
        不再写入该列，旧库插入时会触发
        ``NOT NULL constraint failed: tenants.admin_id``。这里把旧表数据迁移到符合
        当前 schema 的新表（如 ``owner_user_id`` 缺失/为空则回退使用 ``admin_id``），
        然后用新表替换旧表。幂等：表中已无 ``admin_id`` 列时直接返回。
        """
        # 单独使用一条连接，便于在事务外关闭外键约束以安全地重命名/替换表。
        conn = sqlite3.connect(self._db_path, timeout=30.0)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=30000")
            cols = {row["name"] for row in
                    conn.execute("PRAGMA table_info(tenants)").fetchall()}
            if not cols or "admin_id" not in cols:
                return  # 表不存在或无遗留列，无需重建。

            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN")
            # 重建不能回退已删除行消耗的 ID，避免新租户复用旧租户标识。
            sequence = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name='tenants'").fetchone()
            conn.execute("""
                CREATE TABLE tenants__new (
                    id            INTEGER PRIMARY KEY AUTOINCREMENT,
                    token         TEXT NOT NULL UNIQUE,
                    bot_id        INTEGER,
                    bot_username  TEXT,
                    bot_name      TEXT,
                    owner_user_id INTEGER NOT NULL,
                    is_active     INTEGER DEFAULT 1,
                    created_at    TEXT DEFAULT (datetime('now')),
                    last_error    TEXT DEFAULT '',
                    last_health_at TEXT
                )""")
            # 仅复制两张表共有的列；owner_user_id 缺失/为空时回退到 admin_id。
            owner_expr = ("COALESCE(owner_user_id, admin_id)"
                          if "owner_user_id" in cols else "admin_id")
            select_cols = ", ".join([
                "id",
                "token",
                "bot_id" if "bot_id" in cols else "NULL",
                "bot_username" if "bot_username" in cols else "NULL",
                "bot_name" if "bot_name" in cols else "NULL",
                owner_expr,
                "is_active" if "is_active" in cols else "1",
                "created_at" if "created_at" in cols else "datetime('now')",
                "last_error" if "last_error" in cols else "''",
                "last_health_at" if "last_health_at" in cols else "NULL",
            ])
            conn.execute(
                f"""INSERT INTO tenants__new
                    (id, token, bot_id, bot_username, bot_name,
                     owner_user_id, is_active, created_at, last_error, last_health_at)
                    SELECT {select_cols} FROM tenants""")
            conn.execute("DROP TABLE tenants")
            conn.execute("ALTER TABLE tenants__new RENAME TO tenants")
            if sequence is not None:
                conn.execute(
                    "UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='tenants'",
                    (sequence["seq"],))
            conn.execute("COMMIT")
            logger.info("数据库迁移：重建 tenants 表以移除遗留列 admin_id")
        except sqlite3.Error:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def _seed_default_filters_for_all_tenants(self) -> None:
        """为尚未预置过默认过滤词的租户（新建或存量）一次性插入默认词库。

        通过 tenant_kv 标记位保证幂等：已标记的租户不再重复插入，
        即使管理员后续手动删除了某个默认词，也不会被再次插入回来。
        """
        try:
            with self._conn() as c:
                tids = [r["id"] for r in c.execute("SELECT id FROM tenants").fetchall()]
            for tid in tids:
                self._seed_default_filters(tid)
        except sqlite3.Error as e:
            logger.warning("预置默认过滤词失败（不影响运行）: %s", e)

    def _seed_default_filters(self, tenant_id) -> None:
        """为单个租户预置默认过滤词（幂等，见 _seed_default_filters_for_all_tenants）。"""
        with self._conn() as c:
            # 检查标记、插入词库和写标记必须同属一个写事务，失败可整体回滚；
            # 提前获取写锁也避免并发预置都读到未完成标记而重复插入。
            c.execute("BEGIN IMMEDIATE")
            self._seed_default_filters_in_transaction(c, tenant_id)

    def _seed_default_filters_in_transaction(self, c, tenant_id) -> None:
        """复用调用方的写事务，使新租户及其默认词库也能一起回滚。"""
        row = c.execute(
            "SELECT value FROM tenant_kv WHERE tenant_id=? AND key=?",
            (tenant_id, _SK_DEFAULT_FILTERS_SEEDED)).fetchone()
        if row and row["value"] in ("1", "true", "True", "on", "yes"):
            return
        c.executemany(
            "INSERT INTO filters(tenant_id, keyword, match_type) VALUES(?,?,?)",
            [(tenant_id, kw, "contains") for kw in DEFAULT_FILTER_KEYWORDS])
        c.execute(
            """INSERT INTO tenant_kv(tenant_id,key,value) VALUES(?,?,'1')
               ON CONFLICT(tenant_id,key) DO UPDATE SET value=excluded.value""",
            (tenant_id, _SK_DEFAULT_FILTERS_SEEDED))

    # ── 通用租户键值设置（用于过滤器开关等）─────────────────

    def set_setting(self, tenant_id, key, value):
        self.set_settings(tenant_id, {key: value})

    def set_settings(self, tenant_id, updates):
        """一次性提交已校验的设置；任一字段写入失败则整体回滚。"""
        if not updates:
            return
        with self._conn() as c:
            c.executemany(
                """INSERT INTO tenant_kv(tenant_id,key,value) VALUES(?,?,?)
                   ON CONFLICT(tenant_id,key) DO UPDATE SET value=excluded.value""",
                [(tenant_id, key, str(value)) for key, value in updates.items()])

    def get_setting(self, tenant_id, key, default=None):
        with self._conn() as c:
            r = c.execute(
                "SELECT value FROM tenant_kv WHERE tenant_id=? AND key=?",
                (tenant_id, key)).fetchone()
            return r["value"] if r else default

    def get_bool_setting(self, tenant_id, key, default: bool) -> bool:
        v = self.get_setting(tenant_id, key, None)
        if v is None:
            return default
        return v in ("1", "true", "True", "on", "yes")

    def get_int_setting(self, tenant_id, key, default: int) -> int:
        v = self.get_setting(tenant_id, key, None)
        if v is None:
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            return default

    def set_json_setting(self, tenant_id, key, value):
        self.set_setting(tenant_id, key, json.dumps(value, ensure_ascii=False))

    def get_json_setting(self, tenant_id, key, default):
        raw = self.get_setting(tenant_id, key, None)
        if not raw:
            return default
        try:
            return json.loads(raw)
        except Exception:
            return default

    # ── 平台用户 ───────────────────────────────────────────

    def upsert_user(self, uid, username, full_name):
        with self._conn() as c:
            c.execute("""INSERT INTO users (id,username,full_name) VALUES(?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                username=excluded.username, full_name=excluded.full_name,
                last_seen=datetime('now')""", (uid, username, full_name))

    # ── 租户（用户创建的机器人）─────────────────────────────

    def add_tenant(self, token, owner_user_id, bot_id=None,
                   bot_username="", bot_name="") -> int:
        with self._conn() as c:
            tid = c.execute(
                """INSERT INTO tenants(token,bot_id,bot_username,bot_name,owner_user_id,created_at)
                   VALUES(?,?,?,?,?,datetime('now'))""",
                (token, bot_id, bot_username, bot_name, owner_user_id)).lastrowid
            # 新租户和预置词库同事务提交，预置失败后可安全重试创建。
            self._seed_default_filters_in_transaction(c, tid)
        return tid

    def get_tenant(self, tid):
        with self._conn() as c:
            return c.execute("SELECT * FROM tenants WHERE id=?", (tid,)).fetchone()

    def get_tenant_by_token(self, token):
        with self._conn() as c:
            return c.execute("SELECT * FROM tenants WHERE token=?", (token,)).fetchone()

    def get_active_tenants(self):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tenants WHERE is_active=1 ORDER BY id").fetchall()

    def get_user_tenants(self, owner_user_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tenants WHERE owner_user_id=? ORDER BY id",
                (owner_user_id,)).fetchall()

    def deactivate_tenant(self, tid):
        with self._conn() as c:
            c.execute("UPDATE tenants SET is_active=0 WHERE id=?", (tid,))
        from core.guard_signals import clear
        clear(tid)

    def delete_tenant(self, tid):
        with self._conn() as c:
            for tbl in ("tenants", "tenant_settings", "tenant_users", "message_map",
                        "topic_map", "archived_topics", "auto_replies", "filters", "tenant_kv",
                        "banned_bots", "intercept_logs", "scheduled_messages",
                        "quick_replies", "tenant_staff", "audit_logs", "guard_users", "guard_daily"):
                col = "id" if tbl == "tenants" else "tenant_id"
                c.execute(f"DELETE FROM {tbl} WHERE {col}=?", (tid,))
        from core.guard_signals import clear
        clear(tid)

    def set_tenant_health(self, tid, *, last_error: str = "", clear_error: bool = False):
        """记录租户健康状态（启动失败 / Token 失效等）。"""
        with self._conn() as c:
            if clear_error:
                c.execute(
                    """UPDATE tenants SET last_error='', last_health_at=datetime('now')
                       WHERE id=?""",
                    (tid,))
            else:
                c.execute(
                    """UPDATE tenants SET last_error=?, last_health_at=datetime('now')
                       WHERE id=?""",
                    (str(last_error or "")[:500], tid))

    def list_platform_tenants(self, limit=200, offset=0):
        """平台运营：列出租户（不含 token），附带基础用户计数。"""
        try:
            limit = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            limit = 200
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        with self._conn() as c:
            rows = c.execute(
                """SELECT t.id, t.bot_id, t.bot_username, t.bot_name, t.owner_user_id,
                          t.is_active, t.created_at, t.last_error, t.last_health_at,
                          (SELECT COUNT(*) FROM tenant_users u WHERE u.tenant_id=t.id) AS user_count,
                          (SELECT COUNT(*) FROM tenant_users u
                             WHERE u.tenant_id=t.id AND u.last_seen >= datetime('now','-1 day')
                          ) AS active_today
                   FROM tenants t
                   ORDER BY t.id DESC
                   LIMIT ? OFFSET ?""",
                (limit, offset)).fetchall()
            total = c.execute("SELECT COUNT(*) AS n FROM tenants").fetchone()["n"]
            return rows, int(total or 0)

    def platform_stats(self) -> dict:
        with self._conn() as c:
            tenants = c.execute(
                """SELECT COUNT(*) AS total,
                          SUM(CASE WHEN is_active=1 THEN 1 ELSE 0 END) AS active,
                          SUM(CASE WHEN is_active=0 THEN 1 ELSE 0 END) AS inactive,
                          SUM(CASE WHEN IFNULL(last_error,'') != '' THEN 1 ELSE 0 END) AS unhealthy
                   FROM tenants"""
            ).fetchone()
            users = c.execute("SELECT COUNT(*) AS n FROM tenant_users").fetchone()["n"]
            return {
                "tenants_total": int(tenants["total"] or 0),
                "tenants_active": int(tenants["active"] or 0),
                "tenants_inactive": int(tenants["inactive"] or 0),
                "tenants_unhealthy": int(tenants["unhealthy"] or 0),
                "users_total": int(users or 0),
            }

    # ── 角色 / 员工 ──────────────────────────────────────────

    _ROLE_RANK = {"support": 1, "admin": 2, "owner": 3}
    _VALID_STAFF_ROLES = frozenset({"support", "admin"})

    def get_user_role(self, tenant_id, user_id) -> str | None:
        """返回用户在租户内的角色：owner / admin / support；无权限返回 None。"""
        tenant = self.get_tenant(tenant_id)
        if tenant is None:
            return None
        if int(tenant["owner_user_id"]) == int(user_id):
            return "owner"
        with self._conn() as c:
            row = c.execute(
                "SELECT role FROM tenant_staff WHERE tenant_id=? AND user_id=?",
                (tenant_id, user_id)).fetchone()
        if not row:
            return None
        role = (row["role"] or "").strip()
        return role if role in self._ROLE_RANK else None

    def has_min_role(self, tenant_id, user_id, min_role: str) -> bool:
        role = self.get_user_role(tenant_id, user_id)
        if role is None:
            return False
        need = self._ROLE_RANK.get(min_role, 99)
        return self._ROLE_RANK.get(role, 0) >= need

    def list_staff(self, tenant_id):
        tenant = self.get_tenant(tenant_id)
        items = []
        if tenant is not None:
            items.append({
                "user_id": tenant["owner_user_id"],
                "role": "owner",
                "username": "",
                "full_name": "",
                "is_owner": True,
            })
        with self._conn() as c:
            rows = c.execute(
                "SELECT * FROM tenant_staff WHERE tenant_id=? ORDER BY role, user_id",
                (tenant_id,)).fetchall()
        for r in rows:
            if tenant and int(r["user_id"]) == int(tenant["owner_user_id"]):
                continue
            items.append({
                "user_id": r["user_id"],
                "role": r["role"],
                "username": r["username"] or "",
                "full_name": r["full_name"] or "",
                "is_owner": False,
            })
        return items

    def upsert_staff(self, tenant_id, user_id, role="support",
                     username="", full_name=""):
        role = (role or "support").strip()
        if role not in self._VALID_STAFF_ROLES:
            raise ValueError("invalid role")
        tenant = self.get_tenant(tenant_id)
        if tenant and int(tenant["owner_user_id"]) == int(user_id):
            raise ValueError("owner is implicit")
        with self._conn() as c:
            c.execute(
                """INSERT INTO tenant_staff(tenant_id,user_id,role,username,full_name)
                   VALUES(?,?,?,?,?)
                   ON CONFLICT(tenant_id,user_id) DO UPDATE SET
                   role=excluded.role,
                   username=excluded.username,
                   full_name=excluded.full_name""",
                (tenant_id, int(user_id), role, username or "", full_name or ""))

    def remove_staff(self, tenant_id, user_id) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM tenant_staff WHERE tenant_id=? AND user_id=?",
                (tenant_id, int(user_id)))
            return cur.rowcount > 0

    # ── 审计日志 ────────────────────────────────────────────

    _AUDIT_LOG_MAX_PER_TENANT = 2000

    def add_audit_log(self, tenant_id, action, *, actor_id=None, detail=""):
        with self._conn() as c:
            c.execute(
                """INSERT INTO audit_logs(tenant_id, actor_id, action, detail)
                   VALUES(?,?,?,?)""",
                (tenant_id, actor_id, str(action)[:80], str(detail or "")[:500]))
            count = c.execute(
                "SELECT COUNT(*) FROM audit_logs WHERE tenant_id=?",
                (tenant_id,)).fetchone()[0]
            if count > self._AUDIT_LOG_MAX_PER_TENANT:
                c.execute(
                    """DELETE FROM audit_logs WHERE tenant_id=? AND id NOT IN (
                           SELECT id FROM audit_logs WHERE tenant_id=?
                           ORDER BY id DESC LIMIT ?)""",
                    (tenant_id, tenant_id, self._AUDIT_LOG_MAX_PER_TENANT))

    def get_audit_logs(self, tenant_id, limit=50, offset=0):
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        with self._conn() as c:
            rows = c.execute(
                """SELECT * FROM audit_logs WHERE tenant_id=?
                   ORDER BY id DESC LIMIT ? OFFSET ?""",
                (tenant_id, limit, offset)).fetchall()
            total = c.execute(
                "SELECT COUNT(*) AS n FROM audit_logs WHERE tenant_id=?",
                (tenant_id,)).fetchone()["n"]
            return rows, int(total or 0)

    # ── 快捷回复 ────────────────────────────────────────────

    def add_quick_reply(self, tenant_id, title, content, sort_order=0):
        with self._conn() as c:
            return c.execute(
                """INSERT INTO quick_replies(tenant_id,title,content,sort_order)
                   VALUES(?,?,?,?)""",
                (tenant_id, title, content, int(sort_order or 0))).lastrowid

    def update_quick_reply(self, tenant_id, qid, title, content, sort_order=0):
        with self._conn() as c:
            cur = c.execute(
                """UPDATE quick_replies SET title=?, content=?, sort_order=?
                   WHERE tenant_id=? AND id=?""",
                (title, content, int(sort_order or 0), tenant_id, qid))
            return cur.rowcount > 0

    def get_quick_replies(self, tenant_id):
        with self._conn() as c:
            return c.execute(
                """SELECT * FROM quick_replies WHERE tenant_id=?
                   ORDER BY sort_order, id""",
                (tenant_id,)).fetchall()

    def get_quick_reply(self, tenant_id, qid):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM quick_replies WHERE tenant_id=? AND id=?",
                (tenant_id, qid)).fetchone()

    def delete_quick_reply(self, tenant_id, qid) -> bool:
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM quick_replies WHERE tenant_id=? AND id=?",
                (tenant_id, qid))
            return cur.rowcount > 0

    # ── 租户设置 ─────────────────────────────────────────────

    def set_manage_group(self, tenant_id, group_id):
        with self._conn() as c:
            # thread_id 只在单个群内唯一。原表仅保存当前群，换群和换表必须原子完成。
            c.execute("BEGIN IMMEDIATE")
            old = c.execute("SELECT manage_group FROM tenant_settings WHERE tenant_id=?",
                            (tenant_id,)).fetchone()
            previous = old[0] if old else None
            if previous != group_id:
                # 已解绑的旧库无法推断群号，归到 0 保存，不投递到新群。
                c.execute("""INSERT OR REPLACE INTO archived_topics
                             SELECT tenant_id, ?, thread_id, user_id FROM topic_map
                             WHERE tenant_id=?""", (previous or 0, tenant_id))
                c.execute("DELETE FROM topic_map WHERE tenant_id=?", (tenant_id,))
                if group_id is not None:
                    c.execute("""INSERT INTO topic_map(tenant_id,thread_id,user_id)
                                 SELECT tenant_id,thread_id,user_id FROM archived_topics
                                 WHERE tenant_id=? AND group_id=?""", (tenant_id, group_id))
                    c.execute("DELETE FROM archived_topics WHERE tenant_id=? AND group_id=?",
                              (tenant_id, group_id))
            c.execute(
                """INSERT INTO tenant_settings(tenant_id,manage_group) VALUES(?,?)
                   ON CONFLICT(tenant_id) DO UPDATE SET manage_group=excluded.manage_group""",
                (tenant_id, group_id))

    def get_manage_group(self, tenant_id):
        with self._conn() as c:
            r = c.execute(
                "SELECT manage_group FROM tenant_settings WHERE tenant_id=?",
                (tenant_id,)).fetchone()
            return r["manage_group"] if r else None

    # ── 租户终端用户（按租户隔离）───────────────────────────

    def upsert_tenant_user(self, tenant_id, uid, username, full_name):
        with self._conn() as c:
            c.execute(
                """INSERT INTO tenant_users(tenant_id,user_id,username,full_name)
                   VALUES(?,?,?,?)
                   ON CONFLICT(tenant_id,user_id) DO UPDATE SET
                   username=excluded.username, full_name=excluded.full_name,
                   last_seen=datetime('now')""",
                (tenant_id, uid, username, full_name))

    def get_tenant_user(self, tenant_id, uid):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tenant_users WHERE tenant_id=? AND user_id=?",
                (tenant_id, uid)).fetchone()

    def ban_user(self, tenant_id, uid, reason: str = ""):
        """封禁指定用户；若尚未建档（如命中过滤词自动封禁时的首条消息），退化为插入一行，
        避免 UPDATE 因用户不存在而静默无效。"""
        reason = (reason or "")[:200]
        with self._conn() as c:
            c.execute(
                """INSERT INTO tenant_users(tenant_id, user_id, is_banned, ban_reason)
                   VALUES(?,?,1,?)
                   ON CONFLICT(tenant_id, user_id) DO UPDATE SET
                   is_banned=1, ban_reason=excluded.ban_reason""",
                (tenant_id, uid, reason))

    def unban_user(self, tenant_id, uid):
        with self._conn() as c:
            c.execute(
                """UPDATE tenant_users SET is_banned=0, ban_reason=''
                   WHERE tenant_id=? AND user_id=?""",
                (tenant_id, uid))

    def update_tenant_user_profile(
            self, tenant_id, uid, *, notes=None, tags=None,
            session_status=None, assigned_to=None, ban_reason=None):
        """更新运营字段；未传入的字段保持不变。用户不存在时插入最小行。"""
        valid_status = frozenset({"open", "pending", "resolved"})
        sets = []
        params: list = []
        if notes is not None:
            sets.append("notes=?")
            params.append(str(notes)[:1000])
        if tags is not None:
            # 逗号分隔标签，规范化空白
            raw = str(tags)
            parts = [p.strip() for p in raw.replace("，", ",").split(",") if p.strip()]
            sets.append("tags=?")
            params.append(",".join(parts)[:300])
        if session_status is not None:
            st = str(session_status).strip().lower()
            if st not in valid_status:
                raise ValueError("invalid session_status")
            sets.append("session_status=?")
            params.append(st)
        if assigned_to is not None:
            if assigned_to == "" or assigned_to is False:
                sets.append("assigned_to=NULL")
            else:
                sets.append("assigned_to=?")
                params.append(int(assigned_to))
        if ban_reason is not None:
            sets.append("ban_reason=?")
            params.append(str(ban_reason)[:200])
        if not sets:
            return
        with self._conn() as c:
            c.execute(
                """INSERT INTO tenant_users(tenant_id, user_id)
                   VALUES(?,?)
                   ON CONFLICT(tenant_id, user_id) DO NOTHING""",
                (tenant_id, uid))
            c.execute(
                f"UPDATE tenant_users SET {', '.join(sets)} "
                "WHERE tenant_id=? AND user_id=?",
                (*params, tenant_id, uid))

    def count_tenant_users(self, tenant_id, query="", *, only_active=False,
                           session_status=None) -> int:
        q = (query or "").strip()
        sql = "SELECT COUNT(*) AS n FROM tenant_users WHERE tenant_id=?"
        params: list = [tenant_id]
        if only_active:
            sql += " AND is_banned=0"
        if session_status:
            sql += " AND session_status=?"
            params.append(str(session_status))
        if q:
            like = f"%{q}%"
            if q.lstrip("-").isdigit():
                sql += (" AND (CAST(user_id AS TEXT) LIKE ?"
                        " OR IFNULL(username,'') LIKE ?"
                        " OR IFNULL(full_name,'') LIKE ?"
                        " OR IFNULL(notes,'') LIKE ?"
                        " OR IFNULL(tags,'') LIKE ?)")
                params.extend([like, like, like, like, like])
            else:
                sql += (" AND (IFNULL(username,'') LIKE ?"
                        " OR IFNULL(full_name,'') LIKE ?"
                        " OR IFNULL(notes,'') LIKE ?"
                        " OR IFNULL(tags,'') LIKE ?)")
                params.extend([like, like, like, like])
        with self._conn() as c:
            return int(c.execute(sql, params).fetchone()["n"] or 0)

    def touch_user_session_on_message(self, tenant_id, uid):
        """用户发来新消息时：若会话已解决则重新打开。"""
        with self._conn() as c:
            c.execute(
                """UPDATE tenant_users
                   SET session_status=CASE
                         WHEN IFNULL(session_status,'open')='resolved' THEN 'open'
                         ELSE IFNULL(session_status,'open')
                       END
                   WHERE tenant_id=? AND user_id=?""",
                (tenant_id, uid))

    def is_banned(self, tenant_id, uid):
        u = self.get_tenant_user(tenant_id, uid)
        return bool(u and u["is_banned"])

    def set_user_via_bot(self, tenant_id, uid, bot_id, bot_username=""):
        """记录用户最近一条消息是「通过某机器人」（如群发器）发出的。

        用于 /ban 该用户时，一并封禁其借助的群发器机器人。若用户尚未在
        tenant_users 中建档（理论上调用前应已 upsert），退化为插入一行，
        避免因调用顺序问题导致记录静默丢失。
        """
        with self._conn() as c:
            c.execute(
                """INSERT INTO tenant_users(tenant_id, user_id, last_via_bot_id,
                                             last_via_bot_username)
                   VALUES(?,?,?,?)
                   ON CONFLICT(tenant_id, user_id) DO UPDATE SET
                   last_via_bot_id=excluded.last_via_bot_id,
                   last_via_bot_username=excluded.last_via_bot_username""",
                (tenant_id, uid, bot_id, bot_username))

    # ── 群发器机器人封禁（按租户隔离）───────────────────────

    def ban_bot(self, tenant_id, bot_id, bot_username=""):
        with self._conn() as c:
            c.execute(
                """INSERT INTO banned_bots(tenant_id, bot_id, username)
                   VALUES(?,?,?)
                   ON CONFLICT(tenant_id, bot_id) DO UPDATE SET
                   username=excluded.username""",
                (tenant_id, bot_id, bot_username))

    def unban_bot(self, tenant_id, bot_id):
        with self._conn() as c:
            c.execute(
                "DELETE FROM banned_bots WHERE tenant_id=? AND bot_id=?",
                (tenant_id, bot_id))

    def is_bot_banned(self, tenant_id, bot_id):
        with self._conn() as c:
            r = c.execute(
                "SELECT 1 FROM banned_bots WHERE tenant_id=? AND bot_id=?",
                (tenant_id, bot_id)).fetchone()
            return bool(r)

    def get_banned_bots(self, tenant_id, limit=20):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM banned_bots WHERE tenant_id=? "
                "ORDER BY banned_at DESC LIMIT ?",
                (tenant_id, limit)).fetchall()

    # ── 拦截日志（防刷屏 / 过滤词 / 第三方机器人拦截等）───────

    # 单租户最多保留的日志条数，防止长期运行下无限增长。
    _INTERCEPT_LOG_MAX_PER_TENANT = 2000

    def add_intercept_log(self, tenant_id, reason, *, user_id=None, username="",
                          full_name="", rule="", message_summary="",
                          via_bot_id=None, via_bot_username="", auto_banned=False):
        """记录一条拦截日志，供管理员在 Web 后台排查、判断词库是否需要调整。"""
        with self._conn() as c:
            c.execute(
                """INSERT INTO intercept_logs
                       (tenant_id, user_id, username, full_name, reason, rule,
                        message_summary, via_bot_id, via_bot_username, auto_banned)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (tenant_id, user_id, username, full_name, reason, rule,
                 message_summary, via_bot_id, via_bot_username,
                 int(bool(auto_banned))))
            # 仅当超过上限时才清理该租户最旧的记录（索引扫描 COUNT(*) 很快），
            # 避免每次写入都执行一次全表范围的 DELETE。
            count = c.execute(
                "SELECT COUNT(*) FROM intercept_logs WHERE tenant_id=?",
                (tenant_id,)).fetchone()[0]
            if count > self._INTERCEPT_LOG_MAX_PER_TENANT:
                c.execute(
                    """DELETE FROM intercept_logs WHERE tenant_id=? AND id NOT IN (
                           SELECT id FROM intercept_logs WHERE tenant_id=?
                           ORDER BY id DESC LIMIT ?)""",
                    (tenant_id, tenant_id, self._INTERCEPT_LOG_MAX_PER_TENANT))

    def get_intercept_logs(self, tenant_id, limit=50, offset=0, reason=None):
        """返回拦截日志（新→旧）。可选按 reason 过滤，支持 limit/offset 分页。"""
        try:
            limit = max(1, min(int(limit), 500))
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        sql = "SELECT * FROM intercept_logs WHERE tenant_id=?"
        params: list = [tenant_id]
        if reason:
            sql += " AND reason=?"
            params.append(str(reason))
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._conn() as c:
            return c.execute(sql, params).fetchall()

    def count_intercept_logs(self, tenant_id, reason=None) -> int:
        sql = "SELECT COUNT(*) AS n FROM intercept_logs WHERE tenant_id=?"
        params: list = [tenant_id]
        if reason:
            sql += " AND reason=?"
            params.append(str(reason))
        with self._conn() as c:
            row = c.execute(sql, params).fetchone()
            return int(row["n"] if row else 0)

    def get_tenant_user_count(self, tenant_id):
        """返回租户用户与运营相关统计（Web 统计页 /stats 使用）。"""
        with self._conn() as c:
            row = c.execute(
                """SELECT
                       COUNT(*)                                              AS total,
                       SUM(CASE WHEN is_banned=1 THEN 1 ELSE 0 END)         AS banned,
                       SUM(CASE WHEN last_seen >= datetime('now','-7 days')
                                THEN 1 ELSE 0 END)                          AS active_7d,
                       SUM(CASE WHEN joined_at >= datetime('now','-7 days')
                                THEN 1 ELSE 0 END)                          AS new_7d,
                       SUM(CASE WHEN last_seen >= datetime('now','-1 day')
                                THEN 1 ELSE 0 END)                          AS active_today,
                       SUM(CASE WHEN joined_at >= datetime('now','-1 day')
                                THEN 1 ELSE 0 END)                          AS new_today
                   FROM tenant_users WHERE tenant_id=?""",
                (tenant_id,)).fetchone()
            total  = row["total"]  or 0
            banned = row["banned"] or 0
            intercept_today = c.execute(
                """SELECT COUNT(*) AS n FROM intercept_logs
                   WHERE tenant_id=? AND created_at >= datetime('now','-1 day')""",
                (tenant_id,)).fetchone()["n"] or 0
            intercept_7d = c.execute(
                """SELECT COUNT(*) AS n FROM intercept_logs
                   WHERE tenant_id=? AND created_at >= datetime('now','-7 days')""",
                (tenant_id,)).fetchone()["n"] or 0
            reason_rows = c.execute(
                """SELECT reason, COUNT(*) AS n FROM intercept_logs
                   WHERE tenant_id=? AND created_at >= datetime('now','-7 days')
                   GROUP BY reason ORDER BY n DESC""",
                (tenant_id,)).fetchall()
            messages_7d = c.execute(
                """SELECT COUNT(*) AS n FROM message_map
                   WHERE tenant_id=? AND created_at >= datetime('now','-7 days')""",
                (tenant_id,)).fetchone()["n"] or 0
            messages_today = c.execute(
                """SELECT COUNT(*) AS n FROM message_map
                   WHERE tenant_id=? AND created_at >= datetime('now','-1 day')""",
                (tenant_id,)).fetchone()["n"] or 0
            auto_replies = c.execute(
                "SELECT COUNT(*) AS n FROM auto_replies WHERE tenant_id=?",
                (tenant_id,)).fetchone()["n"] or 0
            filters_n = c.execute(
                "SELECT COUNT(*) AS n FROM filters WHERE tenant_id=?",
                (tenant_id,)).fetchone()["n"] or 0
            return {
                "total":           total,
                "active":          total - banned,
                "banned":          banned,
                "active_7d":       row["active_7d"] or 0,
                "new_7d":          row["new_7d"]    or 0,
                "active_today":    row["active_today"] or 0,
                "new_today":       row["new_today"] or 0,
                "intercept_today": intercept_today,
                "intercept_7d":    intercept_7d,
                "intercept_by_reason": {
                    (r["reason"] or "unknown"): r["n"] for r in reason_rows
                },
                "messages_today":  messages_today,
                "messages_7d":     messages_7d,
                "auto_replies":    auto_replies,
                "filters":         filters_n,
            }

    def get_banned_tenant_users(self, tenant_id, limit=20):
        """返回该租户下已封禁的用户（最近封禁的在前），用于控制面板的封禁管理。"""
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM tenant_users "
                "WHERE tenant_id=? AND is_banned=1 "
                "ORDER BY last_seen DESC LIMIT ?",
                (tenant_id, limit)).fetchall()

    def search_tenant_users(self, tenant_id, query="", *, limit=50, offset=0,
                            only_active=False, session_status=None):
        """按 user_id / username / full_name / notes / tags 搜索（最近活跃在前）。"""
        try:
            limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = max(0, int(offset))
        except (TypeError, ValueError):
            offset = 0
        q = (query or "").strip()
        sql = "SELECT * FROM tenant_users WHERE tenant_id=?"
        params: list = [tenant_id]
        if only_active:
            sql += " AND is_banned=0"
        if session_status:
            sql += " AND session_status=?"
            params.append(str(session_status))
        if q:
            like = f"%{q}%"
            if q.lstrip("-").isdigit():
                sql += (" AND (CAST(user_id AS TEXT) LIKE ?"
                        " OR IFNULL(username,'') LIKE ?"
                        " OR IFNULL(full_name,'') LIKE ?"
                        " OR IFNULL(notes,'') LIKE ?"
                        " OR IFNULL(tags,'') LIKE ?)")
                params.extend([like, like, like, like, like])
            else:
                sql += (" AND (IFNULL(username,'') LIKE ?"
                        " OR IFNULL(full_name,'') LIKE ?"
                        " OR IFNULL(notes,'') LIKE ?"
                        " OR IFNULL(tags,'') LIKE ?)")
                params.extend([like, like, like, like])
        sql += " ORDER BY last_seen DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._conn() as c:
            return c.execute(sql, params).fetchall()

    def get_tenant_user_ids(self, tenant_id, only_active=True):
        """返回该租户下的用户 ID 列表，用于群发广播。默认排除已封禁用户。"""
        sql = "SELECT user_id FROM tenant_users WHERE tenant_id=?"
        if only_active:
            sql += " AND is_banned=0"
        with self._conn() as c:
            return [r["user_id"] for r in c.execute(sql, (tenant_id,)).fetchall()]

    # ── 双向私聊消息映射（按租户隔离）───────────────────────

    def save_message_map(self, tenant_id, admin_msg_id, user_id, user_msg_id=None):
        with self._conn() as c:
            c.execute(
                """INSERT INTO message_map(tenant_id,admin_msg_id,user_id,user_msg_id)
                   VALUES(?,?,?,?)
                   ON CONFLICT(tenant_id,admin_msg_id) DO UPDATE SET
                   user_id=excluded.user_id, user_msg_id=excluded.user_msg_id""",
                (tenant_id, admin_msg_id, user_id, user_msg_id))

    def get_mapped_user(self, tenant_id, admin_msg_id):
        with self._conn() as c:
            r = c.execute(
                "SELECT user_id FROM message_map WHERE tenant_id=? AND admin_msg_id=?",
                (tenant_id, admin_msg_id)).fetchone()
            return r["user_id"] if r else None

    # ── Topics（论坛话题 ↔ 用户）──────────────────────────

    def set_topic(self, tenant_id, thread_id, user_id):
        with self._conn() as c:
            c.execute(
                """INSERT INTO topic_map(tenant_id,thread_id,user_id) VALUES(?,?,?)
                   ON CONFLICT(tenant_id,thread_id) DO UPDATE SET user_id=excluded.user_id""",
                (tenant_id, thread_id, user_id))

    def get_topic_user(self, tenant_id, thread_id):
        with self._conn() as c:
            r = c.execute(
                "SELECT user_id FROM topic_map WHERE tenant_id=? AND thread_id=?",
                (tenant_id, thread_id)).fetchone()
            return r["user_id"] if r else None

    def get_user_topic(self, tenant_id, user_id):
        with self._conn() as c:
            r = c.execute(
                "SELECT thread_id FROM topic_map WHERE tenant_id=? AND user_id=?",
                (tenant_id, user_id)).fetchone()
            return r["thread_id"] if r else None

    # ── 自动回复 / 过滤 ─────────────────────────────────────

    def add_auto_reply(self, tenant_id, keyword, reply, match_type="contains", stop=0,
                       buttons="", media_type="", media_id=""):
        with self._conn() as c:
            return c.execute(
                """INSERT INTO auto_replies
                       (tenant_id,keyword,reply,match_type,stop,buttons,media_type,media_id,
                        created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,datetime('now'),datetime('now'))""",
                (tenant_id, keyword, reply, match_type, stop, buttons,
                 media_type, media_id)).lastrowid

    def update_auto_reply(self, tenant_id, rid, keyword, reply, match_type="contains",
                          stop=0, buttons="", media_type="", media_id=""):
        with self._conn() as c:
            c.execute(
                """UPDATE auto_replies
                       SET keyword=?, reply=?, match_type=?, stop=?, buttons=?,
                           media_type=?, media_id=?, updated_at=datetime('now')
                   WHERE tenant_id=? AND id=?""",
                (keyword, reply, match_type, stop, buttons, media_type, media_id,
                 tenant_id, rid))

    def get_auto_replies(self, tenant_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM auto_replies WHERE tenant_id=? ORDER BY id",
                (tenant_id,)).fetchall()

    def delete_auto_reply(self, tenant_id, rid):
        with self._conn() as c:
            c.execute("DELETE FROM auto_replies WHERE tenant_id=? AND id=?",
                      (tenant_id, rid))

    # ── 定时消息 ─────────────────────────────────────────────

    def add_scheduled_message(self, tenant_id, *, target_type, target_chat_id,
                              target_name="", msg_type="text", content="",
                              media_id="", buttons="", remark="",
                              interval_minutes=60, repeat=1, delete_previous=0,
                              enabled=1, start_at=None, next_run_at=None):
        with self._conn() as c:
            return c.execute(
                """INSERT INTO scheduled_messages
                       (tenant_id, target_type, target_chat_id, target_name,
                        msg_type, content, media_id, buttons, remark,
                        interval_minutes, repeat, delete_previous, enabled,
                        start_at, next_run_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (tenant_id, target_type, str(target_chat_id), target_name,
                 msg_type, content, media_id, buttons, remark,
                 interval_minutes, repeat, delete_previous, enabled,
                 start_at, next_run_at)).lastrowid

    def update_scheduled_message(self, tenant_id, sid, *, target_type, target_chat_id,
                                 target_name="", msg_type="text", content="",
                                 media_id="", buttons="", remark="",
                                 interval_minutes=60, repeat=1, delete_previous=0,
                                 start_at=None, next_run_at=None):
        with self._conn() as c:
            c.execute(
                """UPDATE scheduled_messages
                       SET target_type=?, target_chat_id=?, target_name=?,
                           msg_type=?, content=?, media_id=?, buttons=?, remark=?,
                           interval_minutes=?, repeat=?, delete_previous=?,
                           start_at=?, next_run_at=?
                   WHERE tenant_id=? AND id=?""",
                (target_type, str(target_chat_id), target_name, msg_type, content,
                 media_id, buttons, remark, interval_minutes, repeat, delete_previous,
                 start_at, next_run_at, tenant_id, sid))

    def get_scheduled_messages(self, tenant_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM scheduled_messages WHERE tenant_id=? ORDER BY id DESC",
                (tenant_id,)).fetchall()

    def get_scheduled_message(self, tenant_id, sid):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM scheduled_messages WHERE tenant_id=? AND id=?",
                (tenant_id, sid)).fetchone()

    def delete_scheduled_message(self, tenant_id, sid):
        with self._conn() as c:
            c.execute("DELETE FROM scheduled_messages WHERE tenant_id=? AND id=?",
                      (tenant_id, sid))

    def delete_scheduled_messages(self, tenant_id, ids: list) -> int:
        if not ids:
            return 0
        with self._conn() as c:
            # 为 tenant_id 留一个参数；所有分批删除仍属同一事务。
            chunk_size = min(900, c.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 1)
            deleted = 0
            for start in range(0, len(ids), chunk_size):
                chunk = ids[start:start + chunk_size]
                placeholders = ",".join("?" * len(chunk))
                cur = c.execute(
                    f"DELETE FROM scheduled_messages WHERE tenant_id=? AND id IN ({placeholders})",
                    (tenant_id, *chunk))
                deleted += cur.rowcount
            return deleted

    def set_scheduled_message_enabled(self, tenant_id, sid, enabled: bool):
        with self._conn() as c:
            c.execute(
                "UPDATE scheduled_messages SET enabled=? WHERE tenant_id=? AND id=?",
                (1 if enabled else 0, tenant_id, sid))

    def get_due_scheduled_messages(self, tenant_id):
        """返回已到期（next_run_at 为空或已过去）且启用的定时消息。"""
        with self._conn() as c:
            return c.execute(
                """SELECT * FROM scheduled_messages
                       WHERE tenant_id=? AND enabled=1
                         AND (next_run_at IS NULL OR next_run_at <= datetime('now'))
                   ORDER BY id""",
                (tenant_id,)).fetchall()

    def defer_scheduled_message(self, tenant_id, sid, next_run_at):
        """失败只延期，不覆盖成功记录或发送期间管理员设置的未来计划。"""
        with self._conn() as c:
            c.execute("""UPDATE scheduled_messages SET next_run_at=?
                         WHERE tenant_id=? AND id=? AND enabled=1
                         AND (next_run_at IS NULL OR next_run_at <= datetime('now'))""",
                      (next_run_at, tenant_id, sid))

    def mark_scheduled_message_sent(self, tenant_id, sid, *, message_id,
                                    next_run_at, disable_if_once=False):
        with self._conn() as c:
            if disable_if_once:
                c.execute(
                    """UPDATE scheduled_messages
                           SET last_message_id=?, last_sent_at=datetime('now'),
                               next_run_at=?, enabled=0
                       WHERE tenant_id=? AND id=?""",
                    (message_id, next_run_at, tenant_id, sid))
            else:
                c.execute(
                    """UPDATE scheduled_messages
                           SET last_message_id=?, last_sent_at=datetime('now'),
                               next_run_at=?
                       WHERE tenant_id=? AND id=?""",
                    (message_id, next_run_at, tenant_id, sid))

    def add_filter(self, tenant_id, keyword, match_type="contains"):
        with self._conn() as c:
            return c.execute(
                "INSERT INTO filters(tenant_id,keyword,match_type) VALUES(?,?,?)",
                (tenant_id, keyword, match_type)).lastrowid

    def update_filter(self, tenant_id, fid, keyword, match_type="contains"):
        """更新指定过滤词；返回是否实际更新到行。"""
        with self._conn() as c:
            cur = c.execute(
                """UPDATE filters SET keyword=?, match_type=?
                   WHERE tenant_id=? AND id=?""",
                (keyword, match_type, tenant_id, fid))
            return cur.rowcount > 0

    def get_filters(self, tenant_id):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM filters WHERE tenant_id=? ORDER BY id",
                (tenant_id,)).fetchall()

    def get_filter(self, tenant_id, fid):
        with self._conn() as c:
            return c.execute(
                "SELECT * FROM filters WHERE tenant_id=? AND id=?",
                (tenant_id, fid)).fetchone()

    def delete_filter(self, tenant_id, fid):
        with self._conn() as c:
            cur = c.execute(
                "DELETE FROM filters WHERE tenant_id=? AND id=?", (tenant_id, fid))
            return cur.rowcount > 0
