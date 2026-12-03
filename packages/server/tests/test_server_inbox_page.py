"""The inbox panel of an app's page: shown to the roles that may add items, and the form that
adds one, its files past what a message brings, within the inbox's own limits."""

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet import Caller
from cliquet.limits import MAX_INBOX_FILE, MB
from cliquet_server.db import PersonInfo
from cliquet_server.web import MAX_INBOX_UPLOAD

from .server_helpers import NOW, act_as, csrf_for, member, signed_in

# The script block an app opens with, kept off the start of a line here: this file is no script.
HEADER = '# /// script\n# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]\n# ///\n'
DESK = (
    HEADER
    + '''\
"""Notes and statuses, sent from the app's page."""

import json

from cliquet import ActionContext, App, InboxItem, QueryContext, Refused

desk = App("desk", files=["log.json"], roles=["clerk", "member", "intake", "reader"])


@desk.action(roles=["clerk"])
def log_status(ctx: ActionContext, item: InboxItem) -> None:
    """Log the status a clerk sends as the item's subject."""
    if item.subject not in ("open", "solved"):
        raise Refused(f"{item.subject!r} is no status: send open or solved.")
    with open("log.json") as f:
        data = json.load(f)
    data["statuses"].append(item.subject)
    with open("log.json", "w") as f:
        json.dump(data, f)


NOTE = desk.inbox_kind(
    "note", "A note for the intake team.", add=["clerk", "member"], roles=["intake"]
)
STATUS = desk.inbox_kind(
    "status", "A status, open or solved", add=["clerk"], roles=["intake"], handler=log_status
)


@desk.query(roles=["clerk", "member", "intake", "reader"])
def statuses(ctx: QueryContext) -> list[str]:
    """The statuses logged, oldest first."""
    with open("log.json") as f:
        return json.load(f)["statuses"]
'''
)
INTAKE = Caller("ida", "intake")
TITLE = "Add to the inbox"
CONTRACT = b"%PDF " + b"x" * (4 * MB)


@pytest.fixture
def desk(server: Starlette, tmp_path: Path) -> Starlette:
    """The server, with etienne's desk, whose clerks add notes and statuses."""
    folder = tmp_path / "desk"
    (folder / "data").mkdir(parents=True)
    (folder / "app.py").write_text(DESK)
    (folder / "data" / "log.json").write_text('{"statuses": []}')
    server.state.apps.import_folder(folder, "etienne", "desk")
    return server


def person(server: Starlette, login: str, role: str) -> PersonInfo:
    """`login`, a member of etienne/desk with `role`."""
    database = server.state.apps.database
    found = database.person_for(
        "https://example.eu.auth0.com/", f"auth0|{login}", f"{login}@example.com", login, NOW
    )
    return member(database, found, "etienne", "desk", role)


def as_member(server: Starlette, client: TestClient, login: str, role: str) -> str:
    """Sign `client` in as `login`, a member with `role`, and give their form token."""
    client.cookies.clear()
    act_as(server, client, person(server, login, role))
    return csrf_for(server, client)


def add(
    client: TestClient,
    role: str,
    csrf: str,
    kind: str = "note",
    files: list[tuple[str, bytes]] | None = None,
    **fields: str,
) -> httpx2.Response:
    """Post the panel's form on `role`'s page."""
    return client.post(
        f"/apps/etienne/desk/{role}/inbox?view=",
        data={"csrf": csrf, "kind": kind, **fields},
        files=[("files", one) for one in files or []] or None,
        follow_redirects=False,
    )


def items(server: Starlette) -> list[dict[str, Any]]:
    """Every item the intake team sees, waiting or done."""
    runtime = server.state.apps.live("etienne", "desk").runtime
    return [
        *runtime.inbox_list(INTAKE),
        *runtime.inbox_list(INTAKE, status="done"),
    ]


def test_the_panel_shows_for_the_roles_that_add(desk: Starlette) -> None:
    with signed_in(desk) as client:
        # The owner adds any kind, in any role.
        owner = client.get("/apps/etienne/desk/reader").text
        as_member(desk, client, "sam", "clerk")
        clerk = client.get("/apps/etienne/desk/clerk").text
        as_member(desk, client, "max", "member")
        only_notes = client.get("/apps/etienne/desk/member").text
        for login, role in (("rae", "reader"), ("ida", "intake")):
            as_member(desk, client, login, role)
            page = client.get(f"/apps/etienne/desk/{role}")
            assert page.status_code == 200 and TITLE not in page.text

    for page in (owner, clerk):
        assert TITLE in page
        assert '<option value="note"' in page and '<option value="status"' in page
    assert TITLE in only_notes and 'name="kind" value="note"' in only_notes
    assert "status" not in only_notes
    assert 'enctype="multipart/form-data"' in clerk and 'name="csrf"' in clerk


