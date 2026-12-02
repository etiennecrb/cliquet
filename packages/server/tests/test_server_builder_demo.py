import anyio
import pytest
from fastmcp import Client as BuilderClient

from cliquet import screenshot
from tests.server_helpers import (  # ty: ignore[import-not-found]
    app_client,
    app_token,
    at_app,
    built,
    me_server,
    text,
)

pytestmark = [pytest.mark.browser, pytest.mark.slow]

needs_browser = pytest.mark.skipif(
    screenshot.find_browser() is None, reason="needs a Chrome, Chromium or Edge"
)

APP = '''\
# /// script
# requires-python = ">=3.14"
# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
# ///
"""A reading list: books and whether they are finished."""

import csv
from pathlib import Path
from typing import Annotated

from cliquet import (
    ActionContext,
    App,
    BaseModel,
    Field,
    InvariantContext,
    QueryContext,
    Refused,
    Screen,
)

BOOKS = "books.csv"
COLUMNS = {BOOKS: ["title", "status"]}

reading = App("reading", files=[BOOKS])


class Book(BaseModel):
    title: str
    status: str


def _books() -> list[Book]:
    try:
        with open(BOOKS, newline="") as f:
            return [Book(**row) for row in csv.DictReader(f)]
    except FileNotFoundError:
        return []


def _append(book: Book) -> None:
    new = not Path(BOOKS).exists()
    if new:
        fields = COLUMNS[BOOKS]
    else:
        with open(BOOKS, newline="") as f:
            fields = next(csv.reader(f))
    with open(BOOKS, "a", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields, extrasaction="ignore")
        if new:
            writer.writeheader()
        writer.writerow(book.model_dump())


@reading.action
def add_book(
    ctx: ActionContext,
    title: Annotated[
        str, Field(pattern=r"\\S", description="The book's title, unique on the list")
    ],
) -> None:
    """Add a book to the reading list."""
    _append(Book(title=title.strip(), status="reading"))


@reading.action
def finish_book(
    ctx: ActionContext,
    title: Annotated[
        str, Field(pattern=r"\\S", description="The book's title, as listed by books")
    ],
) -> None:
    """Mark a book as finished."""
    rows = _books()
    found = False
    for row in rows:
        if row.title == title:
            row.status = "finished"
            found = True
    if not found:
        raise Refused(f"There is no book {title!r} on the list.")
    with open(BOOKS, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS[BOOKS])
        writer.writeheader()
        writer.writerows(row.model_dump() for row in rows)


@reading.invariant("A title is listed once")
def unique_title(ctx: InvariantContext) -> list[str]:
    seen = set()
    problems = []
    for book in _books():
        key = book.title.casefold()
        if key in seen:
            problems.append(f"{book.title!r} is listed twice")
        seen.add(key)
    return problems


@reading.query
def books(ctx: QueryContext) -> list[Book]:
    """Every book on the list."""
    return _books()


SHELF = """
<header>
  <h2>Reading list</h2>
  <p class="muted">What you are reading, and what you finished</p>
</header>
<dl class="stats">
  <div>
    <dt>Books</dt>
    <dd>{{ books | length }}</dd>
  </div>
</dl>
<section class="card">
  <h3>Books</h3>
  {% if books %}
  <ul class="list">
    {% for book in books %}
    <li>
      <span class="layout-grow">{{ book.title }}</span>
      <span class="badge" data-variant="neutral">{{ book.status }}</span>
    </li>
    {% endfor %}
  </ul>
  {% else %}
  <p class="muted">No book on the list yet.</p>
  {% endif %}
  <form class="layout-row" data-call="add_book">
    <input class="layout-grow" name="title" placeholder="A book" aria-label="A book" required>
    <button>Add book</button>
  </form>
</section>
"""


@reading.view
def shelf(ctx: QueryContext) -> Screen:
    """The reading list, with a form to add a book."""
    return Screen(SHELF, books=books(ctx))
'''

TESTS = """\
from datetime import UTC, datetime

import pytest
from app import add_book, books, finish_book, reading, unique_title

from cliquet.testing import InvalidArguments, given

NOW = datetime(2026, 1, 1, tzinfo=UTC)


def test_adds_a_book() -> None:
    person = given(reading, {"books.csv": "title,status\\nDune,reading\\n"}, now=NOW).connect()
    person.call(add_book, title="Emma").expect_ok()
    assert [book.title for book in person.query(books)] == ["Dune", "Emma"]


def test_a_title_needs_text() -> None:
    person = given(reading, {}, now=NOW).connect()
    with pytest.raises(InvalidArguments):
        person.call(add_book, title=" ")


def test_refuses_a_title_listed_twice() -> None:
    person = given(reading, {"books.csv": "title,status\\nDune,reading\\n"}, now=NOW).connect()
    person.call(add_book, title="Dune").expect_refused(by=unique_title)


def test_finishes_a_book() -> None:
    person = given(reading, {"books.csv": "title,status\\nDune,reading\\n"}, now=NOW).connect()
    person.call(finish_book, title="Dune").expect_ok()
    assert person.query(books)[0].status == "finished"
"""

