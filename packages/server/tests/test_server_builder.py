import json
import re

import anyio
import httpx
import pytest
from fastmcp import Client as BuilderClient
from fastmcp.exceptions import ToolError
from starlette.testclient import TestClient

from cliquet.files import Kind
from cliquet.limits import MAX_QUERY_ANSWER
from cliquet.worker import json_length
from cliquet_server.app import create_app
from cliquet_server.apps import Apps
from cliquet_server.builder import Builder, BuilderError
from cliquet_server.builder.docs import EXAMPLES, GUIDES
from cliquet_server.builder.steps import STEPS, WrongArguments
from cliquet_server.db import Right
from cliquet_server.executor import LocalExecutor
from cliquet_server.me import (
    ACCEPT,
    ASK_FILE,
    DECLINE,
    DESCRIBE,
    LEAVE,
    LIST,
    RUN,
    SCREEN,
    SHOW,
    UPLOAD_FILE,
)
from cliquet_server.settings import Settings, SettingsError
from cliquet_server.tooling import OPEN_PAGE

from .server_helpers import (
    NOW,
    app_client,
    app_token,
    blocked_build,
    draft_example,
    draft_files,
    failing_build,
    me_server,
    one_unexpected,
    published_before_manifests_were_kept,
    running,
    signed_in,
    unexpected,
)

BASE = "http://127.0.0.1:8800"
ISSUER = "https://example.eu.auth0.com/"


def test_read_app_overview_of_a_published_app(shop, builder: Builder) -> None:
    info = builder.read_app_overview("etienne", "shop")

    assert info["app"] == "shop"
    assert info["published"] is True
    assert info["web_url"] == f"{BASE}/apps/etienne/shop"
    # The person's assistant opens it from their own endpoint; an agent on its own uses the
    # app's, with a token limited to it.
    assert info["assistant_url"] == f"{BASE}/me/mcp"
    assert info["agent_url"] == f"{BASE}/apps/etienne/shop/mcp"
    assert info["tokens_url"] == f"{BASE}/tokens?app=etienne/shop"
    # The builder is the owner's, who downloads the app's data and history from its page.
    assert info["download_url"] == f"{BASE}/manage/etienne/shop/download"
    assert info["web_urls"] == {
        "owner": f"{BASE}/apps/etienne/shop/owner",
        "staff": f"{BASE}/apps/etienne/shop/staff",
    }
    assert info["next"].startswith(
        f"The web pages: [Shop]({BASE}/apps/etienne/shop), "
        f"[Shop - owner]({BASE}/apps/etienne/shop/owner), "
    )
    assert "MCP addresses, assistant_url and agent_url, as code to copy" in info["next"]
    # How to show the app on any host, said where every host gives it to the model.
    assert f"show the person the app with show_app. Otherwise: {OPEN_PAGE}" in info["next"]
    tools = {tool["name"]: tool for tool in info["tools"]}
    assert tools["record_sale"]["kind"] == "action"
    assert tools["record_sale"]["roles"] == ["owner", "staff"]
    assert tools["shelves"]["kind"] == "view"
    assert "Stock never goes below zero" in info["rules"]
    # By history's keys, the commit first, which read_change takes.
    (published,) = info["latest_changes"]
    assert list(published) == [
        "commit",
        "time",
        "caller",
        "role",
        "agent",
        "action",
        "remark",
        "files",
    ]
    assert published["action"] == "app_publish" and len(published["commit"]) == 40
    assert info["errors"]["count"] == 0 and info["errors"]["latest"] == []
    assert info["version"]


def test_read_app_overview_of_an_app_that_can_t_be_started(
    shop, apps: Apps, builder: Builder, monkeypatch
) -> None:
    up = builder.read_app_overview("etienne", "shop")
    apps.forget("etienne", "shop")

    with failing_build(apps, "shop", monkeypatch):
        info = builder.read_app_overview("etienne", "shop")

    assert info["problem"] == "The live version can't be started: the sandbox is away"
    assert info["next"].startswith("Read the start's error with builder.read_error(")
    # The rest comes from what its publish kept, and from its repository, as after a
    # breaking change: what a fix needs to know.
    same = ("version", "description", "web_urls", "tools", "rules", "latest_changes")
    assert {key: info[key] for key in same} == {key: up[key] for key in same}
    assert info["members"] == up["members"]
    assert info["versions"] == up["versions"]


