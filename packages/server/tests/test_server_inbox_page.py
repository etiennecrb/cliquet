"""A role's inbox page: the items it sees, all of a kind it handles and its own of a kind it only
adds, and the form that adds one, its files past what a message brings, within the inbox's own
limits."""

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
from cliquet_server.web import MAX_INBOX_UPLOAD, app_pages

from .server_helpers import NOW, act_as, csrf_for, member, sign_in, signed_in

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
    """Post the inbox form on `role`'s inbox page."""
    return client.post(
        f"/apps/etienne/desk/{role}/inbox",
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


def page(client: TestClient, role: str) -> httpx2.Response:
    """`role`'s inbox page."""
    return client.get(f"/apps/etienne/desk/{role}/inbox")


def test_the_inbox_page_is_for_the_roles_that_add_or_handle(desk: Starlette) -> None:
    with signed_in(desk) as client:
        # The owner adds and reads any kind, in any role.
        owner = page(client, "reader")
        as_member(desk, client, "sam", "clerk")
        clerk = page(client, "clerk")
        as_member(desk, client, "max", "member")
        only_notes = page(client, "member")
        as_member(desk, client, "ida", "intake")
        intake = page(client, "intake")
        as_member(desk, client, "rae", "reader")
        reader = page(client, "reader")

    for answer in (owner, clerk, only_notes, intake):
        assert answer.status_code == 200
        assert 'href="/apps/etienne/desk/' in answer.text and "<h1>Inbox</h1>" in answer.text
    assert 'class="app-line-name" href="/apps/etienne/desk/clerk"' in clerk.text
    for answer in (owner, clerk):
        assert TITLE in answer.text
        assert '<option value="note"' in answer.text and '<option value="status"' in answer.text
    assert TITLE in only_notes.text and 'name="kind" value="note"' in only_notes.text
    assert "status" not in only_notes.text
    assert 'enctype="multipart/form-data"' in clerk.text and 'name="csrf"' in clerk.text
    assert 'action="/apps/etienne/desk/clerk/inbox"' in clerk.text
    # A role that only handles reads the items, with no form; one that only adds, its own.
    assert TITLE not in intake.text
    assert "No item waits for an agent, and none is claimed." in intake.text
    assert "No item you added waits for an agent, and none is claimed." in clerk.text
    assert reader.status_code == 403 and "You can&#39;t use the inbox here" in reader.text


def test_a_role_s_page_with_no_screen_links_its_inbox(desk: Starlette) -> None:
    with signed_in(desk) as client:
        pages = {}
        for login, role in (("sam", "clerk"), ("ida", "intake"), ("rae", "reader")):
            as_member(desk, client, login, role)
            pages[role] = client.get(f"/apps/etienne/desk/{role}").text

    # The desk has no screen, so no bar: its line links the inbox of a role that adds or
    # handles items.
    for role in ("clerk", "intake"):
        assert f'href="/apps/etienne/desk/{role}/inbox">Inbox</a>' in pages[role]
    assert "/inbox" not in pages["reader"]


def test_a_note_and_files_land_as_an_item(desk: Starlette) -> None:
    files = [("contract.pdf", CONTRACT), ("notes.txt", b"Call back on Monday.")]
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "sam", "clerk")
        sent = add(client, "clerk", csrf, subject="Acme", text="Signed by both.", files=files)
        assert sent.status_code == 303
        where = urlsplit(sent.headers["location"])
        assert (where.path, where.fragment) == ("/apps/etienne/desk/clerk/inbox", "")
        assert parse_qs(where.query) == {"added": ["note:i-1"]}
        done = client.get(sent.headers["location"]).text
        # Reloading the page adds nothing.
        client.get(sent.headers["location"])
        # Another member reads nothing of it by its key.
        as_member(desk, client, "max", "member")
        other = client.get("/apps/etienne/desk/member/inbox?added=note:i-1").text

    assert "Added to the inbox as note:i-1. It waits for an agent." in done
    assert "<code>note:i-1</code>" in done and "Files: contract.pdf, notes.txt" in done
    assert '<span class="inbox-subject">Acme</span>' in done
    assert "note:i-1" not in other and "Acme" not in other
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
    # The page lists the item still waiting, with why the app didn't apply it, not the done one.
    assert "<code>status:i-1</code>" not in waits
    assert "<code>status:i-2</code>" in waits
    assert "The app didn't apply it: &#39;maybe&#39; is no status" in waits
    runtime = desk.state.apps.live("etienne", "desk").runtime
    assert runtime.query_json(INTAKE, "statuses", {}) == ["solved"]
    assert [(one["key"], one["status"]) for one in items(desk)] == [
        ("status:i-2", "waiting"),
        ("status:i-1", "done"),
    ]