MIGRATION = '''\
import csv


def migrate() -> None:
    """Add the note column to the live books."""
    with open("books.csv", newline="") as f:
        rows = list(csv.DictReader(f))
    for row in rows:
        row["note"] = row.get("note", "")
    with open("books.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["title", "status", "note"])
        writer.writeheader()
        writer.writerows(rows)
'''


FIRST = """
builder.delete_file(path="tests/test_app.py")
checked = builder.check()
tested = builder.test()
started = builder.restart_preview()
shots = builder.screenshot()
clicked = builder.click(
    view="shelf", steps=[{"fill": "A book", "with": "Emma"}, {"click": "Add book"}]
)
# The click is kept in the preview: Emma is on the shelf already.
try:
    app.add_book(title="Emma")
    again = None
except Refused as refusal:
    again = str(refusal)
published = builder.publish(remark="First version")
{
    "ok": checked["ok"],
    "tools": [one["name"] for one in checked["definition"]["tools"]],
    "passed": tested["passed"],
    "files": started["files"],
    "shots": len(shots),
    "clicked": [call["tool"] for call in clicked["calls"]],
    "error": clicked["error"],
    "again": again,
    "published": published["published"],
    "data": published["data"],
}
"""

AGAIN = """
checked = builder.check()
report = builder.publish(remark="Add notes")
latest = builder.overview()["latest_changes"][0]
[checked["migration"], report["published"], report["data"], latest["action"]]
"""


@needs_browser
def test_an_assistant_builds_an_app(server, address) -> None:
    async def main() -> None:
        async with BuilderClient(me_server(server.state.apps)) as client:
            start = await client.session.call_tool("docs", {"topic": "start"})
            assert "builder.create()" in text(start)

            made = await client.call_tool(
                "build_app", {"app": "reading", "code": "builder.create()"}
            )
            assert built(made)["app"] == "reading"
            files = {
                "app.py": APP,
                "tests/test_reading.py": TESTS,
                "instructions.md": (
                    "# Reading list\n\nAdd a book with `app.add_book(title=...)`; read them "
                    "with `app.books()`."
                ),
                "data/books.csv": "title,status\nDune,reading\n",
            }
            first = await client.call_tool(
                "build_app", {"app": "reading", "files": files, "code": FIRST}
            )
            # Each picture follows the program's answer, after the line that names it.
            assert [part.type for part in first.content].count("image") == 3
            done = built(first)
            assert done.pop("again").startswith("Refused by: A title is listed once")
            assert "add_book" in done.pop("tools")
            assert done == {
                "ok": True,
                "passed": True,
                "files": [{"path": "data/books.csv", "size": 26}],
                "shots": 2,
                "clicked": ["shelf", "add_book", "shelf"],
                "error": None,
                "published": True,
                "data": "First data: books.csv.",
            }

            edits = [
                {
                    "path": "app.py",
                    "old": 'COLUMNS = {BOOKS: ["title", "status"]}',
                    "new": 'COLUMNS = {BOOKS: ["title", "status", "note"]}',
                },
                {
                    "path": "app.py",
                    "old": "class Book(BaseModel):\n    title: str\n    status: str",
                    "new": (
                        "class Book(BaseModel):\n    title: str\n    status: str\n"
                        '    note: str = ""'
                    ),
                },
            ]
            again = await client.call_tool(
                "build_app",
                {
                    "app": "reading",
                    "files": {"migrate.py": MIGRATION},
                    "edits": edits,
                    "code": AGAIN,
                },
            )
            rewrites = "The migration rewrites: books.csv."
            assert built(again) == [rewrites, True, rewrites, "app_publish"]

            token = app_token(server, "-", app="reading")
            async with app_client(address, "/apps/etienne/reading/mcp", token) as app:
                names = {tool.name for tool in (await app.list_tools()).tools}
                assert {"app_execute", "shelf"} <= names
                answer = await at_app(app, "app.books()", read_only=True)
            assert answer.structured_content is not None, answer.content
            rows = answer.structured_content["result"]
            assert rows and "note" in rows[0]

    anyio.run(main)
