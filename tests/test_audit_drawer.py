"""Offline structural regression checks for the embedded Mini App drawer."""

from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Elements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.nodes = []

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))


def elements():
    parser = Elements()
    parser.feed((ROOT / "webapp/index.html").read_text())
    return parser.nodes


def test_all_thirteen_navigation_buttons_have_unique_existing_panels():
    nodes = elements()
    ids = [attrs["id"] for _, attrs in nodes if "id" in attrs]
    assert len(ids) == len(set(ids)), "Duplicate IDs break form and navigation binding"
    tabs = [attrs["data-tab"] for tag, attrs in nodes if tag == "button" and "data-tab" in attrs]
    assert len(tabs) == len(set(tabs)) == 13
    panels = {attrs["id"] for tag, attrs in nodes if tag == "section" and "tab" in attrs.get("class", "").split()}
    assert panels == {"tab-" + tab for tab in tabs}


def test_drawer_is_hidden_before_javascript_and_has_one_open_and_close_control():
    nodes = elements()
    by_id = {attrs["id"]: (tag, attrs) for tag, attrs in nodes if "id" in attrs}
    _, sidebar = by_id["sidebar"]
    assert {"hidden", "inert"} <= sidebar.keys()
    assert sidebar["role"] == "dialog"
    assert sidebar["aria-modal"] == "true"
    assert sidebar["aria-hidden"] == "true"
    assert "sidebar-toggle" not in by_id
    for name in ["sidebar-reopen", "sidebar-hide"]:
        tag, attrs = by_id[name]
        assert tag == "button" and attrs["type"] == "button"
        assert attrs["aria-label"]
    _, trigger = by_id["sidebar-reopen"]
    assert "hidden" not in trigger
    assert trigger["aria-controls"] == "sidebar"
    assert trigger["aria-expanded"] == "false"


def test_drawer_chrome_keeps_theme_and_all_existing_page_sections():
    nodes = elements()
    ids = {attrs.get("id") for _, attrs in nodes}
    assert {"theme-toggle", "app-toolbar", "current-page", "sidebar-backdrop", "content"} <= ids
    css = (ROOT / "webapp/style.css").read_text()
    assert ".sidebar.collapsed" not in css
    assert ".sidebar.drawer-open" not in css
    assert "prefers-reduced-motion" in css
    assert "[hidden]" in css