def test_read_app_overview_of_an_app_still_starting(
    shop, apps: Apps, builder: Builder, monkeypatch
) -> None:
    up = builder.read_app_overview("etienne", "shop")
    apps.forget("etienne", "shop")
    # The call's deadline is used: the start goes on in the background.
    monkeypatch.setattr(apps, "builder_wait", 0)

    with blocked_build(apps, "shop", monkeypatch, only_starts=True):
        info = builder.read_app_overview("etienne", "shop")

    assert info["problem"] == "The live version is still starting."
    assert info["next"] == "Call builder.overview() again in a minute."
    assert info["tools"] == up["tools"] and info["version"] == up["version"]


def test_read_app_overview_of_an_old_app_that_can_t_be_started(
    shop, apps: Apps, builder: Builder, monkeypatch
) -> None:
    apps.forget("etienne", "shop")
    published_before_manifests_were_kept(apps.database, "etienne", "shop")

    with failing_build(apps, "shop", monkeypatch):
        info = builder.read_app_overview("etienne", "shop")

    # Published before its manifest was kept: why, its errors and its download only.
    assert info["problem"] == "The live version can't be started: the sandbox is away"
    assert "tools" not in info and "version" not in info
    assert info["download_url"] == f"{BASE}/manage/etienne/shop/download"


def test_read_app_overview_of_an_unknown_app_says_what_to_do(builder: Builder) -> None:
    with pytest.raises(BuilderError) as error:
        builder.read_app_overview("etienne", "nope")

    assert "list_apps" in str(error.value)
    assert 'code="builder.create()"' in str(error.value)


def test_read_app_overview_of_an_unpublished_app(apps: Apps, builder: Builder) -> None:
    apps.database.create_app("etienne", "draft", NOW)

    info = builder.read_app_overview("etienne", "draft")

    assert info["published"] is False
    assert "builder.publish(remark)" in info["note"]


def test_the_tools_are_served_over_mcp(shop, apps: Apps, settings: Settings) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            names = {tool.name for tool in await client.list_tools()}
            assert {"list_apps", "build_app"} <= names
            assert "docs()" in (client.instructions or "")
            note = {"instructions.md": "Notes."}
            result = await client.call_tool("build_app", {"app": "etienne/shop", "files": note})
            assert "Wrote instructions.md" in result.content[-1].text
            # An app is named alone or as the caller's own owner/name: never another's.
            with pytest.raises(ToolError, match="Only sam builds sam/shop"):
                await client.call_tool("build_app", {"app": "sam/shop", "files": note})

    anyio.run(main)


def test_the_tools_run_in_the_builder_s_own_threads(
    apps: Apps, builder: Builder, monkeypatch: pytest.MonkeyPatch
) -> None:
    borrowed = []
    builder.create_app("etienne", "notes")
    asked = Builder.ask_for_file

    def counted(self: Builder, login: str, app: str, path: str) -> dict[str, object]:
        # A builder's tool holds none of the default threads that pages and app calls need.
        default = anyio.to_thread.current_default_thread_limiter
        borrowed.append(anyio.from_thread.run_sync(lambda: default().borrowed_tokens))
        return asked(self, login, app, path)

    monkeypatch.setattr(Builder, "ask_for_file", counted)

    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            answer = await client.call_tool(
                "ask_for_data_file", {"app": "notes", "path": "data/notes.csv"}
            )
            assert answer.structured_content["app"] == "notes"

    anyio.run(main)
    assert borrowed == [0]


TOOLS = {
    "build_app",
    "docs",
    "preview_app",
    "ask_for_data_file",
    "delete_app",
    "preview_call",
    "upload_file",
    "share_app",
    "revoke_share",
    "create_token",
    "issue_token",
    "list_tokens",
    "revoke_token",
    "create_webhook",
    "list_webhooks",
    "delete_webhook",
}


# Only the screens and the builder's panels call these: the model never sees them.
APP_ONLY = {"preview_call", "upload_file", "issue_token", UPLOAD_FILE, SCREEN}
# The person's endpoint's own tools, which a builder sees before the builder's.
ME_TOOLS = {
    LIST,
    DESCRIBE,
    RUN,
    SHOW,
    SCREEN,
    ACCEPT,
    DECLINE,
    LEAVE,
    ASK_FILE,
    UPLOAD_FILE,
}


