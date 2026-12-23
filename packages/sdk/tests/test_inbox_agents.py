"""The inbox as its callers meet it: real programs on the server's path, a collector that
reads nothing else, a handler no caller reaches, and a kind a new version removes."""

import base64
import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from inbox_app import COLLECTOR, DESK, INTAKE, OWNER, Desk, desk_at

from cliquet import tools
from cliquet.errors import Denied
from cliquet.functions import app_functions
from cliquet.interpreter import MontyInterpreter
from cliquet.mcp_server import AppServer, Hosting
from cliquet.roles import access
from cliquet.runtime import Executed, Handling, NotKept

SECRET = "The customer's card ends in 4242"
STATUS = (
    'cliquet.inbox_add(kind="status", source="helpdesk", id="{id}", fields={{"status": "solved"}})'
)


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def execute(desk: Desk, caller: Any, code: str, **given: Any) -> dict[str, Any]:
    """Run `code` as the server runs an agent's program, and answer what it answers."""
    server = AppServer(desk.rt, caller, interpreter=MontyInterpreter())
    answer = server.call("execute", {"code": code, **given})
    assert not answer.is_error, answer.content
    return answer.structured_content or {}


def test_real_programs_add_apply_claim_and_complete(desk: Desk) -> None:
    content = base64.b64encode(b"Signed by both parties.").decode()
    added = execute(
        desk,
        COLLECTOR,
        'cliquet.inbox_add(kind="ticket", source="helpdesk", id="4471", subject="Link expired",'
        f' files={{"note.txt": "{content}"}})',
    )
    assert added["result"] == {
        "key": "ticket:i-1",
        "status": "waiting",
        "new": True,
        "handler": None,
    }
    take = """
(item,) = cliquet.inbox()
cliquet.take_claim(keys=[item["key"]])
(name,) = item["files"]
app.open_request(
    item=item["key"].partition(":")[2],
    ticket=item["id"],
    customer="Acme",
    summary=item["subject"],
    document=f"inbox:{item['key']}/{name}",
)
"""
    taken = execute(desk, INTAKE, take, remark="made r-1")
    commit = taken["data_version"]
    assert desk.rt.inbox_item(INTAKE, "ticket:i-1")["commit"] == commit
    assert desk.requests()["r-1"]["document"] == "Signed by both parties."
    undone = execute(desk, INTAKE, f'cliquet.revert(commit="{commit}")', remark="undo r-1")
    assert undone["data_version"] != commit
    assert desk.rt.inbox_item(INTAKE, "ticket:i-1")["status"] == "waiting"
    assert desk.requests() == {}
    # Taken again, then two items of a kind with a handler, each applied at once, as a
    # change of its own.
    execute(desk, INTAKE, take, remark="made r-1")
    two = execute(desk, COLLECTOR, f"[{STATUS.format(id='4471')}, {STATUS.format(id='4472')}]")
    first, second = two["result"]
    assert first["handler"]["kept"] and first["status"] == "done"
    assert second["handler"] == {
        "kept": False,
        "commit": None,
        "refusal": "No request comes from ticket 4472 yet.",
    }
    assert desk.requests()["r-1"]["status"] == "solved"
    # The agent finds the item that waits, with why.
    listed = execute(desk, INTAKE, 'cliquet.inbox(kind="status")', read_only=True)
    assert [(one["key"], one["refusal"]) for one in listed["result"]] == [
        ("status:i-2", "No request comes from ticket 4472 yet.")
    ]


