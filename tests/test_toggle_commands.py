"""四个管理员开关的行为契约；同一组测试用于重构前后。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest

from modules.auto_reply_module import AutoReplyModule

COMMANDS = [
    ("antiflood", True, "防刷屏过滤器", "防刷屏过滤器", ""),
    ("alphabet_latin", False, "拉丁字母（英文）屏蔽", "拉丁字母屏蔽", ""),
    ("filter_auto_ban", False, "命中过滤词自动封禁", "命中过滤词自动封禁", ""),
    (
        "block_via_bot", False, "第三方机器人转发消息拦截", "第三方机器人转发消息拦截",
        "\n开启后，任何「通过其他机器人」转发来的消息将被直接拦截，不再送达管理员。",
    ),
]


@pytest.fixture(params=COMMANDS, ids=[item[0] for item in COMMANDS])
def command(request):
    return request.param


def make_case(role, args):
    module = AutoReplyModule.__new__(AutoReplyModule)
    module.tenant_id = 17
    module.admin_id = 99
    module.db = Mock()
    module.db.has_min_role.return_value = role == "admin"
    update = SimpleNamespace(
        effective_user=SimpleNamespace(id=99 if role == "owner" else 7),
        message=SimpleNamespace(reply_text=AsyncMock()),
    )
    return module, update, SimpleNamespace(args=args)


def assert_permission_check(module, role):
    if role == "owner":
        module.db.has_min_role.assert_not_called()
    else:
        module.db.has_min_role.assert_called_once_with(17, 7, "admin")


@pytest.mark.parametrize("role", ["owner", "admin"])
@pytest.mark.parametrize("args", [["on"], ["OFF"], ["On", "ignored"], ["off", "on"]])
async def test_toggle_write(command, role, args):
    key, _, label, _, _ = command
    module, update, ctx = make_case(role, args)
    await getattr(module, f"cmd_{key}")(update, ctx)
    enabled = args[0].lower() == "on"
    assert_permission_check(module, role)
    module.db.set_setting.assert_called_once_with(17, key, "1" if enabled else "0")
    module.db.get_bool_setting.assert_not_called()
    update.message.reply_text.assert_awaited_once_with(
        f"✅ {label}已{'开启' if enabled else '关闭'}。"
    )
    assert module.db.mock_calls == (
        ([] if role == "owner" else [call.has_min_role(17, 7, "admin")])
        + [call.set_setting(17, key, "1" if enabled else "0")]
    )


@pytest.mark.parametrize("role", ["owner", "admin"])
@pytest.mark.parametrize("args", [[], None, ["invalid"], [" on"], ["off "], [""], ["1"]])
@pytest.mark.parametrize("stored", [None, True, False])
async def test_toggle_query(command, role, args, stored):
    key, default, _, current_label, note = command
    module, update, ctx = make_case(role, args)
    enabled = default if stored is None else stored
    module.db.get_bool_setting.return_value = enabled
    await getattr(module, f"cmd_{key}")(update, ctx)
    assert_permission_check(module, role)
    module.db.get_bool_setting.assert_called_once_with(17, key, default)
    module.db.set_setting.assert_not_called()
    update.message.reply_text.assert_awaited_once_with(
        f"{current_label}当前：{'开启' if enabled else '关闭'}。\n用法：/{key} on｜off{note}"
    )
    assert module.db.mock_calls == (
        ([] if role == "owner" else [call.has_min_role(17, 7, "admin")])
        + [call.get_bool_setting(17, key, default)]
    )


@pytest.mark.parametrize("args", [[], ["on"], ["off"], ["invalid"]])
async def test_toggle_denied_without_read_write_or_reply(command, args):
    key = command[0]
    module, update, ctx = make_case("user", args)
    await getattr(module, f"cmd_{key}")(update, ctx)
    assert module.db.mock_calls == [call.has_min_role(17, 7, "admin")]
    update.message.reply_text.assert_not_called()


@pytest.mark.parametrize("args", [[], ["on"], ["off"]])
async def test_toggle_real_database_tenant_isolation(command, args, db):
    key, default, _, _, _ = command
    module, update, ctx = make_case("owner", args)
    module.db = db
    db.set_setting(23, key, "sentinel")
    await getattr(module, f"cmd_{key}")(update, ctx)
    assert db.get_setting(23, key) == "sentinel"
    if args:
        assert db.get_setting(17, key) == ("1" if args[0] == "on" else "0")
    else:
        assert db.get_setting(17, key) is None
        assert db.get_bool_setting(17, key, default) is default


def test_toggle_line_budget_includes_shared_logic():
    """原四命令共 56 行；共享逻辑也计入预算，不靠忽略文档字符串减行。"""
    import ast
    import inspect

    source = inspect.getsource(AutoReplyModule)
    lines = source.splitlines()
    methods = ast.parse(source).body[0].body
    names = {f"cmd_{item[0]}" for item in COMMANDS} | {"_toggle_setting"}
    nodes = [node for node in methods if isinstance(node, ast.AsyncFunctionDef)
             and node.name in names]
    assert {node.name for node in nodes} == names
    count = sum(
        bool(line.strip()) and not line.lstrip().startswith("#")
        for node in nodes
        for line in lines[node.lineno - 1:node.end_lineno]
    )
    assert count <= 56 // 2, f"四命令及共享逻辑共 {count} 行，超过减半预算 28 行"
    # 不允许以同一物理行放多个语句来满足预算。
    statement_lines = [node.lineno for method in nodes for node in ast.walk(method)
                       if isinstance(node, ast.stmt)]
    assert len(statement_lines) == len(set(statement_lines))