def test_the_tools_have_the_new_names(apps: Apps, settings: Settings) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            tools = {
                tool.name: tool for tool in await client.list_tools() if tool.name not in ME_TOOLS
            }
        assert set(tools) == TOOLS
        for name, tool in tools.items():
            if name in APP_ONLY:
                assert tool.meta["ui"]["visibility"] == ["app"], name
            else:
                assert "visibility" not in (tool.meta or {}).get("ui", {}), name
        assert list(tools["build_app"].input_schema["properties"]) == [
            "app",
            "code",
            "files",
            "edits",
            "role",
        ]
        assert set(tools["ask_for_data_file"].input_schema["properties"]) == {"app", "path"}
        # Each of build_app's edits lists edit_file's arguments, so a model sees what it needs.
        edits = tools["build_app"].input_schema["properties"]["edits"]
        edit = next(one for one in edits["anyOf"] if one.get("type") == "array")["items"]
        assert edit == STEPS["edit_file"].schema()
        assert edit["required"] == ["path", "new"]
        assert edit["properties"]["size"]["description"] == "The file's size in bytes, as read."
        assert tools["build_app"].annotations.destructive_hint is True
        assert tools["build_app"].annotations.open_world_hint is False
        assert tools["delete_app"].annotations.destructive_hint is True
        # A model picks a guide or an example from the schema, not from a guess.
        topic = tools["docs"].input_schema["properties"]["topic"]
        assert topic["anyOf"][0]["enum"] == [*GUIDES, *EXAMPLES]
        assert list(tools["docs"].input_schema["properties"]) == ["topic", "part", "search"]
        # Each description is one paragraph, whatever the docstring's line breaks.
        assert all("\n" not in (tool.description or "") for tool in tools.values())

    anyio.run(main)


# What a model reads of each tool before its first call, in bytes: its name, title,
# description and input schema, never the host's own `_meta`. Every conversation carries them
# all, so details go in the guides and in the answers. The rules of the server's instructions
# are in them too, as some hosts never give the model the instructions.
# The person's tools are everyone's, a user's who never builds too: about 8.1 KB, of which
# ask_for_app_file is 0.65 KB, leave_group 0.4 KB and execute 3 KB, with the positional
# arguments it describes.
MAX_ME_TOOLS_SIZE = 8_200
# The builder's tools that a model calls, besides the person's: about 10.8 KB, of which
# build_app is 2.9 KB with the arguments of each edit and the list of the builder's functions,
# and the webhooks' three 1.5 KB.
MAX_BUILDER_TOOLS_SIZE = 10_900


def test_the_tool_definitions_stay_short(apps: Apps, settings: Settings) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            listed = await client.session.list_tools()
        seen = {"name", "title", "description", "input_schema"}
        sizes = {
            tool.name: len(json.dumps(tool.model_dump(mode="json", by_alias=True, include=seen)))
            for tool in listed.tools
            # The model never sees the tools that only a screen or the upload panel calls.
            if tool.name not in APP_ONLY
        }
        assert set(sizes) == (ME_TOOLS | TOOLS) - APP_ONLY
        mine = {name: size for name, size in sizes.items() if name in ME_TOOLS}
        built = {name: size for name, size in sizes.items() if name not in ME_TOOLS}
        assert sum(mine.values()) <= MAX_ME_TOOLS_SIZE, sorted(mine.items(), key=lambda s: -s[1])
        assert sum(built.values()) <= MAX_BUILDER_TOOLS_SIZE, sorted(
            built.items(), key=lambda s: -s[1]
        )

    anyio.run(main)


