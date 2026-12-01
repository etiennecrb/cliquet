import anyio
import mcp_types as types
import pytest
from fastmcp import Client as BuilderClient

from cliquet_server.apps import Apps
from cliquet_server.builder.steps import STEPS, WrongArguments

from .server_helpers import me_server

# The builder's steps, by what they work on, as a program will call them on `builder`.
NAMES = {
    "the app": ["create", "overview", "read_change", "read_error", "publish", "delete"],
    "the draft's files": [
        "list_files",
        "read_file",
        "write_file",
        "edit_file",
        "delete_file",
        "restore",
        "discard",
    ],
    "its checks": ["check", "test"],
    "its preview": ["screenshot", "click", "restart_preview", "stop_preview"],
    "what a view may use": ["find_icons", "find_classes"],
}


def test_the_table_holds_each_step_once_in_order() -> None:
    assert [step.name for step in STEPS.values()] == [
        name for names in NAMES.values() for name in names
    ]
    for part, names in NAMES.items():
        assert all(STEPS[name].part == part for name in names), part
    # Each is one line, for a list of them.
    assert all("\n" not in step.does and len(step.does) < 300 for step in STEPS.values())
    # The steps that run in the owner's sandbox, each a run.
    running = {name for name, step in STEPS.items() if step.sandbox}
    assert running == {"publish", "check", "test", "screenshot", "click", "restart_preview"}
    assert STEPS["read_file"].signature() == "read_file(path, offset=1, limit=1000)"
    assert STEPS["click"].signature() == ("click(view, steps, role=None, width=768, theme='light')")


def test_each_step_s_tool_takes_the_step_s_arguments(apps: Apps) -> None:
    async def listed() -> dict[str, types.Tool]:
        async with BuilderClient(me_server(apps)) as client:
            return {tool.name: tool for tool in await client.list_tools()}

    tools = anyio.run(listed)
    for step in STEPS.values():
        if step.tool is None:
            # It has no tool of its own: delete_app deletes a published app too.
            assert step.name == "delete"
            continue
        tool = tools[step.tool.name]
        takes = list(step.arguments.model_fields)
        assert list(tool.input_schema["properties"]) == (["app"] if step.on_app else []) + takes
        assert tool.description == step.does
        assert tool.title == step.tool.title


def test_a_step_checks_its_arguments_in_plain_words() -> None:
    read = STEPS["read_file"]

    assert read.given({"path": "app.py"}) == {"path": "app.py", "offset": 1, "limit": 1000}
    with pytest.raises(WrongArguments) as wrong:
        read.given({"path": "app.py", "limit": 0})
    assert "limit" in str(wrong.value)
    assert str(wrong.value).endswith("read_file takes path, offset and limit.")
    with pytest.raises(WrongArguments, match="lines"):
        read.given({"path": "app.py", "lines": 3})
    with pytest.raises(WrongArguments) as wrong:
        STEPS["overview"].given({"commit": "abc"})
    assert str(wrong.value) == "overview doesn't take commit. It takes no arguments."
