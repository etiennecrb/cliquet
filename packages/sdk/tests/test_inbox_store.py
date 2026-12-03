"""The inbox's store alone: adding once by source and id, its limits, and each item's outcome,
safe across a stop between any two writes."""

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from cliquet import Caller
from cliquet import inbox as ib
from cliquet.limits import MAX_INBOX_CONTENT, MAX_INBOX_FILE

NOW = datetime(2026, 11, 10, 7, 0, tzinfo=ZoneInfo("Europe/Paris"))
COLLECTOR = Caller("helpdesk-bot", "collector", "tok-1")
TICKET = {"status": "open", "priority": 2}


@pytest.fixture
def inbox(tmp_path: Path) -> ib.Inbox:
    return ib.Inbox(tmp_path / ".git")


def add(
    inbox: ib.Inbox,
    id: str = "T-1",
    *,
    kind: str = "ticket",
    source: str = "helpdesk",
    subject: str = "Can't sign",
    text: str = "The button does nothing.",
    fields: Any = TICKET,
    files: dict[str, bytes] | None = None,
    now: datetime = NOW,
    due: datetime | None = None,
) -> tuple[ib.Item, bool]:
    return inbox.add(kind, source, id, subject, text, fields, files or {}, COLLECTOR, now, due=due)


def tree(folder: Path) -> dict[str, tuple[bytes, int]]:
    """Every file under `folder`, with its bytes and when it last changed."""
    return {
        str(path.relative_to(folder)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


class Stop(Exception):
    """A crash, between two writes."""


def stopping_at(monkeypatch: pytest.MonkeyPatch, k: int) -> None:
    """Make the `k`-th write from now on stop, as a crash would, before it writes."""
    real = ib.write_atomically
    count = 0

    def write(path: Path, data: bytes, mode: int = 0o600) -> None:
        nonlocal count
        count += 1
        if count == k:
            raise Stop
        real(path, data, mode)

    monkeypatch.setattr(ib, "write_atomically", write)


def writes(monkeypatch: pytest.MonkeyPatch, change: Any) -> int:
    """How many writes `change` makes."""
    real = ib.write_atomically
    count = 0

    def write(path: Path, data: bytes, mode: int = 0o600) -> None:
        nonlocal count
        count += 1
        real(path, data, mode)

    with monkeypatch.context() as patch:
        patch.setattr(ib, "write_atomically", write)
        change()
    return count


def test_keys_count_from_1_per_kind(inbox: ib.Inbox) -> None:
    assert add(inbox, "T-1")[0].key == "ticket:i-1"
    assert add(inbox, "T-2")[0].key == "ticket:i-2"
    assert add(inbox, "N-1", kind="note")[0].key == "note:i-1"
    assert add(inbox, "T-3")[0].key == "ticket:i-3"


def test_a_source_and_id_add_one_item(inbox: ib.Inbox) -> None:
    item, new = add(inbox, "T-1")
    assert new
    assert item.status == ib.WAITING
    assert item.by == COLLECTOR

    # A repeat answers the item kept, whatever it is sent with.
    again, new = add(inbox, "T-1", subject="Something else", now=NOW + timedelta(hours=1))
    assert not new
    assert (again.key, again.subject, again.added) == (item.key, "Can't sign", NOW)
    assert inbox.load(item.key) == item

    # Another source, or another kind, with the same id is another item.
    assert add(inbox, "T-1", source="email")[0].key == "ticket:i-2"
    assert add(inbox, "T-1", source="follow-up")[0].key == "ticket:i-3"
    assert add(inbox, "T-1", kind="note")[0].key == "note:i-1"
    assert len(inbox.waiting(["ticket", "note"], NOW)) == 4
    # Found by its source and id, without adding.
    assert inbox.find("ticket", "email", "T-1") == inbox.load("ticket:i-2")
    assert inbox.find("ticket", "email", "T-2") is None
    assert inbox.find("note", "helpdesk", "T-1") == inbox.load("note:i-1")


def test_a_repeat_answers_a_done_item_and_one_of_a_full_kind(
    inbox: ib.Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ib, "MAX_INBOX_WAITING", 2)
    first, _ = add(inbox, "T-1")
    add(inbox, "T-2")
    with pytest.raises(ib.OverLimit):
        add(inbox, "T-3")
    assert add(inbox, "T-2")[1] is False

    inbox.complete(first.key, "abc123", NOW)
    again, new = add(inbox, "T-1")
    assert not new
    assert (again.key, again.status) == (first.key, ib.DONE)
    # Sent again past the limits, as a ticket that grew: answered all the same.
    grown = {"big.bin": b"x" * (MAX_INBOX_FILE + 1)}
    again, new = add(inbox, "T-2", text="x" * MAX_INBOX_CONTENT, files=grown)
    assert not new and again.key == "ticket:i-2"


def test_a_stop_between_any_two_writes_of_an_add_never_adds_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {"a.pdf": b"%PDF one", "b.txt": b"two"}
    steps = writes(monkeypatch, lambda: add(ib.Inbox(tmp_path / "count"), "T-1", files=files))
    assert steps == 5  # the counter, the source's index, two files, the record
    for k in range(1, steps + 1):
        inbox = ib.Inbox(tmp_path / f"stop-{k}" / ".git")
        add(inbox, "T-0")
        with monkeypatch.context() as patch:
            stopping_at(patch, k)
            with pytest.raises(Stop):
                add(inbox, "T-1", files=files)
        assert inbox.load("ticket:i-2") is None

        # The retry, sent with other files, finishes the add, once.
        item, new = add(inbox, "T-1", files={"c.csv": b"three"})
        assert new
        # A stop after the counter and before the source's index wastes a key.
        assert item.key == ("ticket:i-3" if k == 2 else "ticket:i-2")
        assert inbox.file(item.key, "c.csv") is not None
        assert inbox.file(item.key, "a.pdf") is None
        assert not (inbox.folder / "ticket" / "files" / str(item.n) / "a.pdf").exists()
        assert add(inbox, "T-1") == (item, False)
        # Another item never gets the same key.
        other, _ = add(inbox, "T-9")
        assert other.n == item.n + 1
        assert [one.key for one in inbox.waiting(["ticket"], NOW)] == [
            "ticket:i-1",
            item.key,
            other.key,
        ]


@pytest.mark.parametrize("change", ["complete", "reopen"])
def test_a_stop_between_any_two_writes_of_a_move_leaves_one_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    def prepared(folder: Path) -> ib.Inbox:
        inbox = ib.Inbox(folder / ".git")
        add(inbox, "T-1")
        if change == "reopen":
            inbox.complete("ticket:i-1", "abc123", NOW)
        return inbox

    def move(inbox: ib.Inbox) -> None:
        if change == "complete":
            inbox.complete("ticket:i-1", "abc123", NOW)
        else:
            inbox.reopen("ticket:i-1", NOW)

    target = ib.DONE if change == "complete" else ib.WAITING
    counted = prepared(tmp_path / "count")
    steps = writes(monkeypatch, lambda: move(counted))
    assert steps == 2  # the index and the record, in the order that keeps the index whole
    for k in range(1, steps + 1):
        inbox = prepared(tmp_path / f"stop-{k}")
        with monkeypatch.context() as patch:
            stopping_at(patch, k)
            with pytest.raises(Stop):
                move(inbox)
        consistent(inbox)
        move(inbox)
        consistent(inbox)
        item = inbox.load("ticket:i-1")
        assert item is not None
        assert item.status == target


def test_a_record_left_on_both_sides_reads_as_the_later(inbox: ib.Inbox) -> None:
    item, _ = add(inbox, "T-1")
    waiting = inbox.folder / "ticket" / "waiting" / "1.json"
    before = waiting.read_bytes()
    inbox.complete(item.key, "abc123", NOW)
    # As a stop between writing the done record and removing the waiting one leaves them.
    waiting.write_bytes(before)
    consistent(inbox)
    assert inbox.waiting(["ticket"], NOW) == []
    loaded = inbox.load(item.key)
    assert loaded is not None
    assert loaded.status == ib.DONE


def consistent(inbox: ib.Inbox) -> None:
    """Each item reads with one status, in the listings as in `load`."""
    item = inbox.load("ticket:i-1")
    assert item is not None
    waiting = [one.key for one in inbox.listed(["ticket"], ib.WAITING, None, 100, NOW)]
    done = [one.key for one in inbox.listed(["ticket"], ib.DONE, None, 100, NOW)]
    assert waiting == (["ticket:i-1"] if item.status == ib.WAITING else [])
    assert done == (["ticket:i-1"] if item.status == ib.DONE else [])


def test_content_is_at_most_100_kb(inbox: ib.Inbox) -> None:
    fields = {"body": "x" * 1000}
    rest = MAX_INBOX_CONTENT - len('{"body":""}') - 1000 - len("Hi")
    add(inbox, "T-1", subject="Hi", text="é" * (rest // 2), fields=fields)
    with pytest.raises(ib.OverLimit, match="past the 100,000 an item keeps: send the rest as"):
        add(inbox, "T-2", subject="Hi", text="x" * (rest + 1), fields=fields)


@pytest.mark.parametrize("part", ["subject", "text", "fields"])
def test_content_is_utf_8(inbox: ib.Inbox, part: str) -> None:
    content: dict[str, Any] = {"subject": "Hi", "text": "", "fields": {}}
    content[part] = {"note": "\ud800"} if part == "fields" else "\ud800"
    with pytest.raises(ib.OverLimit, match="a character UTF-8 can't keep"):
        add(inbox, **content)


@pytest.mark.parametrize("fields", [["a"], {"a": float("nan")}, {"a": object()}])
def test_fields_are_a_json_object(inbox: ib.Inbox, fields: Any) -> None:
    with pytest.raises(ib.OverLimit, match="fields are a JSON object"):
        add(inbox, fields=fields)


@pytest.mark.parametrize("value", ["", "x" * 201, "two\nlines", " edge", "a  b", "tab\there"])
def test_a_source_and_an_id_are_key_values(inbox: ib.Inbox, value: str) -> None:
    with pytest.raises(ib.OverLimit, match="An item's source is 1 to 200 characters"):
        add(inbox, source=value)
    with pytest.raises(ib.OverLimit, match="An item's id is 1 to 200 characters"):
        add(inbox, value)
    assert add(inbox, "x" * 200, source="y" * 200)[1]


def test_an_item_keeps_at_most_5_files_of_5_mb(inbox: ib.Inbox) -> None:
    six = {f"f{n}.txt": b"x" for n in range(6)}
    with pytest.raises(ib.OverLimit, match="at most 5 files, and this one has 6"):
        add(inbox, "T-1", files=six)
    with pytest.raises(ib.OverLimit, match=r"at most 5 MB, and 'big\.bin' is 5,242,881 bytes"):
        add(inbox, "T-2", files={"big.bin": b"x" * (MAX_INBOX_FILE + 1)})
    with pytest.raises(ib.OverLimit, match=r"would both be named 'a_b\.pdf'"):
        add(inbox, "T-3", files={"a b.pdf": b"1", "a?b.pdf": b"2"})
    assert inbox.load("ticket:i-1") is None
    item, _ = add(
        inbox, "T-4", files={"big.bin": b"x" * MAX_INBOX_FILE, **dict(list(six.items())[:4])}
    )
    assert len(item.files) == 5


def test_a_kind_keeps_at_most_its_waiting_items(
    inbox: ib.Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ib, "MAX_INBOX_WAITING", 2)
    add(inbox, "T-1")
    add(inbox, "T-2", due=NOW + timedelta(days=3))
    with pytest.raises(ib.OverLimit, match="The ticket inbox already has 2 items waiting"):
        add(inbox, "T-3")
    # Other kinds have their own.
    add(inbox, "N-1", kind="note")
    inbox.complete("ticket:i-1", None, NOW)
    assert add(inbox, "T-3")[0].key == "ticket:i-3"


def test_files_are_kept_and_read_back(inbox: ib.Inbox) -> None:
    item, _ = add(inbox, files={"contract.pdf": b"%PDF-1.7", "../notes 1.txt": b"see p.2"})
    assert item.files == [
        {"name": "contract.pdf", "size": 8},
        {"name": "notes_1.txt", "size": 7},
    ]
    path = inbox.file(item.key, "contract.pdf")
    assert path is not None
    assert path.read_bytes() == b"%PDF-1.7"
    notes = inbox.file(item.key, "notes_1.txt")
    assert notes is not None
    assert notes.read_bytes() == b"see p.2"
    for name in ("../notes 1.txt", "missing.pdf", "../1/contract.pdf"):
        assert inbox.file(item.key, name) is None
    assert inbox.file("ticket:i-2", "contract.pdf") is None
    assert item.plain() == {
        "key": "ticket:i-1",
        "kind": "ticket",
        "source": "helpdesk",
        "id": "T-1",
        "subject": "Can't sign",
        "text": "The button does nothing.",
        "fields": TICKET,
        "files": ["contract.pdf", "notes_1.txt"],
        "added": NOW.isoformat(),
    }


def test_complete_reopen_and_refused(inbox: ib.Inbox) -> None:
    item, _ = add(inbox, "T-1")
    later = NOW + timedelta(minutes=5)
    assert inbox.refused(item.key, "Refused by: a request has a customer", later)
    assert inbox.complete(item.key, "abc123", later)
    done = inbox.load(item.key)
    assert done is not None
    assert (done.status, done.done_at, done.done_commit) == (ib.DONE, later, "abc123")
    assert done.refusal == {
        "message": "Refused by: a request has a customer",
        "at": later.isoformat(),
    }

    # A done item keeps its first outcome.
    assert not inbox.complete(item.key, "def456", later + timedelta(minutes=1))
    done = inbox.load(item.key)
    assert done is not None
    assert done.done_commit == "abc123"

    assert inbox.reopen(item.key, later)
    back = inbox.load(item.key)
    assert back is not None
    assert (back.status, back.done_at, back.done_commit) == (ib.WAITING, None, None)
    assert not inbox.reopen(item.key, later)
    assert inbox.complete(item.key, None, later)
    done = inbox.load(item.key)
    assert done is not None
    assert done.done_commit is None

    # An unknown key, or one that can't be a key, changes nothing.
    before = tree(inbox.folder)
    for key in ("ticket:i-9", "note:i-1", "ticket:i-01", "ticket:1", "../x:i-1", "Ticket:i-1"):
        assert not inbox.complete(key, "abc123", NOW)
        assert not inbox.reopen(key, NOW)
        assert not inbox.refused(key, "no", NOW)
        assert inbox.load(key) is None
    assert tree(inbox.folder) == before


def test_waiting_is_listed_apart_from_done(
    inbox: ib.Inbox, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ib, "RECENT", 2)
    for n in range(1, 6):
        add(
            inbox,
            f"T-{n}",
            subject="Can't sign" if n % 2 else "Invoice",
            now=NOW + timedelta(minutes=n),
        )
    for n in (1, 3, 4):
        inbox.complete(f"ticket:i-{n}", f"c{n}", NOW + timedelta(hours=n))

    def keys(status: str, subject: str | None = None, limit: int = 20) -> list[str]:
        return [item.key for item in inbox.listed(["ticket"], status, subject, limit, NOW)]

    # Reading those waiting never reads a done item, nor does reading the latest done read
    # one past the index.
    (inbox.folder / "ticket" / "closed" / "1.json").write_text("not a record")
    assert keys(ib.WAITING) == ["ticket:i-2", "ticket:i-5"]
    assert keys(ib.WAITING, limit=1) == ["ticket:i-2"]
    assert keys(ib.WAITING, "Invoice") == ["ticket:i-2"]
    assert [item.key for item in inbox.waiting(["ticket"], NOW)] == ["ticket:i-2", "ticket:i-5"]
    assert keys(ib.DONE) == ["ticket:i-4", "ticket:i-3"]
    inbox.complete("ticket:i-5", "c5", NOW + timedelta(hours=5))
    (inbox.folder / "ticket" / "closed" / "3.json").write_text("not a record")
    # The latest done first, of the latest 2.
    assert keys(ib.DONE) == ["ticket:i-5", "ticket:i-4"]
    assert keys(ib.DONE, "Invoice") == ["ticket:i-4"]
    assert keys(ib.DONE, limit=1) == ["ticket:i-5"]
    with pytest.raises(ValueError, match="one of waiting, scheduled, done"):
        keys("claimed")


def test_several_kinds_list_together(inbox: ib.Inbox) -> None:
    add(inbox, "T-1", now=NOW + timedelta(minutes=2))
    add(inbox, "N-1", kind="note", now=NOW + timedelta(minutes=1))
    add(inbox, "N-2", kind="note", now=NOW + timedelta(minutes=2))
    waiting = inbox.listed(["ticket", "note"], ib.WAITING, None, 20, NOW)
    assert [item.key for item in waiting] == ["note:i-1", "note:i-2", "ticket:i-1"]
    assert [item.key for item in inbox.listed(["ticket"], ib.WAITING, None, 20, NOW)] == [
        "ticket:i-1"
    ]


def test_an_item_not_yet_due_is_only_scheduled(inbox: ib.Inbox) -> None:
    thursday = NOW + timedelta(days=2)
    add(inbox, "T-1")
    later, _ = add(inbox, "T-2", due=thursday)
    soon, _ = add(inbox, "T-3", due=NOW + timedelta(minutes=30))
    assert later.since == thursday
    assert soon.since == NOW + timedelta(minutes=30)

    def keys(status: str, now: datetime) -> list[str]:
        return [item.key for item in inbox.listed(["ticket"], status, None, 20, now)]

    assert keys(ib.WAITING, NOW) == ["ticket:i-1"]
    assert keys(ib.SCHEDULED, NOW) == ["ticket:i-3", "ticket:i-2"]
    assert [item.key for item in inbox.waiting(["ticket"], NOW)] == ["ticket:i-1"]
    assert inbox.count_waiting(["ticket"], NOW, NOW) == 1
    assert keys(ib.WAITING, NOW + timedelta(minutes=29)) == ["ticket:i-1"]

    # Each falls due at its time, and waits from then, the longest waiting first.
    assert keys(ib.WAITING, NOW + timedelta(minutes=30)) == ["ticket:i-1", "ticket:i-3"]
    assert keys(ib.SCHEDULED, NOW + timedelta(minutes=30)) == ["ticket:i-2"]
    assert keys(ib.WAITING, thursday) == ["ticket:i-1", "ticket:i-3", "ticket:i-2"]
    assert keys(ib.SCHEDULED, thursday) == []
    assert [item.key for item in inbox.waiting(["ticket"], thursday)] == keys(ib.WAITING, thursday)
    assert inbox.count_waiting(["ticket"], thursday, thursday) == 3
    assert inbox.count_waiting(["ticket"], thursday - timedelta(minutes=1), thursday) == 2
    assert inbox.count_waiting(["ticket"], NOW + timedelta(minutes=29), thursday) == 1


def test_count_waiting_counts_those_waiting_since_a_time(inbox: ib.Inbox) -> None:
    add(inbox, "T-1")
    add(inbox, "T-2", now=NOW + timedelta(hours=1))
    add(inbox, "N-1", kind="note")
    tomorrow = NOW + timedelta(days=1)
    assert inbox.count_waiting(["ticket"], NOW, tomorrow) == 1
    # A wait of 0 counts an item at once.
    assert inbox.count_waiting(["ticket"], NOW, NOW) == 1
    assert inbox.count_waiting(["ticket"], NOW - timedelta(seconds=1), NOW) == 0
    assert inbox.count_waiting(["ticket", "note"], tomorrow, tomorrow) == 3
    assert inbox.count_waiting(["ticket", "note"], tomorrow, tomorrow, held={"ticket:i-1"}) == 2
    inbox.complete("ticket:i-1", None, NOW)
    assert inbox.count_waiting(["ticket"], tomorrow, tomorrow) == 1


def test_an_item_cliquet_adds_has_no_caller(inbox: ib.Inbox) -> None:
    item, _ = inbox.add(
        "ticket", "schedule:monthly", "2026-12-01", "Reports", "", {}, {}, None, NOW
    )
    loaded = inbox.load(item.key)
    assert loaded is not None
    assert loaded.by is None


def test_reads_write_nothing(inbox: ib.Inbox) -> None:
    def read() -> None:
        for kinds in (["ticket"], ["ticket", "note"], ["nothing"]):
            inbox.waiting(kinds, NOW)
            inbox.count_waiting(kinds, NOW, NOW)
            for status in ib.LISTED:
                inbox.listed(kinds, status, None, 100, NOW)
        for key in ("ticket:i-1", "ticket:i-2", "ticket:i-9"):
            inbox.load(key)
            inbox.file(key, "a.pdf")

    read()
    assert not inbox.folder.exists()
    add(inbox, "T-1", files={"a.pdf": b"%PDF"})
    add(inbox, "T-2", due=NOW + timedelta(days=1))
    waiting = inbox.folder / "ticket" / "waiting" / "1.json"
    record = waiting.read_bytes()
    inbox.complete("ticket:i-1", "abc123", NOW)
    # As a stop in a move leaves it, with a record on both sides.
    waiting.write_bytes(record)
    before = tree(inbox.folder)
    read()
    assert tree(inbox.folder) == before
