"""Offline regressions for non-broadcast admin API contracts."""

import json

import pytest

from core import webapp


@pytest.fixture
async def api_client(aiohttp_client, db, monkeypatch):
    tid = db.add_tenant("offline-audit-token", owner_user_id=42, bot_id=123)

    def auth(request, **kwargs):
        request["auth_user_id"] = 42
        request["auth_role"] = "owner"
        return db.get_tenant(tid)

    monkeypatch.setattr(webapp, "_auth", auth)
    client = await aiohttp_client(webapp.create_app())
    return client, f"/api/{tid}", tid


@pytest.mark.asyncio
async def test_scheduled_export_import_preserves_buttons_and_disabled_state(api_client, db):
    client, base, tid = api_client
    buttons = [[{"text": "帮助", "url": "https://example.com/help"}]]
    db.add_scheduled_message(
        tid, target_type="channel", target_chat_id="@offline_channel",
        content="公告", buttons=json.dumps(buttons), enabled=0, repeat=0,
        delete_previous=1, remark="备份", start_at="2099-01-01 12:30:00")
    exported = await (await client.get(base + "/scheduled_messages/export")).json()
    response = await client.post(base + "/scheduled_messages/import", json=exported)
    assert await response.json() == {"ok": True, "imported": 1, "errors": []}
    imported = db.get_scheduled_messages(tid)[0]
    assert json.loads(imported["buttons"]) == buttons
    assert imported["enabled"] == 0
    assert imported["repeat"] == 0
    assert imported["delete_previous"] == 1
    assert imported["remark"] == "备份"
    assert imported["start_at"] == "2099-01-01 12:30:00"


@pytest.mark.asyncio
async def test_scheduled_legacy_export_buttons_are_imported(api_client, db):
    client, base, tid = api_client
    buttons = [[{"text": "帮助", "url": "https://example.com/help"}]]
    response = await client.post(base + "/scheduled_messages/import", json={"items": [{
        "target_chat_id": "@offline_channel", "content": "公告",
        "buttons": json.dumps(buttons), "enabled": 0,
    }]})
    assert (await response.json())["imported"] == 1
    row = db.get_scheduled_messages(tid)[0]
    assert json.loads(row["buttons"]) == buttons
    assert row["enabled"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("start_at", [None, "2000-01-01 12:30:00"])
async def test_scheduled_content_edit_preserves_next_run(api_client, db, start_at):
    client, base, tid = api_client
    sid = db.add_scheduled_message(
        tid, target_type="group", target_chat_id="@offline_group", content="old",
        start_at=start_at, next_run_at="2099-01-01 12:30:00")
    response = await client.put(base + f"/scheduled_messages/{sid}", json={
        "target_chat_id": "@offline_group", "content": "new",
        "start_at": start_at, "remark": "编辑备注",
    })
    assert response.status == 200
    row = db.get_scheduled_message(tid, sid)
    assert row["content"] == "new"
    assert row["next_run_at"] == "2099-01-01 12:30:00"
    assert db.get_due_scheduled_messages(tid) == []


@pytest.mark.asyncio
async def test_scheduled_changed_start_reschedules(api_client, db):
    client, base, tid = api_client
    sid = db.add_scheduled_message(
        tid, target_type="group", target_chat_id="@offline_group", content="old",
        next_run_at="2099-01-01 12:30:00")
    response = await client.put(base + f"/scheduled_messages/{sid}", json={
        "target_chat_id": "@offline_group", "content": "new",
        "start_at": "2099-02-01T13:30",
    })
    assert response.status == 200
    assert db.get_scheduled_message(tid, sid)["next_run_at"] == "2099-02-01 13:30:00"


@pytest.mark.asyncio
async def test_staff_role_edit_preserves_display_names(api_client, db):
    client, base, tid = api_client
    db.upsert_staff(tid, 77, role="support", username="offline_staff", full_name="客服甲")
    response = await client.post(base + "/staff", json={"user_id": 77, "role": "admin"})
    assert response.status == 200
    staff = (await (await client.get(base + "/staff")).json())["items"]
    row = next(s for s in staff if s["user_id"] == 77)
    assert row["role"] == "admin"
    assert row["username"] == "offline_staff"
    assert row["full_name"] == "客服甲"


@pytest.mark.asyncio
@pytest.mark.parametrize("field,limit", [
    ("target_name", 200), ("content", 4000), ("media_id", 500), ("remark", 200),
])
async def test_scheduled_long_fields_rejected_without_data_loss(api_client, db, field, limit):
    client, base, tid = api_client
    sid = db.add_scheduled_message(
        tid, target_type="group", target_chat_id="@offline_group", msg_type="photo",
        content="原说明", media_id="offline_photo", target_name="原名称", remark="原备注")
    before = dict(db.get_scheduled_message(tid, sid))
    payload = {"target_chat_id": "@offline_group", "msg_type": "photo",
               "content": "新说明", "media_id": "offline_photo", field: "x" * (limit + 1)}
    response = await client.put(base + f"/scheduled_messages/{sid}", json=payload)
    assert response.status == 400
    assert dict(db.get_scheduled_message(tid, sid)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint,payload,setting", [
    ("settings", {"welcome_media_type": "", "welcome_media_id": "x" * 501}, "welcome_media_id"),
    ("auto_replies", {"keyword": "hi", "reply": "hello", "media_id": "x" * 501}, None),
])
async def test_media_identifier_too_long_is_not_silently_cleared(
        api_client, db, endpoint, payload, setting):
    client, base, tid = api_client
    response = await client.post(base + "/" + endpoint, json=payload)
    assert response.status == 400
    if setting:
        assert not db.get_setting(tid, setting)
    else:
        assert db.get_auto_replies(tid) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("endpoint", ["users", "intercept_logs", "audit_logs"])
