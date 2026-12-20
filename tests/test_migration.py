"""数据库迁移测试：旧 schema 兼容。"""

import sqlite3

from core.database import Database


def test_rebuild_legacy_tenants_admin_id(tmp_path):
    """带遗留 admin_id NOT NULL 列的旧库应被重建，add_tenant 不再报错。"""
    db_path = str(tmp_path / "legacy.db")
    # 构造早期版本的 tenants 表（含 admin_id NOT NULL，无 owner_user_id）。
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE tenants (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            token        TEXT NOT NULL UNIQUE,
            bot_username TEXT,
            admin_id     INTEGER NOT NULL
        );
        INSERT INTO tenants (token, bot_username, admin_id)
        VALUES ('111:OLD', 'oldbot', 42);
        """
    )
    conn.commit()
    conn.close()

    Database._instance = None
    try:
        db = Database(db_path=db_path)
        # 旧行的 admin_id 被迁移到 owner_user_id。
        row = db.get_tenant(1)
        assert row["owner_user_id"] == 42
        # 关键：新插入不再因 admin_id NOT NULL 失败。
        tid = db.add_tenant("222:NEW", 7, bot_id=222,
                            bot_username="newbot", bot_name="New")
        assert db.get_tenant(tid)["owner_user_id"] == 7
        with db._conn() as c:
            cols = {r["name"] for r in c.execute("PRAGMA table_info(tenants)").fetchall()}
        assert "admin_id" not in cols
    finally:
        Database._instance = None


def test_rebuild_legacy_tenants_preserves_health_state(tmp_path):
    """移除遗留列时不能丢失已存在的租户健康信息。"""
    db_path = str(tmp_path / "legacy_health.db")
    with sqlite3.connect(db_path) as conn:
        conn.executescript("""
            CREATE TABLE tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                admin_id INTEGER NOT NULL,
                owner_user_id INTEGER,
                last_error TEXT DEFAULT '',
                last_health_at TEXT
            );
            INSERT INTO tenants
                (token, admin_id, owner_user_id, last_error, last_health_at)
            VALUES ('test-legacy', 42, 7, 'polling failed', '2025-01-02 03:04:05');
        """)

    Database._instance = None
    try:
        db = Database(db_path=db_path)
        row = db.get_tenant(1)
        assert row["owner_user_id"] == 7
        assert row["last_error"] == "polling failed"
        assert row["last_health_at"] == "2025-01-02 03:04:05"
        assert db.platform_stats()["tenants_unhealthy"] == 1
        db._migrate()
        assert db.get_tenant(1)["last_error"] == "polling failed"
    finally:
        Database._instance = None
