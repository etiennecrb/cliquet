import contextlib
import copy
import io
import threading
from datetime import datetime, timedelta

import pytest

from cliquet import claims as cl
from cliquet.context import Caller
from cliquet.runtime import Committed, InvalidArguments
from cliquet.screenshot import NO_BROWSER
from cliquet_server import executor as executor_module
from cliquet_server.builder import Builder, BuilderError
from cliquet_server.builder.errors import LiveData
from cliquet_server.builder.version_changes import NO_CHANGE, manifest_changes
from cliquet_server.candidate import left_behind
from cliquet_server.executor import SandboxError
from cliquet_server.tooling import OPEN_PAGE

from .server_helpers import (
    STAFF,
    Watched,
    blocked_build,
    draft_files,
    failing_build,
    published_before_manifests_were_kept,
)

pytestmark = pytest.mark.slow


def manifest(
    *,
    actions=(),
    queries=(),
    views=(),
    rules=(),
    roles=(),
    files=(),
    claimables=(),
    inbox=(),
) -> dict:
    made = {
        "actions": list(actions),
        "queries": list(queries),
        "views": list(views),
        "invariants": [{"name": name, "description": text} for name, text in rules],
        "roles": list(roles),
        "files": list(files),
    }
    # As a real manifest, only an app that declares a kind of claim says so.
    if claimables:
        made["claimables"] = list(claimables)
    # Nor an inbox, but in an app that declares a kind of item.
    if inbox:
        made["inbox"] = list(inbox)
    return made


def claimable(name: str, roles=None, minutes=30, max_minutes=240) -> dict:
    return {
        "name": name,
        "description": name,
        "roles": roles,
        "minutes": minutes,
        "max_minutes": max_minutes,
    }


def tool(name: str, roles=None, arguments=None, result=None) -> dict:
    return {
        "name": name,
        "description": name,
        "roles": roles,
        "input_schema": arguments or {},
        "output_schema": result or {},
    }


def test_a_first_version_lists_everything() -> None:
    new = manifest(
        actions=[tool("add", arguments={"properties": {"name": {}}})],
        rules=[("unique", "Names are unique")],
    )

    changes = manifest_changes(None, new)

    assert changes[0] == "This is the app's first version."
    assert "New action add, for everyone." in changes
    assert "New rule: Names are unique." in changes


def test_tools_added_removed_and_changed() -> None:
    add = tool("add", arguments={"properties": {"name": {}}})
    assert manifest_changes(manifest(), manifest(actions=[add])) == [
        "New action add, for everyone."
    ]
    assert manifest_changes(manifest(actions=[add]), manifest()) == ["Removed action add."]
    assert manifest_changes(
        manifest(actions=[add]),
        manifest(actions=[{**add, "input_schema": {"properties": {"title": {}}}}]),
    ) == ["The arguments of action add changed."]
    assert manifest_changes(
        manifest(queries=[tool("total", result={"type": "number"})]),
        manifest(queries=[tool("total", result={"type": "string"})]),
    ) == ["The result of query total changed."]
    assert manifest_changes(
        manifest(actions=[add]), manifest(actions=[{**add, "output_schema": {"type": "integer"}}])
    ) == ["The result of action add changed."]
    # A version from before actions had results has no output_schema: it returned None.
    older = {k: v for k, v in add.items() if k != "output_schema"}
    assert manifest_changes(
        manifest(actions=[older]), manifest(actions=[{**add, "output_schema": None}])
    ) == [NO_CHANGE]
    assert manifest_changes(
        manifest(actions=[add]), manifest(actions=[{**add, "roles": ["owner"]}])
    ) == ["Action add is now for owner. It was for everyone."]


def test_a_removed_rule_is_flagged() -> None:
    changes = manifest_changes(
        manifest(rules=[("unique", "Names are unique")]),
        manifest(),
    )

    assert changes == ["Removed rule: Names are unique. Changes it refused will now pass."]


def test_roles_files_and_reworded_rules() -> None:
    assert manifest_changes(manifest(), manifest(roles=["owner"])) == ["New role owner."]
    assert manifest_changes(manifest(roles=["owner"]), manifest()) == ["Removed role owner."]
    assert manifest_changes(manifest(), manifest(files=["items.csv"])) == [
        "New data file items.csv."
    ]
    assert manifest_changes(manifest(files=["items.csv"]), manifest()) == [
        "The app no longer keeps items.csv."
    ]
    assert manifest_changes(
        manifest(rules=[("unique", "Names are unique")]),
        manifest(rules=[("unique", "Every name is unique")]),
    ) == ["Rule reworded: Every name is unique. It was: Names are unique."]


def test_a_pattern_of_data_files_says_it_matches() -> None:
    assert manifest_changes(
        manifest(files=["ledger.beancount"]), manifest(files=["**/*.beancount"])
    ) == [
        "New data files matching **/*.beancount.",
        "The app no longer keeps ledger.beancount.",
    ]
    assert manifest_changes(manifest(files=["2026/*.csv"]), manifest(files=["items.csv"])) == [
        "New data file items.csv.",
        "The app no longer keeps the files matching 2026/*.csv.",
    ]