# What each builder tool does, as its annotations tell the host: "reads", "writes", or
# "destroys" what the person keeps. A new tool must say which.
WHAT_TOOLS_DO = {
    "ask_for_data_file": "reads",
    "docs": "reads",
    "list_tokens": "reads",
    "list_webhooks": "reads",
    # This lays out the draft's view, which prepares the draft and writes its app.py.lock.
    "preview_app": "writes",
    # This changes only the preview, a throwaway copy.
    "preview_call": "writes",
    # This puts the file the person chose in the panel into the draft, as the upload page does.
    "upload_file": "writes",
    # These hand out access, which revoke_share and revoke_token take back.
    "share_app": "writes",
    "create_token": "writes",
    "issue_token": "writes",
    # This has an app call a runner's address, which delete_webhook stops.
    "create_webhook": "writes",
    # This writes the draft's files, then runs a program that may publish the draft, whose
    # migration may rewrite the live data, or delete an app never published.
    "build_app": "destroys",
    "delete_app": "destroys",
    # These take back access the person gave.
    "revoke_share": "destroys",
    "revoke_token": "destroys",
    "delete_webhook": "destroys",
}


# The tools that change something whose call, made again with the same arguments, changes
# nothing more: it does the same again, or is refused, as a second delete is. A host may make
# such a call again, such as after a timeout.
IDEMPOTENT = {
    "delete_app",
    "preview_app",
    "share_app",
    "revoke_share",
    "revoke_token",
    "delete_webhook",
}

# What a host shows the person for each tool, such as in the prompt that asks them to allow it.
TITLES = {
    "build_app": "Build an app",
    "ask_for_data_file": "Ask for a data file",
    "upload_file": "Upload a data file",
    "delete_app": "Delete an app",
    "docs": "Read the docs on building",
    "preview_app": "Show a view of the preview",
    "preview_call": "Call the preview from a view",
    "share_app": "Share an app",
    "revoke_share": "Revoke a share",
    "create_token": "Create a token",
    "issue_token": "Create a token from the panel",
    "list_tokens": "List your tokens",
    "revoke_token": "Revoke a token",
    "create_webhook": "Create a webhook",
    "list_webhooks": "List an app's webhooks",
    "delete_webhook": "Delete a webhook",
}


def test_each_tool_s_annotations_say_what_it_does(apps: Apps, settings: Settings) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            tools = await client.list_tools()
        found, repeats, titles = {}, set(), {}
        for tool in (tool for tool in tools if tool.name not in ME_TOOLS):
            titles[tool.name] = tool.title
            hints = tool.annotations
            assert hints is not None, tool.name
            if hints.read_only_hint:
                # MCP reads the idempotent hint only for a tool that writes.
                assert hints.idempotent_hint is None, tool.name
                found[tool.name] = "reads"
            else:
                assert hints.read_only_hint is False, tool.name
                assert hints.destructive_hint is not None, tool.name
                assert hints.idempotent_hint is not None, tool.name
                found[tool.name] = "destroys" if hints.destructive_hint else "writes"
                if hints.idempotent_hint:
                    repeats.add(tool.name)
        assert found == WHAT_TOOLS_DO
        assert repeats == IDEMPOTENT
        assert titles == TITLES

    anyio.run(main)


def test_create_takes_no_example(builder: Builder) -> None:
    made = builder.create_app("etienne", "tasks")

    assert {"app.py", "instructions.md", "tests/test_app.py"} <= set(made["files"])
    assert not any(
        path.startswith("data/") for path in draft_files(builder.drafts, "etienne", "tasks")
    )

    with pytest.raises(WrongArguments, match="create doesn't take example"):
        STEPS["create"].given({"example": "stock"})


def test_an_error_reaches_the_assistant_as_text(shop, apps: Apps, settings: Settings) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            with pytest.raises(ToolError, match=r"builder\.create\(\)"):
                await client.call_tool("build_app", {"app": "nope", "files": {"app.py": ""}})

    anyio.run(main)


def test_a_tool_s_refusal_is_not_unexpected(
    shop, apps: Apps, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(apps)) as client:
            with pytest.raises(ToolError, match=r"builder\.create\(\)"):
                await client.call_tool("build_app", {"app": "nope", "files": {"app.py": ""}})

    anyio.run(main)
    assert not unexpected(caplog)