def test_a_program_s_inbox_add_acts_at_once(desk: Desk) -> None:
    def note_then_add(app: Any, cliquet: Any) -> None:
        app.note(text="checked")
        cliquet.inbox_add(kind="ticket", source="helpdesk", id="1")

    def add_then_note(app: Any, cliquet: Any) -> None:
        cliquet.inbox_add(kind="ticket", source="helpdesk", id="2")
        app.note(text="checked")

    refused = desk.execute(note_then_add, OWNER)
    assert isinstance(refused, NotKept) and "inbox_add" in str(refused.failed)
    stopped = desk.execute(add_then_note, OWNER)
    assert isinstance(stopped, NotKept) and "inbox_add" in str(stopped.failed)
    # Kept at once all the same, and never twice.
    assert [one["id"] for one in desk.rt.inbox_list(OWNER)] == ["2"]

    def read(app: Any, cliquet: Any) -> Any:
        return cliquet.inbox_add(kind="ticket", source="helpdesk", id="3")

    assert isinstance(desk.execute(read, OWNER, read_only=True), NotKept)


def test_a_handler_held_leaves_its_item_waiting_with_why(desk: Desk) -> None:
    asked: list[tuple[str | None, str]] = []

    def held(person: str | None, key: str) -> str:
        asked.append((person, key))
        return f"Held for {person}."

    def add(app: Any, cliquet: Any) -> Any:
        given = {"kind": "status", "source": "helpdesk", "fields": {"status": "solved"}}
        return [cliquet.inbox_add(id=id, **given)["handler"] for id in ("1", "1")]

    head = desk.rt.store.head()
    # A program's add asks why, for its sender, once: a repeat runs nothing.
    ran = desk.execute(add, COLLECTOR, handling=Handling(partial(held, COLLECTOR.id)))
    assert isinstance(ran, Executed), ran
    assert ran.value == [
        {"kept": False, "commit": None, "refusal": f"Held for {COLLECTOR.id}."},
        None,
    ]
    # As does the page's, for nobody's program; and a kind with no handler never asks.
    server = AppServer(desk.rt, COLLECTOR, hosting=Hosting(handlers_held=held))
    added = server.inbox_add_from_page("status", "Solved", "", {})
    assert isinstance(added, dict) and added["handler"]["refusal"] == "Held for None."
    nobody = Handling(partial(held, "nobody"))
    assert desk.add(caller=COLLECTOR, handling=nobody)["handler"] is None
    assert asked == [(COLLECTOR.id, "status:i-1"), (None, "status:i-2")]
    (one, two) = desk.rt.inbox_list(INTAKE, kind="status")
    assert (one["refusal"], two["refusal"]) == (f"Held for {COLLECTOR.id}.", "Held for None.")
    assert desk.rt.store.head() == head