def test_a_live_file_a_pattern_matches_is_not_left_behind() -> None:
    live = ["2026/01.beancount", "ledger.beancount", "notes.txt"]
    assert left_behind(live, ["notes.txt", "**/*.beancount"]) == []
    assert left_behind(live, ["notes.txt", "*.beancount"]) == [
        "data/2026/01.beancount is in the live data, but this version doesn't declare it. "
        "Declare it again, or remove it with a migration: see "
        'docs("publishing", "Changing the format of the data").'
    ]
    (restored,) = left_behind(live, ["**/*.beancount"], restored=True)
    assert restored.startswith("data/notes.txt is in the live data, but the restored version")


def test_kinds_of_claim_added_removed_and_changed() -> None:
    request = claimable("request", roles=["staff"])
    assert manifest_changes(manifest(), manifest(claimables=[request])) == [
        "New kind of claim request, for staff."
    ]
    assert manifest_changes(manifest(claimables=[request]), manifest()) == [
        "Removed kind of claim request. Its live claims end on time, and can't be renewed."
    ]
    assert manifest_changes(
        manifest(claimables=[request]), manifest(claimables=[{**request, "roles": None}])
    ) == ["Kind of claim request is now for everyone. It was for staff."]
    assert manifest_changes(
        manifest(claimables=[request]),
        manifest(claimables=[{**request, "minutes": 60, "max_minutes": 120}]),
    ) == [
        "A claim of kind request now lasts 60 minutes, 120 at most. "
        "It lasted 30 minutes, 240 at most."
    ]
    # Agents read a kind's description to know what its values are.
    assert manifest_changes(
        manifest(claimables=[request]),
        manifest(claimables=[{**request, "description": "A customer request"}]),
    ) == ["The description of kind of claim request changed."]


def test_a_first_version_lists_its_kinds_of_claim() -> None:
    changes = manifest_changes(None, manifest(claimables=[claimable("request")]))

    assert "New kind of claim request, for everyone." in changes


def test_the_arguments_an_action_claims() -> None:
    request = claimable("request")
    plain = tool("assign", arguments={"properties": {"request": {}, "to": {}}})
    claiming = {**plain, "claims": {"request": "request"}}
    # A manifest kept before claims has no claimables, and its actions no claims.
    assert manifest_changes(
        manifest(actions=[plain]), manifest(actions=[claiming], claimables=[request])
    ) == [
        "Action assign now claims request as request. It claimed nothing.",
        "New kind of claim request, for everyone.",
    ]
    assert manifest_changes(
        manifest(actions=[claiming], claimables=[request]),
        manifest(actions=[{**plain, "claims": {"to": "request"}}], claimables=[request]),
    ) == ["Action assign now claims to as request. It claimed request as request."]
    assert manifest_changes(
        manifest(actions=[claiming], claimables=[request]), manifest(actions=[plain])
    ) == [
        "Action assign now claims nothing. It claimed request as request.",
        "Removed kind of claim request. Its live claims end on time, and can't be renewed.",
    ]


def inbox_kind(name: str, handler=None) -> tuple[dict, dict]:
    """A kind of item, and its own kind of claim, marked `inbox`."""
    kind = {
        "name": name,
        "description": name,
        "add": ["collector"],
        "roles": ["staff"],
        "wait_minutes": 1440,
        "handler": handler,
    }
    return kind, {**claimable(name, ["staff"], 30, 120), "inbox": True}


def test_inbox_kinds_added_removed_and_changed() -> None:
    ticket, claimed = inbox_kind("ticket")
    with_ticket = manifest(claimables=[claimed], inbox=[ticket])
    # A kind of item is said once, as itself, and never as its kind of claim.
    assert manifest_changes(manifest(), with_ticket) == [
        "New inbox kind ticket, added by collector, for staff."
    ]
    assert manifest_changes(with_ticket, manifest()) == ["Removed inbox kind ticket."]
    status, status_claimed = inbox_kind("status", handler="copy_status")
    assert manifest_changes(None, manifest(claimables=[status_claimed], inbox=[status])) == [
        "This is the app's first version.",
        "New inbox kind status, added by collector, for staff, handled by copy_status.",
    ]
    changed = {
        **ticket,
        "add": ["collector", "staff"],
        "wait_minutes": 60,
        "handler": "copy_status",
        "description": "A helpdesk ticket",
    }
    assert manifest_changes(with_ticket, manifest(claimables=[claimed], inbox=[changed])) == [
        "Inbox kind ticket changed: added by collector, staff (was collector), waits 60 "
        "minutes (was 1440 minutes), handled by copy_status (was no action), its description."
    ]
    assert manifest_changes(with_ticket, with_ticket) == [NO_CHANGE]


def effect_of(tool: dict, key: str, roles=None, minutes=15) -> tuple[dict, dict]:
    """An effect, as an action keyed by `key`, and its own kind of claim, claimed once."""
    kind = {**claimable(tool["name"], roles, minutes, max(120, minutes)), "once": True}
    return {**tool, "effect": {"key": key}}, kind


