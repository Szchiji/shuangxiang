"""数据库产品审查：只使用临时 SQLite 数据和离线故障注入。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from core.database import DEFAULT_FILTER_KEYWORDS, Database


def test_add_tenant_and_default_filters_commit_together(db):
    with db._conn() as c:
        c.execute("""CREATE TRIGGER fail_tenant_seed BEFORE INSERT ON tenant_kv
                     WHEN NEW.key='default_filters_seeded'
                     BEGIN SELECT RAISE(ABORT, 'seed unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="seed unavailable"):
        db.add_tenant("offline-atomic-tenant", 42)
    assert db.get_tenant_by_token("offline-atomic-tenant") is None
    with db._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM filters").fetchone()[0] == 0
        c.execute("DROP TRIGGER fail_tenant_seed")
    tid = db.add_tenant("offline-atomic-tenant", 42)
    assert len(db.get_filters(tid)) == len(DEFAULT_FILTER_KEYWORDS)
    assert db.get_bool_setting(tid, "default_filters_seeded", False)


@pytest.mark.parametrize("keep_first", [True, False])
def test_legacy_rebuild_preserves_autoincrement_high_water(tmp_path, keep_first):
    path = str(tmp_path / "legacy_sequence.db")
    with sqlite3.connect(path) as c:
        c.executescript("""
            CREATE TABLE tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                token TEXT NOT NULL UNIQUE,
                admin_id INTEGER NOT NULL
            );
            INSERT INTO tenants(id, token, admin_id) VALUES(1, 'offline-first', 42);
            INSERT INTO tenants(id, token, admin_id) VALUES(100, 'offline-deleted', 42);
            DELETE FROM tenants WHERE id=100;
        """)
        if not keep_first:
            c.execute("DELETE FROM tenants")
    Database._instance = None
    database = None
    try:
        database = Database(path)
        database._migrate()  # 重复迁移也不得回退序列。
        assert database.add_tenant("offline-after-migration", 42) > 100
    finally:
        if database is not None:
            database.close()
        Database._instance = None


def test_bulk_schedule_delete_respects_connection_parameter_limit(db):
    ids = [db.add_scheduled_message(1, target_type="group", target_chat_id=-1)
           for _ in range(12)]
    other_id = db.add_scheduled_message(2, target_type="group", target_chat_id=-2)
    with db._conn() as c:
        previous = c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
    try:
        # 重复 ID、别的租户 ID、空集合均不应影响计数或隔离。
        assert db.delete_scheduled_messages(1, ids + ids + [other_id]) == len(ids)
        assert db.delete_scheduled_messages(1, []) == 0
        assert db.get_scheduled_messages(1) == []
        assert db.get_scheduled_message(2, other_id) is not None
    finally:
        with db._conn() as c:
            c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_new_auto_reply_has_utc_timestamps_after_column_migration(tmp_path):
    path = str(tmp_path / "legacy_replies.db")
    with sqlite3.connect(path) as c:
        c.execute("""CREATE TABLE auto_replies (
            id INTEGER PRIMARY KEY AUTOINCREMENT, tenant_id INTEGER NOT NULL,
            keyword TEXT NOT NULL, reply TEXT NOT NULL,
            match_type TEXT DEFAULT 'contains', stop INTEGER DEFAULT 0)""")
    Database._instance = None
    database = None
    try:
        database = Database(path)
        rid = database.add_auto_reply(1, "hello", "world")
        with database._conn() as c:
            row = c.execute("""SELECT *, datetime('now', '-1 minute') AS lower_bound,
                                datetime('now') AS upper_bound
                               FROM auto_replies WHERE id=?""", (rid,)).fetchone()
        for field in ("created_at", "updated_at"):
            assert row[field] is not None
            assert row["lower_bound"] <= row[field] <= row["upper_bound"]
        database.update_auto_reply(1, rid, "hello2", "world2")
        assert database.get_auto_replies(1)[0]["created_at"] == row["created_at"]
    finally:
        if database is not None:
            database.close()
        Database._instance = None


def test_delete_tenant_cleans_all_tenant_tables_and_preserves_platform_user(db):
    deleted = db.add_tenant("offline-delete", 42)
    survivor = db.add_tenant("offline-keep", 42)
    db.upsert_user(42, "owner", "Owner")
    for tid in (deleted, survivor):
        db.set_manage_group(tid, -100)
        db.upsert_tenant_user(tid, 7, "u7", "User")
        db.save_message_map(tid, 11, 7, 22)
        db.set_topic(tid, 33, 7)
        db.add_auto_reply(tid, "hi", "hello")
        db.ban_bot(tid, 99)
        db.add_intercept_log(tid, "filter")
        db.add_scheduled_message(tid, target_type="group", target_chat_id=-100)
        db.add_quick_reply(tid, "hi", "hello")
        db.upsert_staff(tid, 8)
        db.add_audit_log(tid, "created")
        with db._conn() as c:
            c.execute("INSERT INTO guard_users(tenant_id,user_id) VALUES(?,7)", (tid,))
            c.execute("INSERT INTO guard_daily VALUES(?,'2026-01-01',1)", (tid,))
    with db._conn() as c:
        tables = [r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")
                  if any(col["name"] == "tenant_id" for col in
                         c.execute(f'PRAGMA table_info("{r["name"]}")'))]
        counts = {table: c.execute(f'SELECT COUNT(*) FROM "{table}" WHERE tenant_id=?',
                                  (survivor,)).fetchone()[0] for table in tables}
    db.delete_tenant(deleted)
    db.delete_tenant(deleted)  # 幂等删除。
    with db._conn() as c:
        for table in tables:
            assert c.execute(f'SELECT COUNT(*) FROM "{table}" WHERE tenant_id=?',
                             (deleted,)).fetchone()[0] == 0
            assert c.execute(f'SELECT COUNT(*) FROM "{table}" WHERE tenant_id=?',
                             (survivor,)).fetchone()[0] == counts[table]
        assert c.execute("SELECT id FROM users WHERE id=42").fetchone() is not None
    assert db.get_tenant(deleted) is None
    assert db.get_tenant(survivor) is not None


def test_delete_tenant_failure_rolls_back_all_tables(db):
    tid = db.add_tenant("offline-delete-rollback", 42)
    db.add_audit_log(tid, "keep")
    before = len(db.get_filters(tid))
    with db._conn() as c:
        c.execute("""CREATE TRIGGER fail_delete_audit BEFORE DELETE ON audit_logs
                     BEGIN SELECT RAISE(ABORT, 'delete unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="delete unavailable"):
        db.delete_tenant(tid)
    assert db.get_tenant(tid) is not None
    assert len(db.get_filters(tid)) == before
    assert db.get_audit_logs(tid)[1] == 1


def test_settings_batch_failure_rolls_back_previous_updates(db):
    db.set_settings(1, {"first": "old", "second": "old"})
    with db._conn() as c:
        c.execute("""CREATE TRIGGER fail_settings BEFORE UPDATE ON tenant_kv
                     WHEN NEW.key='second'
                     BEGIN SELECT RAISE(ABORT, 'settings unavailable'); END""")
    with pytest.raises(sqlite3.IntegrityError, match="settings unavailable"):
        db.set_settings(1, {"first": "new", "second": "new"})
    assert db.get_setting(1, "first") == "old"
    assert db.get_setting(1, "second") == "old"


def test_concurrent_default_filter_seed_is_idempotent(db):
    def seed():
        try:
            db._seed_default_filters(1)
        finally:
            db.close()
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: seed(), range(8)))
    assert len(db.get_filters(1)) == len(DEFAULT_FILTER_KEYWORDS)


def test_indexes_exist_after_migration_and_initialization_is_repeatable(db):
    db._migrate()
    db._init_indexes()
    db._init_indexes()
    with db._conn() as c:
        indexes = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_tenants_owner", "idx_tenant_users_last_seen", "idx_topic_map_user",
            "idx_message_map_tid", "idx_scheduled_messages_due", "idx_audit_logs_tid",
            "idx_tenant_users_session", "idx_guard_recent"} <= indexes


def test_schedule_due_time_and_state_are_utc_and_tenant_scoped(db):
    with db._conn() as c:
        past, future = c.execute("SELECT datetime('now','-1 hour'), datetime('now','+1 hour')").fetchone()
    due = db.add_scheduled_message(1, target_type="group", target_chat_id=-1, next_run_at=past)
    upcoming = db.add_scheduled_message(1, target_type="group", target_chat_id=-1, next_run_at=future)
    disabled = db.add_scheduled_message(1, target_type="group", target_chat_id=-1, enabled=0)
    other = db.add_scheduled_message(2, target_type="group", target_chat_id=-2, next_run_at=past)
    assert [r["id"] for r in db.get_due_scheduled_messages(1)] == [due]
    db.mark_scheduled_message_sent(2, due, message_id=55, next_run_at=future)
    assert db.get_scheduled_message(1, due)["last_sent_at"] is None
    db.mark_scheduled_message_sent(1, due, message_id=55, next_run_at=future, disable_if_once=True)
    assert db.get_scheduled_message(1, due)["last_sent_at"] is not None
    assert db.get_due_scheduled_messages(1) == []
    assert db.get_scheduled_message(1, upcoming)["enabled"] == 1
    assert db.get_scheduled_message(1, disabled)["enabled"] == 0
    assert db.get_scheduled_message(2, other)["enabled"] == 1


def test_connection_nested_reads_rollback_and_close_reopen(db):
    with pytest.raises(RuntimeError, match="rollback"):
        with db._conn() as c:
            c.execute("INSERT INTO users(id) VALUES(900)")
            with db._conn() as nested:
                assert nested is not c
                assert nested.execute("SELECT id FROM users WHERE id=900").fetchone() is None
            raise RuntimeError("rollback")
    with db._conn() as c:
        assert c.execute("SELECT id FROM users WHERE id=900").fetchone() is None
        assert c.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    db.close()
    db.close()
    db.upsert_user(901, "offline", "Offline")
    with db._conn() as c:
        assert c.execute("SELECT id FROM users WHERE id=901").fetchone() is not None


def test_new_tenant_has_utc_created_at_after_column_migration(tmp_path):
    path = str(tmp_path / "legacy_tenant_time.db")
    with sqlite3.connect(path) as c:
        c.execute("""CREATE TABLE tenants (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            token TEXT NOT NULL UNIQUE, owner_user_id INTEGER NOT NULL)""")
    Database._instance = None
    database = None
    try:
        database = Database(path)
        tid = database.add_tenant("offline-timestamp", 42)
        created_at = database.get_tenant(tid)["created_at"]
        assert created_at is not None
        with database._conn() as c:
            lower, upper = c.execute("SELECT datetime('now','-1 minute'), datetime('now')").fetchone()
        assert lower <= created_at <= upper
    finally:
        if database is not None:
            database.close()
        Database._instance = None


def test_bulk_schedule_delete_failure_in_later_chunk_rolls_back(db):
    ids = [db.add_scheduled_message(1, target_type="group", target_chat_id=-1)
           for _ in range(12)]
    with db._conn() as c:
        c.execute(f"""CREATE TRIGGER fail_late_schedule_delete
                      BEFORE DELETE ON scheduled_messages WHEN OLD.id={ids[-1]}
                      BEGIN SELECT RAISE(ABORT, 'late delete unavailable'); END""")
        previous = c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 8)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="late delete unavailable"):
            db.delete_scheduled_messages(1, ids)
        assert {r["id"] for r in db.get_scheduled_messages(1)} == set(ids)
    finally:
        with db._conn() as c:
            c.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, previous)


def test_legacy_rebuild_failure_preserves_original_table(tmp_path):
    path = str(tmp_path / "legacy_rollback.db")
    with sqlite3.connect(path) as c:
        c.executescript("""
            CREATE TABLE tenants (
                id INTEGER PRIMARY KEY AUTOINCREMENT, token TEXT NOT NULL UNIQUE,
                admin_id INTEGER, owner_user_id INTEGER);
            INSERT INTO tenants(token) VALUES('offline-invalid-owner');
        """)
    # 直接验证授权范围内的迁移方法，不触发单例初始化失败的范围外行为。
    database = object.__new__(Database)
    database._db_path = path
    with pytest.raises(sqlite3.IntegrityError):
        database._rebuild_legacy_tenants()
    with sqlite3.connect(path) as c:
        assert c.execute("SELECT token FROM tenants").fetchone()[0] == "offline-invalid-owner"
        assert "admin_id" in {r[1] for r in c.execute("PRAGMA table_info(tenants)")}
        assert c.execute("SELECT name FROM sqlite_master WHERE name='tenants__new'").fetchone() is None


def test_tenant_user_upsert_preserves_ban_and_profile(db):
    db.upsert_tenant_user(1, 7, "old", "Old")
    db.ban_user(1, 7, "manual reason")
    db.update_tenant_user_profile(1, 7, notes="keep", tags="a， b", assigned_to=8,
                                  session_status="pending")
    with db._conn() as c:
        c.execute("UPDATE tenant_users SET last_seen='2000-01-01 00:00:00' WHERE tenant_id=1")
        joined_at = c.execute("SELECT joined_at FROM tenant_users WHERE tenant_id=1").fetchone()[0]
    db.upsert_tenant_user(1, 7, "new", "New")
    row = db.get_tenant_user(1, 7)
    assert row["username"] == "new" and row["full_name"] == "New"
    assert row["is_banned"] == 1 and row["ban_reason"] == "manual reason"
    assert row["notes"] == "keep" and row["tags"] == "a,b"
    assert row["assigned_to"] == 8 and row["session_status"] == "pending"
    assert row["joined_at"] == joined_at
    assert row["last_seen"] > "2000-01-01 00:00:00"
    assert db.get_tenant_user_ids(1) == []
    assert db.get_tenant_user_ids(1, only_active=False) == [7]
    assert db.get_tenant_user_ids(2, only_active=False) == []
