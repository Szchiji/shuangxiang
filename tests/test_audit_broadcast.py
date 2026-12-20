"""Offline regression checks for Web broadcast lifecycle and resource bounds."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from core import webapp as wa


class Request:
    def __init__(self, body=None, job_id="job"):
        self.body = body
        self.match_info = {"job_id": job_id}

    async def json(self):
        return self.body


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(wa, "_broadcast_jobs", {})
    monkeypatch.setattr(
        wa, "_auth", lambda request, **kwargs: {"id": 7, "token": "offline-placeholder"}
    )

    def no_real_session(*args, **kwargs):
        raise AssertionError("HTTP sessions must be replaced by an offline fake")

    monkeypatch.setattr(wa._aiohttp, "ClientSession", no_real_session)
    monkeypatch.setattr(wa, "Database", no_real_session)


@pytest.fixture
def recipients(monkeypatch):
    calls = []

    def get_ids(tenant_id, *, only_active):
        calls.append((tenant_id, only_active))
        return [101, 102]

    monkeypatch.setattr(wa, "Database", lambda: SimpleNamespace(get_tenant_user_ids=get_ids))
    return calls


def job(total):
    value = {
        "id": "job", "tenant_id": 7, "status": "queued", "total": total,
        "done": 0, "success": 0, "failed": 0, "created_at": 1,
    }
    wa._broadcast_jobs["job"] = value
    return value


def fake_http(monkeypatch, outcomes=None, gate=None):
    state = SimpleNamespace(sessions=0, closed=0, calls=[], active=0, peak=0)

    class Response:
        def __init__(self, uid):
            self.uid = uid

        async def __aenter__(self):
            state.active += 1
            state.peak = max(state.peak, state.active)
            return self

        async def __aexit__(self, *args):
            state.active -= 1

        async def json(self):
            if gate is not None:
                await gate.wait()
            await asyncio.sleep(0)
            value = (outcomes or {}).get(self.uid, {"ok": True})
            if isinstance(value, Exception):
                raise value
            return value

    class Session:
        def __init__(self):
            state.sessions += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            state.closed += 1

        def post(self, url, *, json, timeout):
            state.calls.append((url, json, timeout.total))
            return Response(json["chat_id"])

    monkeypatch.setattr(wa._aiohttp, "ClientSession", Session)
    return state


@pytest.mark.parametrize("body", [None, [], "message", 3, True])
async def test_non_object_body_returns_400(body):
    response = await wa._post_broadcast(Request(body))
    assert response.status == 400
    assert not wa._broadcast_jobs


async def test_photo_caption_rejected_before_queueing(recipients, monkeypatch):
    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(wa, "_do_broadcast", noop)
    response = await wa._post_broadcast(Request({"text": "x" * 1025, "photo": "FILE"}))
    await asyncio.sleep(0)
    assert response.status == 400
    assert not wa._broadcast_jobs


@pytest.mark.parametrize("body", [
    {"text": "x" * 4096},
    {"text": "x" * 1024, "photo": "FILE"},
    {"photo": "FILE"},
])
async def test_valid_message_boundaries_queue(body, recipients, monkeypatch):
    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(wa, "_do_broadcast", noop)
    response = await wa._post_broadcast(Request(body))
    assert response.status == 202
    assert json.loads(response.text)["queued"] == 2
    assert recipients == [(7, True)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_counts_payload_and_shared_session(monkeypatch):
    current = job(5)
    state = fake_http(monkeypatch, outcomes={
        2: {"ok": False}, 3: ValueError("offline JSON error"), 4: ["bad JSON shape"],
        5: asyncio.TimeoutError(),
    })
    await wa._do_broadcast(
        "job", [1, 2, 3, 4, 5], "offline-placeholder", "caption",
        photo="FILE", reply_markup={"inline_keyboard": []}, silent=True,
    )
    assert (current["done"], current["success"], current["failed"]) == (5, 1, 4)
    assert current["status"] == "done"
    assert current["finished_at"] >= current["started_at"]
    assert state.sessions == state.closed == 1
    assert len(state.calls) == 5
    for url, payload, timeout in state.calls:
        assert url.endswith("/sendPhoto")
        assert payload["caption"] == "caption"
        assert payload["photo"] == "FILE"
        assert payload["disable_notification"] is True
        assert payload["reply_markup"] == {"inline_keyboard": []}
        assert timeout == 10


async def test_text_message_payload(monkeypatch):
    current = job(1)
    state = fake_http(monkeypatch)
    await wa._do_broadcast("job", [1], "offline-placeholder", "hello")
    url, payload, _ = state.calls[0]
    assert url.endswith("/sendMessage")
    assert payload == {"chat_id": 1, "text": "hello", "parse_mode": "HTML"}
    assert current["success"] == 1


async def test_worker_task_count_is_bounded(monkeypatch):
    current = job(200)
    gate = asyncio.Event()
    state = fake_http(monkeypatch, gate=gate)
    before = set(asyncio.all_tasks())
    task = asyncio.create_task(
        wa._do_broadcast("job", list(range(200)), "offline-placeholder", "hello")
    )
    try:
        for _ in range(10):
            await asyncio.sleep(0)
            if state.active == 20:
                break
        workers = set(asyncio.all_tasks()) - before - {task}
        assert len(workers) <= 20
        assert state.active == 20
    finally:
        gate.set()
        await task
    assert current["done"] == 200
    assert state.peak <= 20


async def test_cancelled_job_has_terminal_error_and_closes_sessions(monkeypatch):
    current = job(40)
    gate = asyncio.Event()
    state = fake_http(monkeypatch, gate=gate)
    task = asyncio.create_task(
        wa._do_broadcast("job", list(range(40)), "offline-placeholder", "hello")
    )
    for _ in range(10):
        await asyncio.sleep(0)
        if state.active:
            break
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert current["status"] == "cancelled"
    assert current["done"] == current["success"] + current["failed"] == 0
    assert current["finished_at"] >= current["started_at"]
    assert state.closed == state.sessions
    assert state.active == 0
    response = await wa._get_broadcast_job(Request())
    payload = json.loads(response.text)
    assert payload["status"] == "cancelled"
    assert payload["error"]  # Existing UI stops polling when error is present.


async def test_empty_job_finishes_without_session():
    current = job(0)
    await wa._do_broadcast("job", [], "offline-placeholder", "hello")
    assert current["status"] == "done"
    assert current["done"] == current["success"] == current["failed"] == 0


async def test_post_retains_task_and_handles_cancel_before_start(recipients):
    before = set(asyncio.all_tasks())
    response = await wa._post_broadcast(Request({"text": "hello"}))
    current = wa._broadcast_jobs[json.loads(response.text)["job_id"]]
    task = current.get("_task")
    try:
        assert isinstance(task, asyncio.Task)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0)
    finally:
        pending = set(asyncio.all_tasks()) - before
        for pending_task in pending:
            pending_task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    assert current["status"] == "cancelled"
    assert current["error"]
    assert "_task" not in current


async def test_session_start_failure_is_terminal(monkeypatch):
    current = job(2)

    def broken_session():
        raise RuntimeError("offline session initialization failure")

    monkeypatch.setattr(wa._aiohttp, "ClientSession", broken_session)
    await wa._do_broadcast("job", [1, 2], "offline-placeholder", "hello")
    assert current["status"] == "failed"
    assert current["error"]
    assert current["finished_at"] >= current["started_at"]


async def test_terminal_jobs_are_pruned(recipients, monkeypatch):
    for index in range(101):
        key = str(index)
        wa._broadcast_jobs[key] = {
            "id": key, "status": "cancelled" if index % 2 else "failed",
            "created_at": index, "finished_at": index,
        }

    async def noop(*args, **kwargs):
        pass

    monkeypatch.setattr(wa, "_do_broadcast", noop)
    response = await wa._post_broadcast(Request({"text": "hello"}))
    assert response.status == 202
    assert len(wa._broadcast_jobs) <= 100
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_estimate_uses_same_active_recipient_query(recipients):
    response = await wa._get_broadcast_estimate(Request())
    assert json.loads(response.text) == {"active_users": 2}
    assert recipients == [(7, True)]


async def test_job_lookup_omits_internal_fields_and_handles_missing():
    current = job(2)
    response = await wa._get_broadcast_job(Request())
    payload = json.loads(response.text)
    assert payload["total"] == 2
    assert "tenant_id" not in payload
    assert "_task" not in payload
    assert (await wa._get_broadcast_job(Request(job_id="missing"))).status == 404
    current["tenant_id"] = 8
    assert (await wa._get_broadcast_job(Request())).status == 404


@pytest.mark.parametrize("body", [
    {}, {"text": "  "}, {"text": "x" * 4097}, {"text": []},
    {"photo": "x" * 501}, {"photo": []},
    {"text": "hello", "buttons": "invalid button"},
])
async def test_invalid_fields_do_not_create_jobs(body):
    response = await wa._post_broadcast(Request(body))
    assert response.status == 400
    assert not wa._broadcast_jobs


async def test_invalid_json_returns_400():
    class BrokenRequest(Request):
        async def json(self):
            raise ValueError("offline malformed JSON")

    response = await wa._post_broadcast(BrokenRequest())
    assert response.status == 400
    assert not wa._broadcast_jobs


async def test_post_options_are_forwarded_and_task_reference_released(recipients, monkeypatch):
    captured = {}

    async def complete(job_id, user_ids, token, text, **kwargs):
        captured.update(ids=user_ids, text=text, **kwargs)
        wa._broadcast_jobs[job_id]["status"] = "done"

    monkeypatch.setattr(wa, "_do_broadcast", complete)
    response = await wa._post_broadcast(Request({
        "text": " caption ", "photo": " FILE ", "silent": True,
        "buttons": "Website - https://example.com",
    }))
    current = wa._broadcast_jobs[json.loads(response.text)["job_id"]]
    task = current["_task"]
    await task
    await asyncio.sleep(0)
    assert captured == {
        "ids": [101, 102], "text": "caption", "photo": "FILE", "silent": True,
        "reply_markup": {"inline_keyboard": [[
            {"text": "Website", "url": "https://example.com"},
        ]]},
    }
    assert "_task" not in current


async def test_unexpected_background_failure_is_collected(recipients, monkeypatch):
    async def broken(*args, **kwargs):
        raise RuntimeError("offline unexpected worker failure")

    monkeypatch.setattr(wa, "_do_broadcast", broken)
    response = await wa._post_broadcast(Request({"text": "hello"}))
    current = wa._broadcast_jobs[json.loads(response.text)["job_id"]]
    task = current["_task"]
    with pytest.raises(RuntimeError, match="offline unexpected"):
        await task
    await asyncio.sleep(0)
    assert current["status"] == "failed"
    assert current["error"] == "broadcast failed"
    assert "_task" not in current


async def test_pruning_preserves_running_jobs(recipients, monkeypatch):
    for index in range(100):
        key = str(index)
        wa._broadcast_jobs[key] = {
            "id": key, "status": "done", "created_at": index, "finished_at": index,
        }
    wa._broadcast_jobs["running"] = {"id": "running", "status": "running", "created_at": 0}

    async def complete(*args, **kwargs):
        pass

    monkeypatch.setattr(wa, "_do_broadcast", complete)
    await wa._post_broadcast(Request({"text": "hello"}))
    assert wa._broadcast_jobs["running"]["status"] == "running"
    assert len(wa._broadcast_jobs) <= 100
    await asyncio.sleep(0)
    await asyncio.sleep(0)