def test_a_tool_that_crashes_is_logged_once_as_unexpected(
    shop,
    apps: Apps,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def broken(*args: object, **options: object) -> None:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(apps.database, "app", broken)

    async def main() -> str:
        async with BuilderClient(me_server(apps)) as client:
            with pytest.raises(ToolError) as error:
                await client.call_tool("build_app", {"app": "shop", "files": {"app.py": ""}})
            return str(error.value)

    said = anyio.run(main)
    # The assistant reads Cliquet's fixed words and the id, never the crash's text. The id is
    # the server's operator's, not one read_error reads, and the words say so.
    told = re.fullmatch(
        r"Cliquet failed on this call, not the app\. Try again in a moment\. If it fails "
        r"again, give the person error (e-[0-9a-f]{12}) for the server's operator: "
        r"builder\.read_error can't read it\.",
        said,
    )
    assert told is not None, said
    record = one_unexpected(caplog, RuntimeError)
    assert record.getMessage() == (
        f"unexpected: error {told.group(1)}: the builder's tool build_app failed: "
        "RuntimeError: the database went away"
    )


def test_without_a_login_the_builder_refuses(apps: Apps, settings: Settings) -> None:
    no_login = Settings.from_env({"CLIQUET_DATA_DIR": str(settings.data_dir)})
    unsigned = Apps(no_login, apps.database, apps.executor, clock=lambda: NOW)

    async def main() -> None:
        async with BuilderClient(me_server(unsigned)) as client:
            assert "build_app" not in {tool.name for tool in await client.list_tools()}
            with pytest.raises(ToolError, match="Sign in"):
                await client.call_tool("build_app", {"app": "shop", "code": "builder.check()"})

    anyio.run(main)
    unsigned.close()


def test_me_serves_the_builder_next_to_the_apps(server, address: str) -> None:
    # Its old address is gone, whatever the sign-in.
    assert httpx.post(f"{address}/builder/mcp", json={}).status_code == 410

    async def main() -> None:
        # A token, as on an app's endpoint: under the development login, any value.
        async with app_client(address, "/me/mcp", "dev") as me:
            names = {tool.name for tool in (await me.list_tools()).tools}
            assert {"build_app", "docs", LIST} <= names
        token = app_token(server, "staff")
        async with app_client(address, "/apps/etienne/shop/mcp", token) as app:
            names = {tool.name for tool in (await app.list_tools()).tools}
            assert {"execute", "till"} <= names

    anyio.run(main)


def test_the_builder_can_be_off(tmp_path, executor: LocalExecutor) -> None:
    settings = Settings.from_env({"CLIQUET_DATA_DIR": str(tmp_path / "off")})
    app = create_app(settings, executor=executor, clock=lambda: NOW)
    database = app.state.apps.database
    ann = database.person_for(ISSUER, "auth0|ann", "ann@example.com", "ann", NOW)
    database.grant("ann", Right.BUILD)
    _, token = database.create_token(ann.id, "laptop", NOW)

    async def names(address: str) -> set[str]:
        async with app_client(address, "/me/mcp", token) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    with running(app) as address:
        listed = anyio.run(names, address)
    with TestClient(app) as client:
        home = client.get("/", follow_redirects=False)

    # Nobody signs in on the web here: the console only says how the server is used.
    assert home.status_code == 404 and "No web pages here" in home.text
    assert app.state.builder is None
    # Even a person who may build gets the person's tools alone.
    assert listed == ME_TOOLS


def test_the_home_page_shows_how_to_build_an_app(server) -> None:
    with signed_in(server) as client:
        home = client.get("/").text
        asked = client.get("/?new").text
        build = client.get("/build", follow_redirects=False)

    # With an app of their own, the guide waits for the New app button.
    assert "Build a new app" not in home and 'href="/?new#new-app"' in home
    assert "Build a new app" in asked
    assert f"{BASE}/me/mcp" in asked
    assert "builder/mcp" not in asked
    assert "Connect your AI assistant" in asked
    # Each idea starts near one of the examples.
    assert "meeting rooms" in asked and "deployed environments" in asked
    assert "household accounts" in asked
    # The build page's old address leads to it.
    assert build.status_code == 303 and build.headers["location"] == "/?new#new-app"


def test_the_build_page_warns_about_a_remote_development_login(
    tmp_path, executor: LocalExecutor
) -> None:
    settings = Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "demo"),
            "CLIQUET_BASE_URL": "https://cliquet.example",
            "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
            "CLIQUET_DEV_LOGIN": "etienne",
            "CLIQUET_ALLOW_REMOTE_DEV_LOGIN": "1",
        }
    )
    app = create_app(settings, executor=executor, clock=lambda: NOW)

    with signed_in(app, base_url="https://testserver") as client:
        pages = [client.get("/").text, client.get("/assistants").text]

    for text in pages:
        assert "can build as etienne" in text
        assert "https://cliquet.example/me/mcp" in text
        # The steps are for a server reached over the internet: no development token.
        assert 'data-copy="https://cliquet.example/me/mcp"' in text
        assert "then <b>Add custom connector</b>" in text
        assert "Add the address above as a remote MCP server in your app." in text
        assert "Bearer dev" not in text and "cliquet-server mcp" not in text