def test_an_effect_added_removed_and_changed() -> None:
    plain = tool("tell", roles=["staff"], arguments={"properties": {"decision": {}, "to": {}}})
    told, kind = effect_of(plain, "decision", ["staff"])
    assert manifest_changes(manifest(), manifest(actions=[told], claimables=[kind])) == [
        "New effect tell, keyed by decision, for staff."
    ]
    assert manifest_changes(manifest(actions=[told], claimables=[kind]), manifest()) == [
        "Removed effect tell."
    ]
    assert manifest_changes(
        manifest(actions=[plain]), manifest(actions=[told], claimables=[kind])
    ) == ["Action tell is now an effect, keyed by decision."]
    assert manifest_changes(
        manifest(actions=[told], claimables=[kind]), manifest(actions=[plain])
    ) == ["Action tell is no longer an effect: a call asks for nothing outside."]
    to, _ = effect_of(plain, "to", ["staff"])
    assert manifest_changes(
        manifest(actions=[told], claimables=[kind]), manifest(actions=[to], claimables=[kind])
    ) == ["Effect tell is now keyed by to. It was keyed by decision."]
    # What changes in an effect is said of it, its claim's length too.
    longer, slower = effect_of({**plain, "roles": None}, "decision", minutes=200)
    assert manifest_changes(
        manifest(actions=[told], claimables=[kind]), manifest(actions=[longer], claimables=[slower])
    ) == [
        "Effect tell is now for everyone. It was for staff.",
        "A claim on effect tell now lasts 200 minutes, 200 at most. "
        "It lasted 15 minutes, 120 at most.",
    ]


def test_a_first_version_lists_its_effects() -> None:
    told, kind = effect_of(tool("tell", arguments={"properties": {"decision": {}}}), "decision")
    changes = manifest_changes(None, manifest(actions=[told], claimables=[kind]))
    assert changes == [
        "This is the app's first version.",
        "New effect tell, keyed by decision, for everyone.",
    ]


def test_the_kinds_an_action_completes() -> None:
    kinds = [claimable("request"), claimable("decision")]
    plain = tool("decide", arguments={"properties": {"request": {}, "into": {}}})
    completing = {**plain, "completes": {"request": ["request"]}}
    # A manifest kept before completions has no `completes`.
    assert manifest_changes(
        manifest(actions=[plain], claimables=kinds),
        manifest(actions=[completing], claimables=kinds),
    ) == ["Action decide now completes request as request. It completed nothing."]
    both = {**plain, "completes": {"request": ["decision", "request"], "into": ["request"]}}
    assert manifest_changes(
        manifest(actions=[completing], claimables=kinds),
        manifest(actions=[both], claimables=kinds),
    ) == [
        "Action decide now completes request as decision and request, into as request. "
        "It completed request as request."
    ]
    assert manifest_changes(
        manifest(actions=[both], claimables=kinds), manifest(actions=[plain], claimables=kinds)
    ) == [
        "Action decide now completes nothing. "
        "It completed request as decision and request, into as request."
    ]


def test_no_change() -> None:
    same = manifest(actions=[tool("add")], rules=[("unique", "Names are unique")])

    assert manifest_changes(same, same) == [NO_CHANGE]


FAILING_TEST = "def test_wrong() -> None:\n    assert 1 == 2\n"


def test_publish_in_one_step(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "tests/test_extra.py", FAILING_TEST)

    stopped = builder.publish_app("etienne", "tasks", "First version")

    assert stopped["published"] is False
    assert "code" not in stopped
    assert [check["ok"] for check in stopped["checks"]] == [True, False]
    assert "test_wrong" in stopped["checks"][-1]["detail"]
    assert (
        stopped["next"]
        == "Fix this, then call builder.publish(remark) again. Nothing was published."
    )
    assert builder.read_app_overview("etienne", "tasks")["published"] is False

    builder.delete_file("etienne", "tasks", "tests/test_extra.py")
    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is True
    assert "code" not in result
    assert result["changes"][0] == "This is the app's first version."
    assert result["data"] == "The app starts with no data."
    assert result["assistant_url"] == "http://127.0.0.1:8800/me/mcp"
    assert result["agent_url"] == "http://127.0.0.1:8800/apps/etienne/tasks/mcp"
    assert result["download_url"] == "http://127.0.0.1:8800/manage/etienne/tasks/download"
    assert "assistant_url" in result["next"] and "agent_url" in result["next"]
    assert result["web_urls"] == {"-": "http://127.0.0.1:8800/apps/etienne/tasks/-"}
    # An app without roles has one page to give, named by the app; without a view, show_app,
    # which shows one, isn't named.
    # An app with no view has nothing to see: its page is given only when the person asks.
    assert result["next"].startswith(
        "The app has no screen: the person uses it by asking you, in this chat. Its web pages, "
        "[Tasks](http://127.0.0.1:8800/apps/etienne/tasks), only say how to connect another "
        "assistant to it: give them only when the person asks for that."
    )
    assert "show_app" not in result["next"]
    assert "Show them the app" not in result["next"]
    assert "/tasks/-" not in result["next"]
    live = builder.apps.live("etienne", "tasks")
    assert live.runtime.query_json(Caller("etienne", None), "items", {}) == []
    assert builder.list_files("etienne", "tasks")["changed"] is False