async def test_list_pagination_matches_items_and_total(api_client, db, endpoint):
    client, base, tid = api_client
    for uid in (101, 102, 103):
        db.upsert_tenant_user(tid, uid, f"offline{uid}", "客户")
        db.add_intercept_log(tid, "filter", user_id=uid)
        db.add_audit_log(tid, "offline_test", actor_id=42)
    first = await (await client.get(base + f"/{endpoint}?limit=1&offset=0")).json()
    second = await (await client.get(base + f"/{endpoint}?limit=1&offset=1")).json()
    assert first["total"] == second["total"] == 3
    assert first["limit"] == second["limit"] == 1
    assert first["offset"] == 0 and second["offset"] == 1
    assert len(first["items"]) == len(second["items"]) == 1
    assert first["items"] != second["items"]
    clamped = await (await client.get(base + f"/{endpoint}?limit=0&offset=-1")).json()
    assert clamped["limit"] == 1 and clamped["offset"] == 0
    assert len(clamped["items"]) == 1


@pytest.mark.asyncio
async def test_user_profile_search_and_active_count_agree(api_client, db):
    client, base, tid = api_client
    for uid in (101, 102):
        db.upsert_tenant_user(tid, uid, f"offline{uid}", "客户")
        response = await client.patch(base + f"/users/{uid}", json={
            "notes": "需跟进", "tags": "VIP， 已成交", "session_status": "pending"})
        assert response.status == 200
        assert (await response.json())["user"]["tags"] == "VIP,已成交"
    await client.post(base + "/ban/102")
    listed = await (await client.get(
        base + "/users?q=VIP&session_status=pending&only_active=true")).json()
    assert listed["total"] == len(listed["items"]) == 1
    assert listed["items"][0]["user_id"] == 101
    logs = await (await client.get(base + "/audit_logs")).json()
    assert logs["total"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("method,endpoint", [
    ("post", "scheduled_messages"), ("put", "scheduled_messages/{sid}"),
    ("post", "scheduled_messages/bulk_delete"),
    ("post", "scheduled_messages/{sid}/toggle"), ("patch", "users/101"),
])
async def test_non_object_form_returns_json_error(api_client, db, method, endpoint):
    client, base, tid = api_client
    sid = db.add_scheduled_message(
        tid, target_type="group", target_chat_id="@offline_group", content="untouched")
    response = await getattr(client, method)(base + "/" + endpoint.format(sid=sid), json=[])
    assert response.status == 400
    assert (await response.json())["error"]
    assert db.get_scheduled_message(tid, sid)["content"] == "untouched"
    assert db.get_scheduled_message(tid, sid)["enabled"] == 1
    assert db.get_tenant_user(tid, 101) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["keyword", "reply"])
async def test_auto_reply_import_rejects_null_required_text(api_client, db, field):
    client, base, tid = api_client
    response = await client.post(base + "/auto_replies/import", json={"items": [{
        "keyword": "hello", "reply": "world", field: None,
    }]})
    assert response.status == 200
    data = await response.json()
    assert data["imported"] == 0
    assert len(data["errors"]) == 1
    assert db.get_auto_replies(tid) == []