def test_a_note_and_files_land_as_an_item(desk: Starlette) -> None:
    files = [("contract.pdf", CONTRACT), ("notes.txt", b"Call back on Monday.")]
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "sam", "clerk")
        sent = add(client, "clerk", csrf, subject="Acme", text="Signed by both.", files=files)
        assert sent.status_code == 303
        where = urlsplit(sent.headers["location"])
        assert (where.path, where.fragment) == ("/apps/etienne/desk/clerk", "inbox")
        assert parse_qs(where.query) == {"added": ["note:i-1"]}
        done = client.get(sent.headers["location"]).text
        # Reloading the page adds nothing.
        client.get(sent.headers["location"])
        # Another member reads nothing of it by its key.
        as_member(desk, client, "max", "member")
        other = client.get("/apps/etienne/desk/member?added=note:i-1").text

    assert "Added to the inbox as note:i-1. It waits for an agent." in done
    assert "note:i-1" not in other
    (listed,) = items(desk)
    runtime = desk.state.apps.live("etienne", "desk").runtime
    item = runtime.inbox_item(INTAKE, listed["key"])
    assert (item["source"], item["subject"], item["text"]) == ("page", "Acme", "Signed by both.")
    assert len(item["id"]) == 32
    assert item["files"] == [
        {"name": "contract.pdf", "size": len(CONTRACT)},
        {"name": "notes.txt", "size": 20},
    ]
    path = runtime.inbox.file("note:i-1", "contract.pdf")
    assert path is not None and path.read_bytes() == CONTRACT
    # Kept as the person who added it, in their role.
    assert runtime.inbox.load("note:i-1").by == Caller("sam", "clerk")


def test_a_kind_with_a_handler_is_applied(desk: Starlette) -> None:
    with signed_in(desk) as client:
        csrf = csrf_for(desk, client)
        kept = add(client, "clerk", csrf, kind="status", subject="solved")
        applied = client.get(kept.headers["location"]).text
        refused = add(client, "clerk", csrf, kind="status", subject="maybe")
        waits = client.get(refused.headers["location"]).text

    assert "Added to the inbox as status:i-1. The app applied it." in applied
    assert (
        "Added to the inbox as status:i-2. The app didn&#39;t apply it, so it waits for an "
        "agent: &#39;maybe&#39; is no status: send open or solved."
    ) in waits
    runtime = desk.state.apps.live("etienne", "desk").runtime
    assert runtime.query_json(INTAKE, "statuses", {}) == ["solved"]
    assert [(one["key"], one["status"]) for one in items(desk)] == [
        ("status:i-2", "waiting"),
        ("status:i-1", "done"),
    ]


def test_the_panel_refuses_what_the_inbox_doesn_t_keep(desk: Starlette) -> None:
    big = b"x" * (MAX_INBOX_FILE + 1)
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "sam", "clerk")
        answers = {
            "a big file": add(client, "clerk", csrf, files=[("big.pdf", big)]),
            "six files": add(client, "clerk", csrf, files=[(f"{n}.txt", b"x") for n in range(6)]),
            "a long note": add(client, "clerk", csrf, text="x" * 100_001),
            "a longer note": add(client, "clerk", csrf, text="x" * (2 * MB)),
            "the same name": add(client, "clerk", csrf, files=[("a.txt", b"1"), ("a.txt", b"2")]),
            "nothing": add(client, "clerk", csrf, subject=" "),
            "a stated size": client.post(
                "/apps/etienne/desk/clerk/inbox",
                content=b"x",
                headers={
                    "content-type": "multipart/form-data; boundary=x",
                    "content-length": str(MAX_INBOX_UPLOAD + 1),
                },
            ),
        }

    said = {
        "a big file": (413, "big.pdf is bigger than 5.0 MB, the most an item keeps of a file"),
        "six files": (413, "An item takes at most 5 files, and you chose 6"),
        "a long note": (413, "The subject and note are at most 98 KB together"),
        "a longer note": (400, "An item takes a note and at most 5 files of 5.0 MB each"),
        "the same name": (400, "Two files are named a.txt: rename one."),
        "nothing": (400, "Write a note or choose a file to add."),
        "a stated size": (413, "An item takes a note and at most 5 files of 5.0 MB each"),
    }
    for case, (status, text) in said.items():
        answer = answers[case]
        assert (answer.status_code, text in answer.text) == (status, True), case
        assert 'class="alert alert-error"' in answer.text, case
    assert items(desk) == []


def test_the_panel_takes_only_its_own_site_s_form(desk: Starlette) -> None:
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "sam", "clerk")
        forged = add(client, "clerk", "wrong", subject="Acme")
        missing = add(client, "clerk", "", subject="Acme")
        elsewhere = client.post(
            "/apps/etienne/desk/clerk/inbox",
            data={"csrf": csrf, "kind": "note", "subject": "Acme"},
            headers={"origin": "https://elsewhere.example"},
        )
    for refused in (forged, missing, elsewhere):
        assert refused.status_code == 403 and "The form expired" in refused.text
    assert items(desk) == []


def test_a_role_that_may_not_add_is_refused(desk: Starlette) -> None:
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "rae", "reader")
        reader = add(client, "reader", csrf, subject="Acme")
        csrf = as_member(desk, client, "max", "member")
        status = add(client, "member", csrf, kind="status", subject="solved")
        unknown = add(client, "member", csrf, kind="ticket", subject="Acme")
        # Nor in a role the person doesn't hold.
        clerk = add(client, "clerk", csrf, subject="Acme")

    assert reader.status_code == 403 and "You can&#39;t add items here" in reader.text
    for refused in (status, unknown):
        assert refused.status_code == 403
        assert "Choose one of the kinds of item offered here." in refused.text
    assert clerk.status_code == 403
    assert items(desk) == []