def test_check_app_says_what_changes(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")

    checked = builder.check_app("etienne", "tasks")

    assert checked["ok"] is True
    assert checked["changes"][0] == "This is the app's first version."
    assert checked["data"] == "First data: items.csv."
    assert "tests" not in checked
    assert builder.read_app_overview("etienne", "tasks")["published"] is False

    builder.publish_app("etienne", "tasks", "First version")
    builder.write_file(
        "etienne",
        "tasks",
        "migrate.py",
        "from pathlib import Path\n\n\ndef migrate() -> None:\n"
        '    """Write Milk in capitals."""\n'
        "    path = Path('items.csv')\n"
        "    path.write_text(path.read_text().replace('Milk', 'MILK'))\n",
    )
    again = builder.check_app("etienne", "tasks")
    assert again["ok"] is True, again["problems"]
    assert again["changes"] == [NO_CHANGE]
    assert again["data"] == "The migration rewrites: items.csv."
    builder.delete_file("etienne", "tasks", "migrate.py")
    assert builder.check_app("etienne", "tasks")["data"] == "The live data is kept as it is."


def test_check_app_warns_that_a_draft_s_views_can_t_be_seen(
    shop, builder: Builder, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder.create_app("etienne", "tasks")

    # On a server that can take no screenshot, a draft with views is told from its first
    # check, and may publish.
    monkeypatch.setattr(executor_module, "no_browser", lambda: NO_BROWSER)
    checked = builder.check_app("etienne", "shop")
    assert checked["ok"] is True
    assert checked["warnings"] == [
        f"Screenshots and clicks can't be taken on this server: {NO_BROWSER} Until then, you "
        "can't see the app's views."
    ]
    # A draft without views has nothing to see.
    viewless = builder.check_app("etienne", "tasks")
    assert viewless["ok"] is True and viewless["warnings"] == []
    # A server that finds a browser warns of nothing.
    monkeypatch.setattr(executor_module, "no_browser", lambda: None)
    assert builder.check_app("etienne", "shop")["warnings"] == []


def test_a_changed_action_result_is_reported(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    old = ') -> None:\n    """Add an item to the list."""\n'
    assert old in source
    returning = source.replace(old, old.replace("None", "Item")).replace(
        "        writer.writerows(row.model_dump() for row in rows)\n",
        "        writer.writerows(row.model_dump() for row in rows)\n    return rows[-1]\n",
    )
    builder.write_file("etienne", "tasks", "app.py", returning)

    checked = builder.check_app("etienne", "tasks")

    assert checked["ok"] is True, checked["problems"]
    assert checked["changes"] == ["The result of action add_item changed."]


def test_check_app_says_nothing_of_changes_when_it_can_t_build(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.edit_file(
        "etienne", "tasks", "app.py", '"""Tasks: a list of items, kept by an agent."""', ""
    )

    checked = builder.check_app("etienne", "tasks")

    assert checked["ok"] is False
    assert "changes" not in checked and "data" not in checked


def test_first_data_goes_live_with_the_app(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")

    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is True
    assert result["data"] == "First data: items.csv."
    live = builder.apps.live("etienne", "tasks")
    assert live.runtime.query_json(Caller("etienne", None), "items", {}) == [
        {"name": "Milk", "note": "one"}
    ]
    assert "data/items.csv" not in draft_files(builder.drafts, "etienne", "tasks")


LIVE_ITEMS = (
    "data/items.csv is live data. Change it through the app's actions, or with a migration: "
    'see docs("publishing", "Changing the format of the data").'
)


def during_the_first_publish(builder: Builder, monkeypatch, write) -> list[BuilderError]:
    """Publish tasks, its draft holding items.csv, while `write` runs in another thread: what
    `write` was refused with. Asserts the publish went live with the first items only."""
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")
    # Set once the write is done, or waits for the draft's lock.
    moved = threading.Event()
    builder.drafts._locks[("etienne", "tasks")] = Watched(moved)  # ty: ignore[invalid-assignment]
    refused: list[BuilderError] = []

    def send() -> None:
        try:
            write()
        except BuilderError as error:
            refused.append(error)
        finally:
            moved.set()

    sender = threading.Thread(target=send)
    real = builder.apps.publish

    def publish(*args, **kwargs):
        sender.start()
        assert moved.wait(timeout=30)
        return real(*args, **kwargs)

    monkeypatch.setattr(builder.apps, "publish", publish)
    result = builder.publish_app("etienne", "tasks", "First version")
    sender.join(timeout=30)

    assert not sender.is_alive()
    assert result["published"] is True
    live = builder.apps.repo("etienne", "tasks").data(["items.csv"])["items.csv"]
    assert live == b"name,note\nMilk,one\n"
    assert "data/items.csv" not in draft_files(builder.drafts, "etienne", "tasks")
    return refused


def test_a_first_publish_that_fails_once_live_is_not_made_again(
    builder: Builder, monkeypatch
) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")

    def away(*args, **kwargs):
        raise SandboxError("the sandbox is away")

    with monkeypatch.context() as broken, pytest.raises(BuilderError) as error:
        broken.setattr(builder.apps, "_replace", away)
        builder.publish_app("etienne", "tasks", "First version")

    assert "tasks went live, but can't be started now: the sandbox is away" in str(error.value)
    # Its first data is the live app's, no longer the draft's.
    assert "data/items.csv" not in draft_files(builder.drafts, "etienne", "tasks")
    live = builder.apps.live("etienne", "tasks").runtime
    assert live.query_json(Caller("etienne", None), "items", {}) == [
        {"name": "Milk", "note": "one"}
    ]


def test_a_first_publish_the_registry_misses_keeps_its_draft(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")

    def lost(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as broken, pytest.raises(OSError, match="disk full"):
        broken.setattr(builder.apps.database, "mark_published", lost)
        builder.publish_app("etienne", "tasks", "First version")

    # Nobody can use it yet, so it is published again, with its first data.
    assert "data/items.csv" in draft_files(builder.drafts, "etienne", "tasks")
    assert builder.publish_app("etienne", "tasks", "First version")["published"] is True
    live = builder.apps.repo("etienne", "tasks").data(["items.csv"])
    assert live == {"items.csv": b"name,note\nMilk,one\n"}


def test_an_upload_during_the_first_publish_is_refused(builder: Builder, monkeypatch) -> None:
    content = b"name,note\nTea,two\n"

    def upload() -> None:
        # The person sends the file while the app goes live.
        info = builder.workshop.find("etienne", "tasks")
        builder.upload(info, "data/items.csv", io.BytesIO(content), len(content))

    refused = during_the_first_publish(builder, monkeypatch, upload)

    # The file isn't lost without a word: it waited for the publish, then was refused.
    assert [str(error) for error in refused] == [LIVE_ITEMS]


def test_a_data_write_during_the_first_publish_is_refused(builder: Builder, monkeypatch) -> None:
    def write() -> None:
        builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nTea,two\n")

    refused = during_the_first_publish(builder, monkeypatch, write)

    assert [str(error) for error in refused] == [LIVE_ITEMS]


def test_a_publish_during_another_s_checks_is_refused(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")
    checks = builder.publishing._checks

    def checked(login: str, app: str):
        found = checks(login, app)
        assert found.passed is not None
        # Another call publishes the app first.
        builder.apps.publish(login, app, found.passed.build.code, note="Other", data={})
        return found

    monkeypatch.setattr(builder.publishing, "_checks", checked)

    with pytest.raises(BuilderError) as error:
        builder.publish_app("etienne", "tasks", "First version")
    assert str(error.value) == (
        "tasks was published by another call during this one's checks, so nothing was "
        "published. Call builder.publish(remark) again."
    )
    assert builder.apps.repo("etienne", "tasks").data(["items.csv"]) == {}


CAPITALS = (
    "from pathlib import Path\n\n\ndef migrate() -> None:\n"
    '    """Write Milk in capitals."""\n'
    "    path = Path('items.csv')\n"
    "    path.write_text(path.read_text().replace('Milk', 'MILK'))\n"
)


def edited_during_the_tests(
    builder: Builder, monkeypatch, path: str, content: str
) -> tuple[str, dict]:
    """Publish tasks while an edit to `path` is made as its tests run, and give why the
    publish was refused, and the live version's code and data."""
    client = builder.apps.executor.sandbox("etienne")
    real = type(client).test

    def test(self, login: str, app: str, *args, **kwargs):
        # The assistant edits the draft while the tests run.
        builder.write_file("etienne", "tasks", path, content)
        return real(self, login, app, *args, **kwargs)

    monkeypatch.setattr(type(client), "test", test)
    repo = builder.apps.repo("etienne", "tasks")
    head = repo.head()
    with pytest.raises(BuilderError) as error:
        builder.publish_app("etienne", "tasks", "Second version")
    monkeypatch.setattr(type(client), "test", real)
    assert repo.head() == head
    return str(error.value), repo.code()


def test_a_code_edit_during_the_publish_s_tests_is_kept(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    edited = source + "\n# Edited while the tests ran.\n"

    refused, live = edited_during_the_tests(builder, monkeypatch, "app.py", edited)

    assert refused == (
        "The draft changed while publishing, so nothing was published. Call "
        "builder.publish(remark) again."
    )
    assert builder.read_file("etienne", "tasks", "app.py")["text"] == edited
    assert live["app.py"].decode() == source
    # Published again, the edit goes live.
    assert builder.publish_app("etienne", "tasks", "Second version")["published"] is True
    assert builder.apps.repo("etienne", "tasks").code()["app.py"].decode() == edited


def test_a_migration_edit_during_the_publish_s_tests_is_kept(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\n")
    builder.publish_app("etienne", "tasks", "First version")
    builder.write_file("etienne", "tasks", "migrate.py", CAPITALS)
    edited = CAPITALS.replace("'MILK'", "'Oat milk'")

    refused, _ = edited_during_the_tests(builder, monkeypatch, "migrate.py", edited)

    assert refused == (
        "The draft changed while publishing, so nothing was published. Call "
        "builder.publish(remark) again."
    )
    assert builder.read_file("etienne", "tasks", "migrate.py")["text"] == edited
    repo = builder.apps.repo("etienne", "tasks")
    assert repo.data(["items.csv"]) == {"items.csv": b"name,note\nMilk,one\n"}


def test_a_live_data_refusal_keeps_its_app_when_copied(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")

    with pytest.raises(LiveData) as error:
        builder.write_file("etienne", "tasks", "data/items.csv", "name,note\n")
    copied = copy.deepcopy(error.value)

    assert str(copied) == str(error.value) and copied.info == error.value.info
    assert copied.info.published_at is not None


def test_the_first_data_said_is_what_went_live(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    checks = builder.publishing._checks

    def checked(login: str, app: str):
        found = checks(login, app)
        # A file the person uploads once the checks passed goes live with the rest.
        builder.drafts.write(login, app, "data/items.csv", b"name,note\nMilk,one\n")
        return found

    monkeypatch.setattr(builder.publishing, "_checks", checked)
    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is True
    assert result["data"] == "First data: items.csv."
    live = builder.apps.repo("etienne", "tasks").data(["items.csv"])["items.csv"]
    assert live == b"name,note\nMilk,one\n"


def test_first_data_must_pass_the_rules(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "data/items.csv", "name,note\nMilk,one\nMilk,two\n")

    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is False
    assert "Item names are unique" in result["checks"][-1]["detail"]
    assert builder.read_app_overview("etienne", "tasks")["published"] is False


def test_failing_tests_stop_the_publish(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.write_file("etienne", "tasks", "tests/test_extra.py", FAILING_TEST)

    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is False
    assert len(result["checks"]) == 2
    assert "test_wrong" in result["checks"][-1]["detail"]
    again = builder.publish_app("etienne", "tasks", "First version")
    assert again["published"] is False
    assert builder.read_app_overview("etienne", "tasks")["published"] is False


def test_an_app_that_doesn_t_build_stops_the_publish(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.edit_file(
        "etienne",
        "tasks",
        "app.py",
        '"""Tasks: a list of items, kept by an agent."""',
        "",
    )

    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is False
    assert len(result["checks"]) == 1
    assert "docstring" in result["checks"][0]["detail"]
    assert builder.read_app_overview("etienne", "tasks")["published"] is False


def test_publish_checks_the_draft_as_it_is(builder: Builder) -> None:
    # There is no code to tie a publish to an earlier report: each publish checks again.
    builder.create_app("etienne", "tasks")
    assert builder.check_app("etienne", "tasks")["ok"] is True
    builder.write_file("etienne", "tasks", "tests/test_extra.py", FAILING_TEST)

    result = builder.publish_app("etienne", "tasks", "First version")

    assert result["published"] is False
    assert builder.read_app_overview("etienne", "tasks")["published"] is False


def test_publish_checks_the_live_data_as_it_is(
    shop, builder: Builder, monkeypatch: pytest.MonkeyPatch
) -> None:
    builder.check_app("etienne", "shop")
    shop.runtime.call(STAFF, "record_sale", {"sku": "TEA-SEN", "quantity": 2, "receipt": "R-1000"})

    result = builder.publish_app("etienne", "shop", "Same version")

    assert result["published"] is True
    assert result["data"] == "The live data is kept as it is."
    # The app's page, then each role's, as links named by the app: the MCP addresses are code.
    page = "http://127.0.0.1:8800/apps/etienne/shop"
    assert (
        f"The web pages: [Shop]({page}), [Shop - owner]({page}/owner), [Shop - staff]"
        f"({page}/staff). If this chat draws views, show the person the app with show_app. "
        f"Otherwise: "
        f"{OPEN_PAGE} Present web pages as Markdown links, and the MCP addresses, assistant_url "
        "and agent_url, as code to copy, never as links. Show them the app before the rest. "
        "The page asks the person to sign in, so you can't fetch it: see the app's screens "
        "with builder.screenshot()."
    ) in result["next"]
    live = builder.apps.live("etienne", "shop").runtime.query_json(STAFF, "stock", {})
    assert next(row["quantity"] for row in live if row["sku"] == "TEA-SEN") == 9
    # On a server that can take no screenshot, it says so instead.
    monkeypatch.setattr(executor_module, "no_browser", lambda: NO_BROWSER)
    again = builder.publish_app("etienne", "shop", "Same version again")
    assert (
        "The page asks the person to sign in, so you can't fetch it. Screenshots and clicks "
        f"can't be taken on this server: {NO_BROWSER} Only when"
    ) in again["next"]
    assert "builder.screenshot()" not in again["next"]


COUNT = '''

@tasks.query
def count(ctx: QueryContext) -> int:
    """How many items."""
    return len(_items())
'''

# What adding COUNT changes.
COUNTED = ["New query count, for everyone."]


def published_tasks(builder: Builder) -> None:
    """Publish etienne/tasks, stop serving it, and add a query to its draft."""
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    builder.apps.forget("etienne", "tasks")
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    builder.write_file("etienne", "tasks", "app.py", source + COUNT)


def counts(builder: Builder) -> bool:
    """Whether the live version of etienne/tasks is the one with the query COUNT adds."""
    live = builder.apps.current("etienne", "tasks")
    return live is not None and "count" in {one["name"] for one in live.runtime.manifest["queries"]}


def test_a_new_version_says_what_changes(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    builder.write_file("etienne", "tasks", "app.py", source + COUNT)

    assert builder.check_app("etienne", "tasks")["changes"] == COUNTED
    result = builder.publish_app("etienne", "tasks", "Add a count")
    assert result["published"] is True
    assert result["changes"] == COUNTED
    assert counts(builder)


def test_a_publish_ends_open_transactions(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    caller = Caller("etienne", None)
    old = builder.apps.live("etienne", "tasks").runtime
    t = old.begin(caller)
    assert isinstance(old.call(caller, "add_item", {"name": "Milk"}, transaction=t), Committed)
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    builder.write_file("etienne", "tasks", "app.py", source + "\n# another version\n")
    assert builder.publish_app("etienne", "tasks", "Second version")["published"] is True

    live = builder.apps.live("etienne", "tasks").runtime
    ended = f"Transaction {t} ended when a new version of the app was published."
    for use in (
        lambda: live.query_json(caller, "items", {}, transaction=t),
        lambda: live.call(caller, "add_item", {"name": "Eggs"}, transaction=t),
        lambda: live.commit_transaction(caller, t),
    ):
        with pytest.raises(InvalidArguments) as answer:
            use()
        assert str(answer.value) == ended
    assert live.query_json(caller, "items", {}) == []
    assert live.begin(caller) != t


def test_a_publish_that_keeps_app_py_ends_open_transactions(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    caller = Caller("etienne", None)
    old = builder.apps.live("etienne", "tasks").runtime
    t = old.begin(caller)
    old.call(caller, "add_item", {"name": "Milk"}, transaction=t)
    builder.write_file("etienne", "tasks", "instructions.md", "Keep the list short.\n")
    assert builder.publish_app("etienne", "tasks", "New instructions")["published"] is True

    live = builder.apps.live("etienne", "tasks").runtime
    with pytest.raises(InvalidArguments) as answer:
        live.commit_transaction(caller, t)
    assert (
        str(answer.value) == f"Transaction {t} ended when a new version of the app was published."
    )
    assert live.query_json(caller, "items", {}) == []
    # Publishing the same version again ends nothing.
    kept = live.begin(caller)
    live.call(caller, "add_item", {"name": "Eggs"}, transaction=kept)
    assert builder.publish_app("etienne", "tasks", "Same again")["published"] is True
    again = builder.apps.live("etienne", "tasks").runtime
    assert isinstance(again.commit_transaction(caller, kept), Committed)
    assert again.query_json(caller, "items", {}) != []


def test_a_publish_leaves_claims_alone(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")
    builder.publish_app("etienne", "tasks", "First version")
    old = builder.apps.live("etienne", "tasks").runtime
    now = datetime.now().astimezone()
    # Taken in the claims' store: this app declares no kind for the runtime to check.
    taken = old.claims.take(
        ["item:milk"],
        now + timedelta(minutes=30),
        now,
        caller="etienne",
        token_id=None,
        token_name=None,
        role=None,
        request_id=None,
        transaction=None,
        owner=True,
    )
    assert isinstance(taken, cl.Record)
    source = builder.read_file("etienne", "tasks", "app.py")["text"]
    builder.write_file("etienne", "tasks", "app.py", source + "\n# another version\n")
    assert builder.publish_app("etienne", "tasks", "Second version")["published"] is True

    live = builder.apps.live("etienne", "tasks").runtime
    assert live is not old
    assert live.holder("item:milk", datetime.now().astimezone()) == taken


def test_a_remark_is_one_line(builder: Builder) -> None:
    builder.create_app("etienne", "tasks")

    for remark in ("", "one\ntwo", "x" * 201):
        with pytest.raises(BuilderError, match="The remark is one line"):
            builder.publish_app("etienne", "tasks", remark)


def test_the_live_manifest_is_kept_at_publish_and_start(builder: Builder) -> None:
    database = builder.apps.database
    builder.create_app("etienne", "tasks")
    assert database.kept_manifest("etienne", "tasks") is None
    builder.publish_app("etienne", "tasks", "First version")
    live = builder.apps.live("etienne", "tasks")
    assert database.kept_manifest("etienne", "tasks") == live.runtime.manifest
    published_before_manifests_were_kept(database, "etienne", "tasks")
    builder.apps.forget("etienne", "tasks")

    started = builder.apps.live("etienne", "tasks")

    assert database.kept_manifest("etienne", "tasks") == started.runtime.manifest


def test_a_live_version_that_can_t_load_is_fixed_by_publishing(
    builder: Builder, monkeypatch
) -> None:
    published_tasks(builder)
    # The live version no longer loads, as after an SDK that refuses it.
    with failing_build(builder.apps, "tasks", monkeypatch, only_starts=True) as failed:
        with pytest.raises(SandboxError):
            builder.apps.live("etienne", "tasks")
        assert len(failed) == 1

        checked = builder.check_app("etienne", "tasks")
        published = builder.publish_app("etienne", "tasks", "Add a count")

    # What changes is known from the kept manifest, and the broken version isn't started again.
    assert checked["ok"] is True, checked["problems"]
    assert checked["changes"] == COUNTED
    assert published["published"] is True
    assert published["changes"] == COUNTED
    assert len(failed) == 1
    assert counts(builder)


def test_a_live_version_still_starting_doesn_t_hold_a_publish(
    builder: Builder, monkeypatch
) -> None:
    published_tasks(builder)
    real = builder.apps.publish
    with blocked_build(builder.apps, "tasks", monkeypatch, only_starts=True) as blocked:
        # A slow start of the live version, as after an SDK change, holds the app's lock.
        builder.apps.start("etienne", "tasks")
        assert blocked.building.wait(timeout=30)

        checked = builder.check_app("etienne", "tasks")

        def publish(*args, **kwargs):
            # The checks are done, with the start still held: let it end, and go live.
            assert blocked.running == 1
            blocked.release()
            return real(*args, **kwargs)

        monkeypatch.setattr(builder.apps, "publish", publish)
        published = builder.publish_app("etienne", "tasks", "Add a count")

    assert checked["ok"] is True, checked["problems"]
    assert checked["changes"] == COUNTED
    assert published["published"] is True
    assert published["changes"] == COUNTED
    # Only the start the test began.
    assert blocked.builds == 1
    assert counts(builder)


def test_a_start_of_the_version_before_doesn_t_keep_its_manifest(
    builder: Builder, monkeypatch
) -> None:
    published_tasks(builder)
    with blocked_build(builder.apps, "tasks", monkeypatch, only_starts=True) as blocked:
        # A start of the first version, begun before the publish, ends after it.
        start = builder.apps.start("etienne", "tasks")
        assert blocked.building.wait(timeout=30)

        def replace(*args, **kwargs):
            # The new version's own start fails: only the publish kept its manifest.
            blocked.release()
            start.exception(timeout=60)
            raise SandboxError("the sandbox is away")

        monkeypatch.setattr(builder.apps, "_replace", replace)
        with pytest.raises(BuilderError, match="can't be started now: the sandbox is away"):
            builder.publish_app("etienne", "tasks", "Add a count")

    kept = builder.apps.database.kept_manifest("etienne", "tasks")
    assert kept is not None and "count" in {one["name"] for one in kept["queries"]}


def test_changes_not_kept_are_read_from_the_running_live_version(builder: Builder) -> None:
    published_tasks(builder)
    builder.apps.live("etienne", "tasks")
    published_before_manifests_were_kept(builder.apps.database, "etienne", "tasks")

    checked = builder.check_app("etienne", "tasks")

    assert checked["changes"] == COUNTED
    assert builder.publish_app("etienne", "tasks", "Add a count")["changes"] == COUNTED


def test_changes_not_kept_aren_t_known_while_the_live_version_isn_t_running(
    builder: Builder, monkeypatch
) -> None:
    published_tasks(builder)
    published_before_manifests_were_kept(builder.apps.database, "etienne", "tasks")
    unknown = (
        "What changes isn't known: the live version of tasks was published before Cliquet "
        "kept what it declares, and it isn't running. Publishing keeps it."
    )

    with blocked_build(builder.apps, "tasks", monkeypatch, only_starts=True) as blocked:
        checked = builder.check_app("etienne", "tasks")
        published = builder.publish_app("etienne", "tasks", "Add a count")

    # Not the draft's fault: it passes, and goes live.
    assert checked["ok"] is True, checked["problems"]
    assert checked["changes"] is None
    assert checked["changes_unknown"] == unknown
    assert published["published"] is True
    assert published["changes"] == [unknown]
    assert blocked.builds == 0
    assert counts(builder)
    # The publish kept the manifest: the next check knows what changes.
    assert builder.check_app("etienne", "tasks")["changes"] == [NO_CHANGE]


def test_a_delete_during_a_publish_waits_for_it(builder: Builder, monkeypatch) -> None:
    builder.create_app("etienne", "tasks")
    # Set once the delete is done, or waits for the draft's lock.
    moved = threading.Event()
    builder.drafts._locks[("etienne", "tasks")] = Watched(moved)  # ty: ignore[invalid-assignment]
    deleting = threading.Thread(target=builder.delete_app, args=("etienne", "tasks", "tasks"))
    real = builder.apps.publish

    def publish(*args, **kwargs):
        # The owner deletes the app while it goes live.
        deleting.start()
        assert moved.wait(timeout=30)
        return real(*args, **kwargs)

    monkeypatch.setattr(builder.apps, "publish", publish)
    # The delete runs as soon as the app is live, so the answer may find it gone.
    with contextlib.suppress(BuilderError):
        builder.publish_app("etienne", "tasks", "First version")
    deleting.join(timeout=60)

    assert not deleting.is_alive()
    # The publish ended before the delete, which left no draft behind.
    assert builder.apps.database.app("etienne", "tasks") is None
    assert not builder.drafts.exists("etienne", "tasks")
