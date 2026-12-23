"""An item a person adds from the server's own page: past one message's cap, each with an id of
its own, and kept when its kind's handler fails."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from inbox_app import ACCOUNT_OWNER, COLLECTOR, DESK, INTAKE, OWNER, READER, Desk, desk_at

from cliquet.errors import Refused
from cliquet.mcp_server import AppServer, Hosting

MB = 1024 * 1024
# The desk, whose handler fails as the app's code may.
FAILING = DESK.replace(
    '    data = _load()\n    found = [one for one in data["requests"].values()',
    '    raise KeyError(item.subject)\n    data = _load()\n    found = [one for one in data["requests"].values()',  # noqa: E501
)


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def test_a_page_adds_past_one_message_s_cap(desk: Desk) -> None:
    files = {"contract.pdf": b"%" * (3 * MB), "annex.pdf": b"&" * (2 * MB)}
    server = AppServer(desk.rt, ACCOUNT_OWNER)
    added = server.inbox_add_from_page("ticket", "Contract", "Signed by both parties.", files)
    assert added == {"key": "ticket:i-1", "status": "waiting", "new": True, "handler": None}
    item = desk.rt.inbox_item(INTAKE, "ticket:i-1")
    assert item["source"] == "page"
    assert len(item["id"]) == 32
    assert (item["subject"], item["text"]) == ("Contract", "Signed by both parties.")
    assert item["files"] == [
        {"name": "contract.pdf", "size": 3 * MB},
        {"name": "annex.pdf", "size": 2 * MB},
    ]
    # Each add from the page is an item of its own, and an agent's still has the cap.
    again = server.inbox_add_from_page("ticket", "Contract", "", {})
    assert isinstance(again, dict) and again["key"] == "ticket:i-2"
    with pytest.raises(Refused, match=r"past the 2\.5 MB"):
        desk.rt.inbox_add(ACCOUNT_OWNER, "ticket", "page", "1", files=files)


def test_a_page_adds_within_the_inbox_s_own_limits(desk: Desk) -> None:
    server = AppServer(desk.rt, ACCOUNT_OWNER)
    big = server.inbox_add_from_page("ticket", "", "", {"a.pdf": b"x" * (5 * MB + 1)})
    assert isinstance(big, str) and big.startswith("Refused: An item's file is at most 5 MB")
    six = {f"{n}.txt": b"x" for n in range(6)}
    many = server.inbox_add_from_page("ticket", "", "", six)
    assert isinstance(many, str) and "at most 5 files" in many
    assert desk.rt.inbox_list(OWNER) == []


def test_a_page_offers_the_kinds_a_role_adds(desk: Desk) -> None:
    assert list(AppServer(desk.rt, ACCOUNT_OWNER).adds) == ["ticket"]
    assert list(AppServer(desk.rt, COLLECTOR).adds) == ["ticket", "status"]
    assert list(AppServer(desk.rt, OWNER).adds) == ["ticket", "status"]
    assert AppServer(desk.rt, READER).adds == {}
    refused = AppServer(desk.rt, ACCOUNT_OWNER).inbox_add_from_page("status", "", "", {})
    assert refused == "Denied: 'status' is not a kind of item you may add: ticket."
    denied = AppServer(desk.rt, READER).inbox_add_from_page("ticket", "", "", {})
    assert isinstance(denied, str) and denied.startswith("Denied")
    assert desk.rt.inbox_list(OWNER) == []


def test_a_handler_s_refusal_stays_on_the_item(desk: Desk) -> None:
    added = AppServer(desk.rt, COLLECTOR).inbox_add_from_page("status", "Solved", "", {})
    assert isinstance(added, dict)
    assert added["handler"] == {
        "kept": False,
        "commit": None,
        "refusal": f"No request comes from ticket {desk.rt.inbox_item(OWNER, added['key'])['id']}"
        " yet.",
    }


def test_a_handler_that_fails_leaves_the_item_kept(tmp_path: Path) -> None:
    kept: list[tuple[Any, ...]] = []

    def keep(*error: Any) -> None:
        kept.append(error)

    for desk in desk_at(tmp_path / "desk", FAILING):
        server = AppServer(desk.rt, COLLECTOR, hosting=Hosting(keep_error=keep))
        added = server.inbox_add_from_page("status", "Solved", "", {})
        assert isinstance(added, dict)
        assert added == {
            "key": "status:i-1",
            "status": "waiting",
            "new": True,
            "handler": {
                "kept": False,
                "commit": None,
                "refusal": added["handler"]["refusal"],
            },
        }
        failed = "copy_status failed on this item: its code raised a KeyError, logged as error"
        assert added["handler"]["refusal"].startswith(failed)
        assert desk.rt.inbox_item(OWNER, "status:i-1")["subject"] == "Solved"
        # Its owner reads the error among the app's, as of any of its code.
        ((caller, tool, error_id, text),) = kept
        assert (caller, tool) == (COLLECTOR, "inbox_add")
        assert added["handler"]["refusal"].endswith(f"{error_id}.") and "KeyError: 'Solved'" in text