def test_a_dev_login_needs_a_local_address(tmp_path) -> None:
    with pytest.raises(SettingsError, match="CLIQUET_ALLOW_REMOTE_DEV_LOGIN"):
        Settings.from_env(
            {
                "CLIQUET_DATA_DIR": str(tmp_path),
                "CLIQUET_BASE_URL": "https://cliquet.example",
                "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
                "CLIQUET_DEV_LOGIN": "etienne",
            }
        )


def test_the_remote_flag_allows_a_development_login(tmp_path) -> None:
    settings = Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path),
            "CLIQUET_BASE_URL": "https://cliquet.example",
            "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
            "CLIQUET_DEV_LOGIN": "Etienne",
            "CLIQUET_ALLOW_REMOTE_DEV_LOGIN": "1",
        }
    )

    assert settings.dev_login == "etienne"
    assert settings.allow_remote_dev_login is True


def test_the_remote_flag_takes_a_boolean(tmp_path) -> None:
    with pytest.raises(SettingsError, match="CLIQUET_ALLOW_REMOTE_DEV_LOGIN"):
        Settings.from_env(
            {
                "CLIQUET_DATA_DIR": str(tmp_path),
                "CLIQUET_BASE_URL": "https://cliquet.example",
                "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
                "CLIQUET_DEV_LOGIN": "etienne",
                "CLIQUET_ALLOW_REMOTE_DEV_LOGIN": "perhaps",
            }
        )


def test_ask_for_file_gives_the_link(builder: Builder) -> None:
    builder.create_app("etienne", "books")

    asked = builder.ask_for_file("etienne", "books", "data/2026/ledger.beancount")

    # A data name holds only letters, digits, ., _, - and /, which a query keeps as they are.
    assert asked["link"] == f"{BASE}/build/books/upload?path=data/2026/ledger.beancount"
    assert "builder.list_files()" in asked["next"]
    assert "builder.check()" in asked["next"]
    assert "app.<query>()" in asked["next"]
    for path in ("app.py", "data/.x", "../x", "migrate.py", "data/my ledger.beancount"):
        with pytest.raises(BuilderError):
            builder.ask_for_file("etienne", "books", path)
    with pytest.raises(BuilderError, match="no app named nope"):
        builder.ask_for_file("etienne", "nope", "data/a.csv")


def test_ask_for_file_refuses_a_published_app(shop, builder: Builder) -> None:
    with pytest.raises(BuilderError) as refused:
        builder.ask_for_file("etienne", "shop", "data/products.csv")

    assert "actions" in str(refused.value)
    assert "migration" in str(refused.value)
    # Asking never makes a draft of a published app.
    assert not builder.drafts.exists("etienne", "shop")


def numbered(count: int, width: int = 0) -> str:
    return "".join(f"line {number}".ljust(width) + "\n" for number in range(1, count + 1))


