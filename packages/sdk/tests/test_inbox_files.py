"""An inbox item's files, as an agent passes one to an action's file argument, and as only the
roles that handle its kind may."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from inbox_app import ACCOUNT_OWNER, COLLECTOR, INTAKE, OWNER, Desk, desk_at

from cliquet.errors import Refused
from cliquet.runtime import Committed, Executed, Refusal

NOTE = "inbox:ticket:i-1/note.txt"
OPEN = {"item": "i-1", "ticket": "4471", "customer": "Acme", "summary": "Link expired"}


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    for desk in desk_at(tmp_path / "desk"):
        desk.add(caller=ACCOUNT_OWNER, files={"note.txt": b"Signed by both parties."})
        yield desk


def test_an_agent_passes_an_item_s_file_to_an_action(desk: Desk) -> None:
    kept = desk.rt.call(INTAKE, "open_request", {**OPEN, "document": NOTE})
    assert isinstance(kept, Committed)
    # The item keeps its file: it is never used up.
    again = desk.rt.call(INTAKE, "open_request", {**OPEN, "item": "i-9", "document": NOTE})
    assert isinstance(again, Committed)
    assert [one["document"] for one in desk.requests().values()] == [
        "Signed by both parties.",
        "Signed by both parties.",
    ]


def test_a_program_passes_an_item_s_file(desk: Desk) -> None:
    def take(app: Any, cliquet: Any) -> str:
        (item,) = cliquet.inbox()
        (name,) = item["files"]
        return app.open_request(**OPEN, document=f"inbox:{item['key']}/{name}")

    kept = desk.execute(take)
    assert isinstance(kept, Executed) and kept.value == "r-1"
    assert desk.requests()["r-1"]["document"] == "Signed by both parties."


@pytest.mark.parametrize(
    "reference",
    ["inbox:ticket:i-1/other.txt", "inbox:ticket:i-2/note.txt", "inbox:ticket:i-1", "inbox:x"],
)
def test_a_file_there_isn_t_is_refused(desk: Desk, reference: str) -> None:
    refused = desk.rt.call(INTAKE, "open_request", {**OPEN, "document": reference})
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"'{reference}' is no file of an inbox item you may read: write "
        '"inbox:<key>/<file name>", with a name cliquet.inbox_item(key=...) lists.'
    )
    assert desk.requests() == {}


def test_only_the_roles_that_handle_its_kind_pass_an_item_s_file(desk: Desk) -> None:
    # The owner may read the item, but its kind isn't for the owner's role: no file passes.
    assert desk.rt.inbox_item(OWNER, "ticket:i-1")["files"] == [{"name": "note.txt", "size": 23}]
    for caller in (OWNER, COLLECTOR, ACCOUNT_OWNER):
        with pytest.raises(Refused, match="is no file of an inbox item you may read"):
            desk.rt.item_file(caller, NOTE).take()
    assert desk.rt.item_file(INTAKE, NOTE).take().content == b"Signed by both parties."