def test_the_form_refuses_what_the_inbox_doesn_t_keep(desk: Starlette) -> None:
    big = b"x" * (MAX_INBOX_FILE + 1)
    twins = [("a.txt", b"1"), ("a.txt", b"2")]
    with signed_in(desk) as client:
        csrf = as_member(desk, client, "sam", "clerk")
        answers = {
            "a big file": add(client, "clerk", csrf, files=[("big.pdf", big)]),
            "six files": add(client, "clerk", csrf, files=[(f"{n}.txt", b"x") for n in range(6)]),
            "a long note": add(client, "clerk", csrf, text="x" * 100_001),
            "a longer note": add(client, "clerk", csrf, text="x" * (2 * MB)),
            "the same name": add(
                client, "clerk", csrf, "status", twins, subject="Kept", text="Still here."
            ),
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
        assert "Waiting and claimed" in answer.text, case
    # A refused form holds what was sent, to send again.
    kept = answers["the same name"].text
    assert '<option value="status" selected>' in kept and 'value="Kept"' in kept
    assert ">Still here.</textarea>" in kept
    assert items(desk) == []


def test_the_form_takes_only_its_own_site_s_form(desk: Starlette) -> None:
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
        # A role that only handles items adds none.
        csrf = as_member(desk, client, "ida", "intake")
        intake = add(client, "intake", csrf, subject="Acme")
        csrf = as_member(desk, client, "max", "member")
        status = add(client, "member", csrf, kind="status", subject="solved")
        unknown = add(client, "member", csrf, kind="ticket", subject="Acme")
        # Nor in a role the person doesn't hold.
        clerk = add(client, "clerk", csrf, subject="Acme")

    for refused in (reader, intake):
        assert refused.status_code == 403 and "You can&#39;t add items here" in refused.text
    for refused in (status, unknown):
        assert refused.status_code == 403
        assert "Choose one of the kinds of item offered here." in refused.text
    assert clerk.status_code == 403
    assert items(desk) == []


def test_a_role_that_only_adds_sees_its_own_items(desk: Starlette) -> None:
    people = {
        "sam": person(desk, "sam", "clerk"),
        "max": person(desk, "max", "member"),
        "moe": person(desk, "moe", "member"),
    }
    pages = {}
    # One client, one server lifespan: two at once would run the server's loops twice.
    with signed_in(desk) as client:

        def sign_in_as(login: str) -> str:
            client.cookies.clear()
            act_as(desk, client, people[login])
            return csrf_for(desk, client)

        add(client, "clerk", sign_in_as("sam"), subject="Acme")
        # Two people in one role each see only their own.
        add(client, "member", sign_in_as("max"), subject="Globex")
        add(client, "member", sign_in_as("moe"), subject="Initech")
        pages["moe"] = page(client, "member").text
        sign_in_as("max")
        pages["max"] = page(client, "member").text
        # Sam's own item, claimed by the intake team, says it is claimed, not by whom:
        # that is the handlers' to know.
        runtime = desk.state.apps.live("etienne", "desk").runtime
        runtime.take_claim(INTAKE, ["note:i-1"])
        sign_in_as("sam")
        pages["sam"] = page(client, "clerk").text
        as_member(desk, client, "ida", "intake")
        pages["ida"] = page(client, "intake").text
        client.cookies.clear()
        sign_in(client)
        pages["owner"] = page(client, "reader").text

    seen = {
        login: {one for one in ("Acme", "Globex", "Initech") if one in text}
        for login, text in pages.items()
    }
    assert seen == {
        "sam": {"Acme"},
        "max": {"Globex"},
        "moe": {"Initech"},
        "ida": {"Acme", "Globex", "Initech"},
        "owner": {"Acme", "Globex", "Initech"},
    }
    assert "Claimed</span>" in pages["sam"] and "ida" not in pages["sam"]
    # The kind's handlers, and the owner, see every item, the newest first.
    intake = pages["ida"]
    assert 0 < intake.index("Initech") < intake.index("Globex") < intake.index("Acme")
    assert intake.count("Waiting</span>") == 2 and "Claimed by ida" in intake


def test_the_page_lists_the_newest_items_and_says_how_many_more(
    desk: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app_pages, "_LISTED", 2)
    with signed_in(desk) as client:
        csrf = csrf_for(desk, client)
        for subject in ("First", "Second", "Third"):
            add(client, "clerk", csrf, subject=subject)
        listed = page(client, "clerk").text

    assert "First" not in listed and listed.index("Third") < listed.index("Second")
    assert "1 older item not shown." in listed