def test_read_file_in_parts(builder: Builder) -> None:
    builder.create_app("etienne", "books")
    text = numbered(2_500)
    builder.drafts.write("etienne", "books", "data/notes.txt", text.encode())

    first = builder.read_file("etienne", "books", "data/notes.txt")
    middle = builder.read_file("etienne", "books", "data/notes.txt", offset=1_001, limit=10)
    last = builder.read_file("etienne", "books", "data/notes.txt", offset=2_401, limit=2_000)

    assert first["path"] == "data/notes.txt"
    assert (first["from"], first["to"], first["lines"]) == (1, 2_500, 2_500)
    assert first["size"] == len(text)
    assert first["text"] == text and "next" not in first
    assert (middle["from"], middle["to"]) == (1_001, 1_010)
    assert middle["text"] == "".join(f"line {n}\n" for n in range(1_001, 1_011))
    assert middle["next"] == (
        "Lines 1,011 to 2,500 weren't read. Read more with offset=1011, "
        "or ask the app's queries on the preview, with app.<query>()."
    )
    assert (last["from"], last["to"], last["lines"]) == (2_401, 2_500, 2_500)
    assert last["text"].startswith("line 2401\n")
    assert "next" not in last
    assert builder.read_file("etienne", "books", "data/notes.txt", offset=2_500)["text"] == (
        "line 2500\n"
    )
    builder.drafts.write("etienne", "books", "data/empty.txt", b"")
    builder.drafts.write("etienne", "books", "data/open.txt", b"a\nb")
    empty = builder.read_file("etienne", "books", "data/empty.txt")
    assert (empty["from"], empty["to"], empty["lines"], empty["text"]) == (1, 0, 0, "")
    unended = builder.read_file("etienne", "books", "data/open.txt", offset=2)
    assert (unended["to"], unended["lines"], unended["text"]) == (2, 2, "b")
    for offset, limit in ((0, 10), (2_501, 10), (1, 0)):
        with pytest.raises(BuilderError):
            builder.read_file("etienne", "books", "data/notes.txt", offset=offset, limit=limit)


def test_read_file_reads_a_code_file_whole(builder: Builder) -> None:
    draft_example(builder, "shop")
    source = draft_files(builder.drafts, "etienne", "shop")["app.py"].decode()
    assert len(source) > 20_000

    read = builder.read_file("etienne", "shop", "app.py")

    assert read["text"] == source
    assert read["from"] == 1
    assert read["to"] == read["lines"] == source.count("\n")
    assert "next" not in read


def test_read_file_in_parts_on_live_data(shop, builder: Builder) -> None:
    live = builder.apps.repo("etienne", "shop").data(["movements.csv"])["movements.csv"].decode()
    lines = live.splitlines(keepends=True)

    part = builder.read_file("etienne", "shop", "data/movements.csv", offset=5, limit=3)

    assert (part["from"], part["to"], part["lines"]) == (5, 7, len(lines))
    assert part["size"] == len(live.encode())
    assert part["text"] == "".join(lines[4:7])
    assert "offset=8" in part["next"]
    assert not builder.drafts.sizes("etienne", "shop", kind=Kind.DATA)


def test_read_file_counts_characters_not_bytes(builder: Builder) -> None:
    builder.create_app("etienne", "books")
    accented = "".join(f"café {number} é\n" for number in range(1, 101))
    builder.drafts.write("etienne", "books", "data/cafe.txt", accented.encode())

    part = builder.read_file("etienne", "books", "data/cafe.txt", offset=10, limit=2)

    assert part["text"] == "café 10 é\ncafé 11 é\n"
    assert part["size"] == len(accented.encode())


def test_a_program_reads_a_file_by_its_size_not_its_lines(builder: Builder) -> None:
    builder.create_app("etienne", "books")
    text = numbered(5_000)
    builder.drafts.write("etienne", "books", "data/notes.txt", text.encode())
    # A line break and a quote each take two bytes of JSON.
    quoted = '"\n' * 400_000
    builder.drafts.write("etienne", "books", "data/quoted.txt", quoted.encode())
    builder.drafts.write("etienne", "books", "data/one.txt", b"x" * (MAX_QUERY_ANSWER + 1))

    whole = builder.read_file("etienne", "books", "data/notes.txt")
    some = builder.read_file("etienne", "books", "data/notes.txt", 4_000, 2_500)
    part = builder.read_file("etienne", "books", "data/quoted.txt")
    one = builder.read_file("etienne", "books", "data/one.txt")

    assert whole["text"] == text and "next" not in whole
    assert (some["from"], some["to"]) == (4_000, 5_000)
    # As much as fits a call's answer in a program, as JSON.
    assert json_length(part) <= MAX_QUERY_ANSWER < len(quoted) * 2
    assert part["to"] > 200_000 and f"offset={part['to'] + 1}" in part["next"]
    # A line longer than that isn't read: a query reads it.
    assert (one["to"], one["text"]) == (0, "")
    assert one["next"].startswith("Line 1 is longer than a program's answer may be")
    with pytest.raises(BuilderError):
        builder.read_file("etienne", "books", "data/notes.txt", limit=0)