def test_a_program_takes_at_most_2_5_mb_of_files(desk: Desk) -> None:
    def add(app: Any, cliquet: Any) -> None:
        big = base64.b64encode(b"x" * (5 * 1024 * 1024 // 2 + 1)).decode()
        cliquet.inbox_add(kind="ticket", source="helpdesk", id="1", files={"a.bin": big})

    stopped = desk.execute(add, COLLECTOR)
    assert isinstance(stopped, NotKept)
    assert "past the 2.5 MB one inbox_add brings" in str(stopped.failed)
    assert "a message to Cliquet is at most 4 MB" in str(stopped.failed)
    assert desk.rt.inbox_list(OWNER) == []


def test_a_collector_s_token_reads_nothing_else(desk: Desk) -> None:
    desk.rt.call(INTAKE, "open_request", {"item": "i-9", "ticket": "4471", "customer": "Acme",
                                          "summary": "Expired"})  # fmt: skip
    first = desk.add(text=SECRET, fields={"card": "4242"}, files={"card.txt": SECRET.encode()})
    handled = desk.add("status", fields={"status": "solved"}, text=SECRET)
    assert handled["handler"]["kept"]
    # Every function its role gets: none of the app's, three built-ins.
    functions = app_functions(desk.rt.manifest, "collector")
    assert functions.functions == {}
    assert set(functions.built_ins) == {"inbox_add", "history", "needs_you"}
    usable = access(desk.rt.manifest, "collector")
    assert {tool.name for tool in tools.built_ins(usable)} == {"inbox_add", "history", "needs_you"}
    server = AppServer(desk.rt, COLLECTOR, interpreter=MontyInterpreter())
    answers = [
        # A repeat answers the item kept, never its content.
        server.call_built_in(
            "inbox_add",
            {"kind": "ticket", "source": "helpdesk", "id": "4471", "text": "guess"},
        ),
        server.call_built_in("history", {}),
        server.call_built_in("needs_you", {}),
        server.call("execute", {"code": "cliquet.history()", "read_only": True}),
    ]
    for answer in answers:
        assert not answer.is_error, answer.content
        shown = json.dumps(answer.structured_content) + str(answer.content)
        assert SECRET not in shown and "4242" not in shown and "solved" not in shown
    assert answers[0].structured_content == {
        "key": first["key"],
        "status": "waiting",
        "new": False,
        "handler": None,
    }
    for code in (
        "cliquet.inbox()",
        f'cliquet.inbox_item(key="{first["key"]}")',
        "app.requests()",
        'app.open_request(item="i-1", ticket="1", customer="a", summary="b", '
        f'document="inbox:{first["key"]}/card.txt")',
    ):
        refused = server.call("execute", {"code": code})
        assert refused.is_error
        assert SECRET not in str(refused.content)
    with pytest.raises(Denied):
        desk.rt.inbox_item(COLLECTOR, first["key"])


def test_a_handler_is_an_unknown_function(desk: Desk) -> None:
    def call(app: Any, cliquet: Any) -> None:
        app.copy_status(item={})

    for caller in (COLLECTOR, OWNER):
        stopped = desk.execute(call, caller)
        assert isinstance(stopped, NotKept)
        assert "copy_status" in str(stopped.failed)
    for role in ("owner", "collector", "intake"):
        assert "copy_status" not in app_functions(desk.rt.manifest, role).functions


def test_a_screen_naming_a_handler_names_an_action_the_app_lacks(tmp_path: Path) -> None:
    view = (
        '\n\n@desk.view(roles=["collector"])\n'
        "def status(ctx: QueryContext) -> Screen:\n"
        '    """Copy a status."""\n'
        "    return Screen('<form data-call=\"copy_status\"><button>Copy</button></form>')\n"
    )
    source = DESK.replace("    Refused,\n)", "    Refused,\n    Screen,\n)") + view
    for desk in desk_at(tmp_path / "desk", source):
        problems = [problem.message for problem in desk.rt.check_views()]
        told = 'data-call="copy_status": the app has no action copy_status'
        assert any(told in problem for problem in problems), problems


class Removing:
    """The desk's engine, as a version that removes the kind ticket, which no action claims
    or completes any more."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        manifest = engine.manifest
        self.manifest = {
            **manifest,
            "inbox": [kind for kind in manifest["inbox"] if kind["name"] != "ticket"],
            "claimables": [kind for kind in manifest["claimables"] if kind["name"] != "ticket"],
            "actions": [
                {key: value for key, value in action.items() if key not in ("claims", "completes")}
                for action in manifest["actions"]
            ],
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)


def test_a_kind_a_new_version_removes_hides_its_items(desk: Desk) -> None:
    desk.add(caller=OWNER)
    desk.at(24 * 60)
    assert len(desk.rt.needs_you(OWNER)["items"]) == 1
    engine = desk.rt.engine
    desk.rt.new_version(Removing(engine))  # ty: ignore[invalid-argument-type]
    assert desk.rt.inbox_list(OWNER) == []
    assert desk.rt.needs_you(OWNER)["items"] == []
    assert desk.rt.needs_you_count(OWNER) == 0
    with pytest.raises(Denied):
        desk.rt.inbox_item(OWNER, "ticket:i-1")
    with pytest.raises(Denied):
        desk.add(caller=OWNER)
    assert not desk.rt.dismiss(OWNER, "ticket:i-1")
    # Hidden, never deleted: the version that has it again shows it.
    desk.rt.new_version(engine)
    assert [one["key"] for one in desk.rt.inbox_list(OWNER)] == ["ticket:i-1"]
    assert len(desk.rt.needs_you(OWNER)["items"]) == 1
