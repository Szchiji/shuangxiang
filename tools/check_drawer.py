"""Offline drawer and 13-page smoke check. Run from the repository root.

python tools/check_drawer.py
SX_EVIDENCE and CHROMIUM_PATH override the evidence directory and Chromium.
Uses only a new temporary SQLite database and synthetic test identities.
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tests.test_webapp import _TOKEN, Database, _make_init_data, create_app  # noqa: E402

EVIDENCE = Path(os.getenv("SX_EVIDENCE") or tempfile.mkdtemp(prefix="sx-drawer-"))
TABS = ["settings", "stats", "auto-reply", "quick-replies", "broadcast", "scheduled",
        "guard", "filters", "force-sub", "banned", "logs", "users", "staff"]


async def exercise(page, label, result):
    async def closed():
        await expect(page.locator("#sidebar")).to_be_hidden()
        await expect(page.locator("#sidebar-backdrop")).to_be_hidden()
        await expect(page.locator("#sidebar-reopen")).to_have_attribute("aria-expanded", "false")
        assert not await page.locator("#content").evaluate("e => e.inert")

    async def opened():
        await page.locator("#sidebar-reopen").click()
        await expect(page.locator("#sidebar")).to_be_visible()
        await page.locator("#sidebar").evaluate("e => Promise.all(e.getAnimations().map(a => a.finished))")
        await expect(page.locator("#sidebar-hide")).to_be_focused()
        assert await page.locator("#content").evaluate("e => e.inert")

    async def nav(tab):
        await opened()
        await page.locator(f'.nav-item[data-tab="{tab}"]').click()
        await closed()
        await expect(page.locator(f"#tab-{tab}")).to_be_visible()
        await expect(page.locator(f'.nav-item[data-tab="{tab}"]')).to_have_attribute("aria-current", "page")
        assert await page.locator(".tab.active").count() == 1
        assert await page.locator('.nav-item[aria-current="page"]').count() == 1

    async def failed_request(route):
        await route.fulfill(status=503, json={"error": "本地模拟暂时失败"})

    await expect(page.locator("#main")).to_be_visible()
    await closed()
    await page.screenshot(path=str(EVIDENCE / f"{label}-closed.png"))
    geometry = await page.locator("#content").bounding_box()
    menu_box = await page.locator("#sidebar-reopen").bounding_box()
    assert menu_box["y"] + menu_box["height"] <= geometry["y"]
    await opened()
    drawer = await page.locator("#sidebar").bounding_box()
    assert abs(drawer["x"]) < 1 and 0 < drawer["width"] <= page.viewport_size["width"] - 48
    result["open_drawer"] = drawer
    result["content"] = geometry
    await page.screenshot(path=str(EVIDENCE / f"{label}-open.png"))
    assert (await page.locator("#content").bounding_box()) == geometry
    # Both ends of the focus loop, then close by keyboard.
    await page.locator("#theme-toggle").focus()
    await page.keyboard.press("Shift+Tab")
    await expect(page.locator('.nav-item[data-tab="staff"]')).to_be_focused()
    await page.keyboard.press("Tab")
    await expect(page.locator("#theme-toggle")).to_be_focused()
    await page.keyboard.press("Escape")
    await closed()
    await expect(page.locator("#sidebar-reopen")).to_be_focused()
    for _ in range(3):
        await opened()
        await page.locator("#sidebar-hide").click()
        await closed()
        await opened()
        size = page.viewport_size
        await page.locator("#sidebar-backdrop").click(position={"x": size["width"] - 10, "y": 70})
        await closed()
    await page.locator("#sidebar-reopen").focus()
    await page.keyboard.press("Enter")
    await expect(page.locator("#sidebar")).to_be_visible()
    await page.keyboard.press("Escape")
    await closed()
    # Preserve theme and group behaviour, including the persisted expanded state.
    await opened()
    await page.locator("#theme-toggle").click()
    await expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    await page.locator("#theme-toggle").click()
    group = page.locator('[data-group="content"] .nav-group-toggle')
    await group.click()
    await expect(group).to_have_attribute("aria-expanded", "false")
    await group.click()
    await page.keyboard.press("Escape")

    # A failed first load is retryable via the same menu, not cached as loaded.
    await page.route("**/api/*/quick_replies", failed_request)
    await nav("quick-replies")
    await expect(page.locator("#qr-list")).to_contain_text("本地模拟暂时失败")
    await page.unroute("**/api/*/quick_replies", failed_request)
    await nav("settings")
    await nav("quick-replies")
    await expect(page.locator("#qr-list")).not_to_contain_text("本地模拟暂时失败")
    await nav("settings")

    # Settings: real save and unsaved draft across navigation.
    await page.locator("#welcome-text").fill(f"本地欢迎语 {label}")
    await page.locator("#save-welcome-text").click()
    await expect(page.locator("#welcome-text-msg")).to_contain_text("已保存")
    await page.locator("#welcome-text").fill("未保存欢迎语草稿")
    await nav("stats")
    await expect(page.locator("#stats-content > .stats-grid > .stat-card")).to_have_count(13)
    await nav("settings")
    await expect(page.locator("#welcome-text")).to_have_value("未保存欢迎语草稿")

    # Each editor is opened by its real CTA; switch away and back before saving.
    for tab, start, editor, fields, submit, listing, text in [
        ("auto-reply", "ar-start-create", "ar-editor-view", {"ar-keyword": f"本地关键词{label}", "ar-reply": "本地回复草稿"}, "ar-submit", "ar-list", f"本地关键词{label}"),
        ("quick-replies", "qr-start-create", "qr-editor-card", {"qr-title": f"本地话术{label}", "qr-content": "本地话术草稿"}, "qr-submit", "qr-list", f"本地话术{label}"),
        ("filters", "fl-start-create", "fl-editor-card", {"fl-keyword": f"本地过滤{label}"}, "fl-submit", "fl-list", f"本地过滤{label}"),
        ("force-sub", "fsub-start-add", "fsub-editor-view", {"fsub-add-title": f"本地频道{label}", "fsub-add-chat": "@offline_channel", "fsub-add-url": "https://t.me/offline_channel"}, "fsub-save-btn", "fsub-list", f"本地频道{label}"),
        ("scheduled", "sm-start-create", "sm-editor-view", {"sm-target-chat-id": "@offline_channel", "sm-content": "本地定时草稿", "sm-remark": f"本地定时{label}"}, "sm-submit", "sm-table-body", "offline_channel"),
        ("staff", "staff-start-create", "staff-editor-card", {"staff-uid": "123450",}, "staff-add", "staff-list", "123450"),
    ]:
        await nav(tab)
        await page.locator("#" + start).click()
        await expect(page.locator("#" + editor)).to_be_visible()
        for field, value in fields.items():
            await page.locator("#" + field).fill(value)
        await nav("settings")
        await nav(tab)
        await expect(page.locator("#" + editor)).to_be_visible()
        for field, value in fields.items():
            await expect(page.locator("#" + field)).to_have_value(value)
        await page.locator("#" + submit).click()
        await expect(page.locator("#" + listing)).to_be_visible()
        await expect(page.locator("#" + listing)).to_contain_text(text)
        result["pages"].append(tab)

    # Edit and save each created record using its real row controls.
    for tab, row, edit, submit in [
        ("auto-reply", "#ar-list .ar-item", ".edit", "ar-submit"),
        ("quick-replies", "#qr-list .ban-item", ".qr-edit", "qr-submit"),
        ("filters", "#fl-list .fl-item", ".edit", "fl-submit"),
        ("force-sub", "#fsub-list .fsub-item", ".edit", "fsub-save-btn"),
        ("scheduled", "#sm-table-body tr:has(.edit)", ".edit", "sm-submit"),
        ("staff", "#staff-list .ban-item:has(.staff-edit)", ".staff-edit", "staff-add"),
    ]:
        await nav(tab)
        record = page.locator(row)
        if tab == "filters":
            record = record.filter(has_text=f"本地过滤{label}")
        await record.last.locator(edit).click()
        await page.locator("#" + submit).click()
        await expect(record.last).to_be_visible()

    # Failure paths must keep rows, selections and visible feedback; retry succeeds.
    await nav("auto-reply")
    await page.route("**/api/*/auto_replies/*", failed_request)
    await page.locator("#ar-list .danger").last.click()
    await expect(page.locator("#ar-list-msg")).to_contain_text("本地模拟暂时失败")
    await expect(page.locator("#ar-list .ar-item").last).to_be_visible()
    await page.unroute("**/api/*/auto_replies/*", failed_request)
    await page.locator("#ar-list .danger").last.click()
    await expect(page.locator("#ar-list .ar-item")).to_have_count(0)

    await nav("scheduled")
    await page.locator("#sm-table-body .sm-row-check").last.check()
    await page.route("**/api/*/scheduled_messages/**", failed_request)
    for action in ["#sm-table-body .toggle", "#sm-table-body .danger", "#sm-bulk-delete"]:
        await page.locator(action).last.click()
        await expect(page.locator("#sm-msg")).to_contain_text("本地模拟暂时失败")
        await expect(page.locator("#sm-table-body .sm-row-check").last).to_be_checked()
    await page.unroute("**/api/*/scheduled_messages/**", failed_request)
    await page.locator("#sm-bulk-delete").click()
    await expect(page.locator("#sm-table-body .sm-row-check")).to_have_count(0)

    for tab, control, rows in [
        ("quick-replies", "#qr-list .qr-del", "#qr-list .qr-del"),
        ("filters", "#fl-list .danger", "#fl-list .danger"),
        ("force-sub", "#fsub-list .danger", "#fsub-list .danger"),
        ("staff", "#staff-list .staff-del", "#staff-list .staff-del"),
    ]:
        await nav(tab)
        target = page.locator(rows)
        delete_control = page.locator(control)
        if tab == "filters":
            target = page.locator("#fl-list .fl-item").filter(has_text=f"本地过滤{label}")
            delete_control = target.locator(".danger")
        before = await target.count()
        await delete_control.last.click()
        await expect(target).to_have_count(before - 1)

    # Force-sub rules draft and saved rules are independent of the channel list.
    await nav("force-sub")
    await page.locator("#fsub-open-settings").click()
    await page.locator("#fsub-msg-text").fill("本地订阅草稿")
    await nav("stats")
    await nav("force-sub")
    await expect(page.locator("#fsub-msg-text")).to_be_visible()
    await expect(page.locator("#fsub-msg-text")).to_have_value("本地订阅草稿")
    await page.locator("#fsub-save-settings").click()
    await expect(page.locator("#fsub-save-msg-result")).to_contain_text("已保存")

    await nav("broadcast")
    await page.locator("#bc-send").click()
    await expect(page.locator("#bc-msg")).to_contain_text("请填写")
    await page.locator("#bc-text").fill("仅草稿，绝不发送")
    await nav("settings")
    await nav("broadcast")
    await expect(page.locator("#bc-text")).to_have_value("仅草稿，绝不发送")
    result["pages"].append("broadcast")

    await nav("guard")
    await expect(page.locator("#guard-mode")).to_be_enabled()
    await page.locator("#guard-mode").select_option("standard")
    await page.locator("#guard-threshold").fill("8")
    await nav("settings")
    await nav("guard")
    await expect(page.locator("#guard-threshold")).to_have_value("8")
    await page.locator("#guard-save").click()
    await expect(page.locator("#guard-msg")).to_contain_text("已保存")
    await page.locator("#guard-user-id").fill("123456")
    await page.locator("#guard-user-trust").click()
    await expect(page.locator("#guard-user-msg")).to_contain_text("已人工信任")
    result["pages"].append("guard")

    await nav("users")
    await expect(page.locator("#ops-users-list")).to_contain_text("Local Test")
    await page.locator(".ops-edit").first.click()
    await page.locator("#ops-notes").fill("本地备注草稿")
    await nav("settings")
    await nav("users")
    await expect(page.locator("#ops-notes")).to_have_value("本地备注草稿")
    await page.locator("#ops-save-user").click()
    await expect(page.locator("#ops-edit-msg")).to_contain_text("已保存")
    await page.locator("#ops-session-filter").select_option("resolved")
    await expect(page.locator("#ops-users-list")).to_contain_text("暂无用户")
    await page.locator("#ops-session-filter").select_option("")
    result["pages"].append("users")

    await nav("banned")
    await page.locator("#ban-uid").fill("123456")
    await page.locator("#ban-submit").click()
    await expect(page.locator("#banned-list")).to_contain_text("123456")
    await page.locator("#banned-list .btn-unban").first.click()
    await expect(page.locator("#banned-list")).to_contain_text("暂无封禁")
    result["pages"].append("banned")

    await nav("logs")
    await page.locator("#logs-reason").select_option("guard")
    await page.locator("#logs-refresh").click()
    await expect(page.locator("#logs-summary")).to_contain_text("当前筛选")
    await expect(page.locator("#logs-list")).to_contain_text("本地演示日志")
    await page.route("**/api/*/ban/*", failed_request)
    await page.locator("#logs-list .btn-ban-log").first.click()
    await expect(page.locator("#logs-msg")).to_contain_text("本地模拟暂时失败")
    await page.unroute("**/api/*/ban/*", failed_request)
    await page.locator("#logs-list .btn-ban-log").first.click()
    await expect(page.locator("#logs-msg")).to_contain_text("已封禁")
    await nav("banned")
    await page.locator("#banned-list .btn-unban").first.click()
    await expect(page.locator("#banned-list")).to_contain_text("暂无封禁")
    result["pages"] += ["logs", "settings", "stats"]
    assert set(result["pages"]) == set(TABS)
    for tab in TABS:
        await nav(tab)
        assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), tab
    # Resize while open/closed never resurrects a docked rail or loses the modal state.
    await opened()
    await page.set_viewport_size({"width": 320, "height": 640})
    await expect(page.locator("#sidebar-hide")).to_be_visible()
    await page.keyboard.press("Escape")
    await closed()
    await page.set_viewport_size({"width": 1280 if label == "desktop" else 390, "height": 850})
    await closed()
    result["checks"] = ["initial-hidden", "legacy-preferences-ignored", "no-content-shift", "menu-no-overlap", "close-button", "backdrop", "escape", "repeat-open-close", "focus-trap-return", "keyboard-enter", "13-menus", "current-page", "real-form-drafts", "local-saves", "real-row-edit-delete", "failed-load-retry", "failed-delete-toggle-bulk-retry", "log-ban-visible-feedback", "theme", "groups", "320px-resize", "no-horizontal-overflow"]


async def main():
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    report = {"ok": False, "environment": "isolated loopback + temporary SQLite + synthetic tenant", "viewports": []}
    blocked = []
    original_connect = socket.socket.connect

    def local_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and address[0] not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError("External network disabled in drawer check")
        return original_connect(sock, address)

    try:
        with tempfile.TemporaryDirectory(prefix="qa_drawer_") as temp, patch.object(socket.socket, "connect", local_connect):
            Database._instance = None
            db = Database(db_path=str(Path(temp) / "local.sqlite"))
            tid = db.add_tenant(token=_TOKEN, owner_user_id=42, bot_id=999, bot_username="offline_test", bot_name="本地演示机器人")
            db.upsert_tenant_user(tid, 123456, "local_test", "Local Test")
            db.add_intercept_log(tid, "guard", user_id=123456, message_summary="本地演示日志", rule="本地规则")
            async with TestServer(create_app()) as server, async_playwright() as playwright:
                browser = await playwright.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH"), headless=True, args=["--no-sandbox", "--disable-background-networking", "--disable-component-update", "--no-first-run"])
                report["chromium"] = browser.version
                origin = str(server.make_url("/")).rstrip("/")
                for label, width in [("desktop", 1280), ("mobile", 390)]:
                    context = await browser.new_context(viewport={"width": width, "height": 850}, is_mobile=label == "mobile", has_touch=label == "mobile", service_workers="block")
                    page = await context.new_page()
                    page.set_default_timeout(7000)
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.on("dialog", lambda dialog: asyncio.create_task(dialog.accept()))

                    async def route(request_route):
                        url = request_route.request.url
                        if url.startswith(origin + "/"):
                            await request_route.continue_()
                        else:
                            blocked.append(url.split("?")[0])
                            await request_route.fulfill(status=200, body="", content_type="text/javascript")

                    await context.route("**/*", route)
                    await page.add_init_script("window.Telegram={WebApp:{ready(){},expand(){},initData:" + json.dumps(_make_init_data(42)) + "}};localStorage.setItem('bh_sidebar_mode','collapsed');localStorage.setItem('bh_sidebar_mode_desktop','');localStorage.setItem('bh_theme','light');")
                    entry = {"viewport": label, "width": width, "pages": []}
                    report["viewports"].append(entry)
                    await page.goto(origin + f"/?tenant_id={tid}", wait_until="domcontentloaded")
                    try:
                        await exercise(page, label, entry)
                        assert not errors, errors
                        entry["ok"] = True
                        print(label + ": PASS", flush=True)
                    except Exception:
                        entry["page_errors"] = errors
                        await page.screenshot(path=str(EVIDENCE / f"{label}-failure.png"))
                        raise
                    finally:
                        await context.close()
                await browser.close()
            db.close()
            Database._instance = None
        report["ok"] = True
    except Exception as error:
        report["error"] = str(error)
        raise
    finally:
        report["blocked_external_resources"] = sorted(set(blocked))
        (EVIDENCE / "results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print("Evidence: " + str(EVIDENCE), flush=True)


if __name__ == "__main__":
    asyncio.run(main())
