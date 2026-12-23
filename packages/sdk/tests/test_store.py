import errno
import fcntl
import json
import logging
import subprocess
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cliquet.commits import effect_value, freed_value, key_mention
from cliquet.store import FULL_ID, GitFailed, GitStore, Gone, Moved, scratch_repository

NOW = datetime(2026, 11, 10, 18, 30, tzinfo=ZoneInfo("Europe/Paris"))
BRANCH = "refs/app/transactions/t-0123456789abcdef"


def message(label: str) -> str:
    """A commit message with the trailer that marks a commit as Cliquet's."""
    return f"{label}\n\nApp-Action: {label}\nApp-Caller: test\n"


@pytest.fixture
def store(tmp_path: Path) -> GitStore:
    data = scratch_repository(tmp_path, {"log.txt": b"start\n"})
    return GitStore(data)


def on_disk(store: GitStore) -> str:
    return (store.data_dir / "log.txt").read_text()


def objects(store: GitStore) -> dict[str, int]:
    """What `git count-objects -v` says: the loose objects, the packs, and the rest."""
    counted = store._git("count-objects", "-v")
    pairs = (line.partition(": ") for line in counted.splitlines())
    return {name: int(value) for name, _, value in pairs}


def flushes(trace: Path) -> list[tuple[str, int]]:
    """Each git command in a trace git wrote of itself, with the files it flushed to disk."""
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    counted = {
        event["sid"]: event["count"]
        for event in events
        if event["event"] == "counter" and event["name"] == "hardware-flush"
    }
    return [(e["name"], counted.get(e["sid"], 0)) for e in events if e["event"] == "cmd_name"]


def wait_for_pack(store: GitStore) -> None:
    """Wait, with a deadline, for the pack a write started on a thread of its own to end."""
    assert store._packing.acquire(timeout=20), "the pack didn't finish in time"
    store._packing.release()


def built_not_referenced(store: GitStore, content: bytes) -> str:
    """A commit built apart from every ref, as a write builds one before it moves HEAD."""
    head = store.head()
    assert head is not None
    store.branch(BRANCH, head)
    commit = store.commit(head, {"log.txt": content}, message("building"), "test", NOW, ref=BRANCH)
    store.drop(BRANCH)
    return commit


def lose(store: GitStore, revision: str, *, deleted: bool = False) -> None:
    """Empty the object a revision names, as a power cut can leave one, or delete it."""
    lost = store._git("rev-parse", revision).strip()
    kept = store.git_dir / "objects" / lost[:2] / lost[2:]
    kept.chmod(0o600)
    if deleted:
        kept.unlink()
    else:
        kept.write_bytes(b"")


@contextmanager
def cut_off(monkeypatch: pytest.MonkeyPatch) -> Generator[None]:
    """A write that stops once HEAD moved, before the files on disk and the index follow it."""

    def stop(*args: object) -> None:
        raise KeyboardInterrupt("stopped before the files are written")

    with monkeypatch.context() as patched:
        patched.setattr(GitStore, "_mirror", stop)
        yield


def branch_of(store: GitStore, lines: list[str]) -> tuple[str, str]:
    """A branch from HEAD with one commit per line. Returns the base and the branch's tip."""
    base = store.head()
    assert base is not None
    store._git("update-ref", BRANCH, base)
    text = "start\n"
    tip = base
    for line in lines:
        text += line + "\n"
        tip = store.commit(tip, {"log.txt": text.encode()}, message(line), "test", NOW, ref=BRANCH)
    return base, tip


def moved_past(store: GitStore, contents: list[bytes]) -> str:
    """Move HEAD to each commit in turn, as a publish did before it repaired first: Cliquet's
    own commits, which leave the files on disk where they are."""
    base = store.head()
    assert base is not None
    store._git("update-ref", BRANCH, base)
    for content in contents:
        base = store.commit(base, {"log.txt": content}, message("publish"), "test", NOW, ref=BRANCH)
        store._git("update-ref", "-m", "cliquet: advance", "HEAD", base)
    store.drop(BRANCH)
    return base


def test_commit_on_a_ref(store: GitStore) -> None:
    head = store.head()
    base, tip = branch_of(store, ["one"])
    assert store.head() == head
    assert store.head(BRANCH) == tip
    assert store.read(tip, ("log.txt",)) == {"log.txt": b"start\none\n"}
    assert on_disk(store) == "start\n"
    assert store.dirty() == []
    assert [e.subject for e in store.log(ref=BRANCH)][:1] == ["one"]
    assert [e.subject for e in store.log()][:1] == ["given"]
    with pytest.raises(Moved):
        store.commit(base, {"log.txt": b"other\n"}, message("late"), "test", NOW, ref=BRANCH)
    assert store.head(BRANCH) == tip
    store.drop(BRANCH)
    assert store.head(BRANCH) is None


def test_advance(store: GitStore) -> None:
    base, tip = branch_of(store, ["one", "two"])
    store.advance(BRANCH, base)
    assert store.head() == tip
    assert on_disk(store) == "start\none\ntwo\n"
    assert store.dirty() == []
    assert store.recorded() == tip

    branch_of(store, ["three"])
    elsewhere = store.commit(
        tip, {"log.txt": b"start\nelsewhere\n"}, message("elsewhere"), "test", NOW
    )
    with pytest.raises(Moved):
        store.advance(BRANCH, tip)
    assert on_disk(store) == "start\nelsewhere\n"
    assert store.recorded() == elsewhere


def test_repair_after_a_cut_off_advance(store: GitStore, monkeypatch: pytest.MonkeyPatch) -> None:
    base, tip = branch_of(store, ["one", "two", "three"])
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.advance(BRANCH, base)
    assert store.head() == tip
    assert on_disk(store) == "start\n"
    assert store.dirty() == ["log.txt"]
    # The files on disk are the record's, though HEAD moved: that is what makes them Cliquet's.
    assert store.recorded() == base
    assert store.repair() == []
    assert on_disk(store) == "start\none\ntwo\nthree\n"
    assert store.dirty() == []
    assert store.recorded() == tip


def test_repair_records_a_commit_once_the_files_match_it(store: GitStore) -> None:
    """A repository from before the record keeps one as soon as nothing is dirty."""
    store.drop(store.record_ref)
    assert store.recorded() is None
    assert store.repair() == []
    assert store.recorded() == store.head()


def test_each_folder_keeps_its_own_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A publish's store covers the whole repository, a data folder only its own files: the
    data folder's repair never claims a commit the code hasn't reached, so the code's record
    still finishes a publish cut off after its commit."""
    data = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}))
    root = GitStore(tmp_path)
    assert data.record_ref != root.record_ref
    base = root.commit(root.head(), {"app.py": b"one\n"}, message("publish"), "test", NOW)
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        root.commit(base, {"app.py": b"two\n"}, message("publish"), "test", NOW)
    assert (tmp_path / "app.py").read_text() == "one\n"
    # The data folder's files are where its own record left them, so it records HEAD, and the
    # code's record still names the commit the file on disk holds.
    assert data.repair() == []
    assert data.recorded() == root.head()
    assert root.recorded() == base
    assert root.repair() == []
    assert (tmp_path / "app.py").read_text() == "two\n"
    assert root.recorded() == root.head()


def test_an_edit_beside_a_cut_off_advance_is_someone_else_s(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n", "other.txt": b"x\n"}))
    base, _ = branch_of(store, ["one", "two"])
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.advance(BRANCH, base)
    (store.data_dir / "other.txt").write_text("edited by hand\n")
    assert store.repair() == ["other.txt"]
    assert on_disk(store) == "start\none\ntwo\n"
    # The record stays where it was: what is left dirty isn't Cliquet's to settle.
    assert store.recorded() == base


def test_a_write_records_the_files_it_matched(store: GitStore) -> None:
    """A commit on HEAD names the commit the files on disk and their index entries match."""
    assert store.recorded() == store.head()
    commit = store.commit(store.head(), {"log.txt": b"one\n"}, message("one"), "test", NOW)
    assert store.recorded() == commit == store.head()


def test_a_write_moved_past_twice_is_still_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A write cut off before the files follow HEAD, then two commits on top of it, as a
    publish moved HEAD on: the record still names what the files hold, so they are Cliquet's
    own and are put right, rather than returned as someone else's edit."""
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}))
    base = store.head()
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(base, {"log.txt": b"one\n"}, message("one"), "test", NOW)
    assert on_disk(store) == "start\n" and store.recorded() == base
    moved = moved_past(store, [b"two\n", b"three\n"])
    assert store.head() == moved
    # HEAD^ holds `two`, so only the record can say where the files on disk belong.
    assert store.repair() == []
    assert on_disk(store) == "three\n"
    assert store.dirty() == [] and store.recorded() == moved


def test_a_repair_cut_off_after_its_first_file_finishes_on_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n", "other.txt": b"x\n"}))
    head = store.head()
    changes: dict[str, bytes | None] = {"log.txt": b"one\n", "other.txt": b"y\n"}
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(head, changes, message("one"), "test", NOW)
    assert store.dirty() == ["log.txt", "other.txt"]
    real = GitStore._mirror
    repaired: list[dict[str, bytes | None]] = []

    def stop_after_one(self: GitStore, up: dict[str, bytes | None], entries: bytes) -> None:
        if repaired:
            raise KeyboardInterrupt("stopped between the files")
        repaired.append(up)
        real(self, up, entries)

    with monkeypatch.context() as patched:
        patched.setattr(GitStore, "_mirror", stop_after_one)
        with pytest.raises(KeyboardInterrupt):
            store.repair()
    # Its first file went, the record didn't: the one left is still Cliquet's to put right.
    assert store.dirty() == ["other.txt"] and store.recorded() == head
    assert store.repair() == []
    assert (store.data_dir / "other.txt").read_text() == "y\n"
    assert store.dirty() == [] and store.recorded() == store.head()


def test_a_cut_off_write_that_moved_a_file_is_finished(
    store: GitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is gone from one name and has the same content under another, which git's
    status would show as one renamed file."""
    base = store.commit(store.head(), {"open/x-1.md": b"one\n"}, message("open"), "test", NOW)
    moved: dict[str, bytes | None] = {"open/x-1.md": None, "closed/x-1.md": b"one\n"}
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(base, moved, message("close"), "test", NOW)
    assert store.dirty() == ["closed/x-1.md", "open/x-1.md"]
    assert store.repair() == []
    assert (store.data_dir / "closed/x-1.md").read_bytes() == b"one\n"
    assert not (store.data_dir / "open/x-1.md").exists()
    assert store.dirty() == [] and store.recorded() == store.head()


def test_a_commit_stands_while_another_git_holds_the_index(
    store: GitStore, caplog: pytest.LogCaptureFixture
) -> None:
    """A `git status` that an editor runs beside the app takes the index's lock for a moment.
    HEAD moved by then, so the write must not answer that it failed."""
    lock = store.git_dir / "index.lock"
    lock.touch()
    commit = store.commit(store.head(), {"log.txt": b"one\n"}, message("one"), "test", NOW)
    assert store.head() == commit != store.recorded()
    assert [r.levelname for r in caplog.records if r.name == "cliquet.store"] == ["WARNING"]
    lock.unlink()
    # What the next write does first.
    assert store.repair() == []
    assert on_disk(store) == "one\n"
    assert store.dirty() == [] and store.recorded() == commit


def test_an_advance_stands_when_the_disk_is_full(
    store: GitStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    base, tip = branch_of(store, ["one"])

    def full(self: Path, content: bytes) -> int:
        raise OSError(errno.ENOSPC, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(Path, "write_bytes", full)
        store.advance(BRANCH, base)
    assert store.head() == tip and on_disk(store) == "start\n"
    assert "No space left on device" in caplog.text
    assert store.repair() == []
    assert on_disk(store) == "start\none\n" and store.recorded() == tip


def test_a_repository_with_no_record_falls_back_on_the_commit_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An app from before Cliquet kept the record: one repair by the commit before HEAD, and
    the record is kept as soon as nothing is dirty."""
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}))
    base = store.head()
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(base, {"log.txt": b"one\n"}, message("one"), "test", NOW)
    # As a repository is after an upgrade: the write was cut off by the code before the record.
    store.drop(store.record_ref)
    assert store.recorded() is None and store.dirty() == ["log.txt"]
    assert store.repair() == []
    assert on_disk(store) == "one\n"
    assert store.recorded() == store.head()


def test_a_record_of_a_commit_that_is_gone_counts_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}))
    base = store.head()
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(base, {"log.txt": b"one\n"}, message("one"), "test", NOW)
    gone = store.git_dir / store.record_ref
    # A ref git itself refuses to point at nothing: written by hand, as a lost commit leaves it.
    gone.write_text("1" * 40 + "\n")
    assert store.recorded() is None
    # Nothing that names no commit stops a repair: the commit before HEAD stands in for it.
    assert store.repair() == []
    assert on_disk(store) == "one\n"
    assert store.recorded() == store.head()


@pytest.mark.parametrize("revision", ["HEAD:data/log.txt", "HEAD:data"])
def test_what_git_lost_is_never_read_as_absent(store: GitStore, revision: str) -> None:
    """git says the same of a file a commit doesn't have as of one whose content, or whose
    folder, it can't read: only the first is left out."""
    head = store.head()
    assert store.read(head, ("log.txt", "gone.txt")) == {"log.txt": b"start\n"}
    lose(store, revision)
    with pytest.raises(GitFailed):
        store.read(head, ("log.txt", "gone.txt"))


def test_a_repair_keeps_the_file_on_disk_of_a_content_git_lost(
    store: GitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A power cut right after HEAD moved can lose the new content, with the one before still
    on disk: the only copy left."""
    with cut_off(monkeypatch), pytest.raises(KeyboardInterrupt):
        store.commit(store.head(), {"log.txt": b"start\none\n"}, message("one"), "test", NOW)
    lose(store, "HEAD:data/log.txt")
    with pytest.raises(GitFailed, match=r"git can't read data/log\.txt at "):
        store.repair()
    assert on_disk(store) == "start\n"


def test_every_object_and_ref_a_write_makes_is_flushed(
    store: GitStore, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """So a power cut can't leave a ref at a commit whose files or folders are lost."""
    head = store.head()
    assert head is not None
    before = objects(store)["count"]
    trace = tmp_path_factory.mktemp("trace") / "events"
    monkeypatch.setenv("GIT_TRACE2_EVENT", str(trace))
    store.branch(BRANCH, head)
    files: dict[str, bytes | None] = {"a.txt": b"one\n", "sub/b.txt": b"two\n"}
    commit = store.commit(head, files, message("two files"), "test", NOW)
    assert store.move(BRANCH, commit, head)
    monkeypatch.delenv("GIT_TRACE2_EVENT")
    ran = flushes(trace)
    # Two contents, the folders `sub`, `data` and the repository's own, and the commit.
    assert objects(store)["count"] - before == 6
    assert sum(count for name, count in ran if name != "update-ref") == 6
    # The branch made, HEAD, the record of what the files on disk match, and the branch moved.
    assert sum(count for name, count in ran if name == "update-ref") == 4


@pytest.mark.parametrize("deleted", [False, True])
def test_a_commit_git_lost_is_never_no_history(store: GitStore, deleted: bool) -> None:
    """HEAD still names it, so what reads it fails, rather than finding no data."""
    lose(store, "HEAD", deleted=deleted)
    head = store.head()
    assert head is not None
    with pytest.raises(GitFailed):
        store.log()
    with pytest.raises(GitFailed):
        store.read_declared(head, ["*.txt"])


def test_a_broken_repository_is_never_one_with_no_commit(store: GitStore) -> None:
    assert store.head("refs/app/none") is None
    assert store.parent("HEAD") is None
    assert store.blob_at("HEAD", "data/none.txt") is None
    (store.git_dir / "config").write_text("[broken")
    with pytest.raises(GitFailed, match="git can't read HEAD: "):
        store.head()


def test_a_publish_reads_by_its_trailer_whatever_its_label(store: GitStore) -> None:
    # An app's own action named publish, then a publish of Cliquet's, as the server writes it.
    own = store.commit(store.head(), {"log.txt": b"one\n"}, message("publish"), "test", NOW)
    trailers = "App-Action: publish\nApp-Caller: test\nApp-Version: 0123456789abcdef\n"
    published = store.commit(own, {"log.txt": b"two\n"}, f"Publish\n\n{trailers}", "test", NOW)

    newest, older = store.log(limit=2)

    assert (newest.commit, newest.action, newest.version) == (
        published,
        "app_publish",
        "0123456789abcdef",
    )
    assert (older.commit, older.action, older.version) == (own, "publish", None)
    assert store.entry(published) == newest


def test_a_change_made_under_claims_names_them(store: GitStore) -> None:
    claims = "c-0123456789abcdef, c-fedcba9876543210"
    trailers = f"App-Action: note\nApp-Caller: test\nApp-Claim: {claims}\n"
    claimed = store.commit(store.head(), {"log.txt": b"one\n"}, f"note\n\n{trailers}", "test", NOW)
    store.commit(claimed, {"log.txt": b"two\n"}, message("note"), "test", NOW)

    newest, older = store.log(limit=2)

    assert (older.commit, older.claim) == (claimed, claims)
    assert newest.claim is None


def test_a_change_names_each_effect_it_asked_for_and_each_it_freed(store: GitStore) -> None:
    told = effect_value("tell:d 7", "tell", {"decision": "d 7", "text": "Dear  Acme,\nyes"})
    other = effect_value("tell:d-8", "tell", {"decision": "d-8", "text": "é"})
    lines = f"App-Effect: {told}\nApp-Effect: {other}\nApp-Effect-Freed: {freed_value('tell:d-1')}"
    trailers = f"App-Action: note\nApp-Caller: test\n{lines}\n"
    asked = store.commit(store.head(), {"log.txt": b"one\n"}, f"note\n\n{trailers}", "test", NOW)
    store.commit(asked, {"log.txt": b"two\n"}, message("note"), "test", NOW)

    newest, older = store.log(limit=2)

    # Each on one line, its spaces and line breaks as they were, whatever git does to a value.
    assert older.effects == [
        {
            "key": "tell:d 7",
            "effect": "tell",
            "arguments": {"decision": "d 7", "text": "Dear  Acme,\nyes"},
        },
        {"key": "tell:d-8", "effect": "tell", "arguments": {"decision": "d-8", "text": "é"}},
    ]
    assert older.freed == ["tell:d-1"]
    assert (newest.effects, newest.freed) == (None, None)
    # A commit is found by the key it names, never by a longer one.
    assert [e.commit for e in store.log(grep=key_mention("tell:d 7"))] == [asked]
    assert store.log(grep=key_mention("tell:d")) == []
    assert [e.commit for e in store.log(grep=key_mention("tell:d-1"))] == [asked]


def test_history_from_before_the_rename_reads_as_it_did(store: GitStore) -> None:
    # Commits that Sundry wrote, before it was renamed Cliquet.
    old = (
        "sell\n\nSundry-Action: sell\nSundry-Caller: sam\nSundry-Role: staff\n"
        "Sundry-Request: r-1\nSundry-Remark: sold two\nSundry-Agent: Stock routine\n"
    )
    sold = store.commit(store.head(), {"log.txt": b"one\n"}, old, "sam", NOW)
    undo = f"revert\n\nSundry-Action: revert\nSundry-Caller: sam\nSundry-Reverts: {sold}\n"
    undone = store.commit(sold, {"log.txt": b"start\n"}, undo, "sam", NOW)
    publish = "Publish\n\nSundry-Action: publish\nSundry-Caller: sam\nSundry-Version: 0123\n"
    published = store.commit(undone, {"log.txt": b"two\n"}, publish, "sam", NOW)
    new = store.commit(published, {"log.txt": b"three\n"}, message("sell"), "test", NOW)

    entries = store.log(limit=4)

    assert [(e.commit, e.action) for e in entries] == [
        (new, "sell"),
        (published, "app_publish"),
        (undone, "app_revert"),
        (sold, "sell"),
    ]
    old_sale = entries[3]
    assert (old_sale.caller, old_sale.role, old_sale.request) == ("sam", "staff", "r-1")
    assert (old_sale.remark, old_sale.agent) == ("sold two", "Stock routine")
    assert entries[2].reverts == sold
    assert entries[1].version == "0123"
    assert [e.commit for e in store.log(caller="sam")] == [published, undone, sold]
    assert store.find_request("r-1", new) == old_sale


def test_the_log_lists_the_first_commit_s_files_whatever_git_s_config(
    store: GitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first commit of a published app is its first publish, which brought the data.
    for name, value in {"COUNT": "1", "KEY_0": "log.showRoot", "VALUE_0": "false"}.items():
        monkeypatch.setenv(f"GIT_CONFIG_{name}", value)

    (first,) = store.log()

    assert first.files == ["log.txt"]


def test_the_log_names_both_ends_of_a_moved_file(store: GitStore) -> None:
    base = store.commit(store.head(), {"open/x.md": b"one\n"}, message("open"), "test", NOW)
    moved: dict[str, bytes | None] = {"open/x.md": None, "closed/x.md": b"one\n"}
    commit = store.commit(base, moved, message("close"), "test", NOW)

    (newest,) = store.log(limit=1)

    assert newest.files == ["closed/x.md", "open/x.md"] == store.changed(base, commit)


def test_the_log_names_a_file_as_it_is_named(store: GitStore) -> None:
    """git quotes and escapes such names, unless it is told not to."""
    changes: dict[str, bytes | None] = {"dépenses/café.md": b"one\n", 'a "b".md': b"two\n"}
    store.commit(store.head(), changes, message("add"), "test", NOW)

    newest, first = store.log()

    assert newest.files == ['a "b".md', "dépenses/café.md"]
    assert first.files == ["log.txt"]


def test_the_log_reads_past_a_name_that_isn_t_text(store: GitStore) -> None:
    """Another tool may have committed one before the app was served."""
    blob = store._git("hash-object", "-w", "--stdin", input=b"one\n").strip()
    folder = store._git("mktree", input=f"100644 blob {blob}\t".encode() + b"caf\xe9.md\n").strip()
    tree = store._git("mktree", input=f"040000 tree {folder}\tdata\n".encode()).strip()
    base = store.head()
    assert base is not None
    commit = store._commit_tree(tree, [base], "By hand", "someone", NOW)

    assert [entry.files for entry in store.log(ref=commit)] == [
        ["caf\ufffd.md", "log.txt"],
        ["log.txt"],
    ]


def test_the_log_reads_what_holds_a_separator_of_its_own(store: GitStore) -> None:
    """Another tool may have written any character but NUL, which git refuses, in a subject, a
    trailer or a name."""
    odd = "a\x1eb\x1fc"
    text = f"By {odd}\n\nApp-Caller: pat {odd}\n"
    store.commit(store.head(), {f"{odd}.md": b"one\n", "log.txt": b"one\n"}, text, "pat", NOW)
    store.commit(store.head(), {"log.txt": b"two\n"}, message("two"), "test", NOW)

    after, by_hand, before = store.log()

    assert (after.action, after.files) == ("two", ["log.txt"])
    assert (by_hand.subject, by_hand.action, by_hand.caller) == (f"By {odd}", None, f"pat {odd}")
    assert by_hand.files == [f"{odd}.md", "log.txt"]
    assert before.files == ["log.txt"]


def test_the_commit_just_before_a_time(tmp_path: Path) -> None:
    """A commit dated in the second asked about counts as made since: its date has no finer
    part, so it may have been made after."""
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}, when=NOW))
    first = store.head()
    later = NOW + timedelta(seconds=5)
    # Dated to the second: 18:30:05, though made 0.9 s into it.
    second = store.commit(
        first, {"log.txt": b"two\n"}, message("two"), "test", later + timedelta(seconds=0.9)
    )
    assert first is not None
    assert store.at(NOW - timedelta(seconds=1), second) is None
    assert store.at(NOW, second) is None
    assert store.at(NOW + timedelta(seconds=0.5), second) is None
    assert store.at(NOW + timedelta(seconds=1), second) == first
    assert store.at(later, second) == first
    assert store.at(later + timedelta(seconds=0.5), second) == first
    assert store.at(later + timedelta(seconds=1), second) == second
    # The history asked about is the given commit's, not HEAD's.
    assert store.at(later + timedelta(seconds=1), first) == first


def test_the_commit_just_before_a_time_when_the_clock_went_back(tmp_path: Path) -> None:
    """The history is read in its own order: a commit that follows one dated later was made
    after it, whatever its own date says."""
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}, when=NOW))
    first = store.head()
    hour = timedelta(hours=1)
    late = store.commit(first, {"log.txt": b"late\n"}, message("late"), "test", NOW + 2 * hour)
    back = store.commit(late, {"log.txt": b"back\n"}, message("back"), "test", NOW + hour)
    # By its date alone, `back` would be the data at half past: it holds `late`, made since.
    assert store.at(NOW + 1.5 * hour, back) == first
    assert store.at(NOW + 0.5 * hour, back) == first
    assert store.at(NOW + 3 * hour, back) == back
    assert [entry.commit for entry in store.log(since=first, ref=back)] == [back, late]


def test_a_scratch_repository_s_ids_are_sha1_whatever_git_s_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GIT_DEFAULT_HASH", "sha256")
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}, when=NOW))
    head = store.head()
    assert head is not None and FULL_ID.fullmatch(head)


def test_a_git_hook_s_own_repository_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git tells the hooks of a linked worktree where its repository and its index are. A hook
    that runs an app's tests builds one repository per test, each its own."""
    for name in ("theirs", "scratch"):
        (tmp_path / name).mkdir()
    theirs = GitStore(scratch_repository(tmp_path / "theirs", {"log.txt": b"theirs\n"}))
    head = theirs.head()
    with monkeypatch.context() as hook:
        hook.setenv("GIT_DIR", str(theirs.git_dir))
        hook.setenv("GIT_INDEX_FILE", str(theirs.git_dir / "index"))
        store = GitStore(scratch_repository(tmp_path / "scratch", {"log.txt": b"start\n"}))
        commit = store.commit(store.head(), {"log.txt": b"one\n"}, message("one"), "test", NOW)
    assert store.git_dir == tmp_path / "scratch/.git"
    assert [entry.subject for entry in store.log()] == ["one", "given"]
    assert store.head() == commit and store.dirty() == []
    assert theirs.head() == head and theirs.dirty() == []


def test_the_first_parents_read_are_kept_and_grow(tmp_path: Path) -> None:
    """What `at` reads is kept: a later head reads only what came after, and a branch off an
    older commit, as a transaction's, reads only its own commits, the same as from scratch."""
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}, when=NOW))
    first = store.head()
    assert first is not None

    def fresh(ref: str) -> tuple[tuple[str, int], ...]:
        return GitStore(store.data_dir)._first_parents(ref)

    assert store._first_parents(first) == fresh(first)
    second = store.commit(first, {"log.txt": b"two\n"}, message("two"), "test", NOW)
    third = store.commit(second, {"log.txt": b"three\n"}, message("three"), "test", NOW)
    assert [c for c, _ in store._first_parents(third)] == [first, second, third]
    # A read in a transaction from the live head reads only its own commits.
    store.branch(BRANCH, third)
    call = store.commit(third, {"log.txt": b"call\n"}, message("call"), "test", NOW, ref=BRANCH)
    assert store._first_parents(call) == fresh(call)
    # Kept, it is one commit of the live history, its call the merge's second parent, and
    # the live history is what is kept again: later reads don't start over from `third`.
    merged = store.merge(third, call, "Commit transaction\n", "test", NOW)
    store.advance(merged, third)
    assert [c for c, _ in store._first_parents(merged)] == [first, second, third, merged]
    assert store._first_parents(merged) == fresh(merged)
    assert store._chain[0][-1][0] == merged
    later = store.commit(merged, {"log.txt": b"later\n"}, message("later"), "test", NOW)
    assert store._first_parents(later) == fresh(later)
    assert store._chain[0][-1][0] == later
    assert store._first_parents(second) == fresh(second)


def test_the_log_lists_a_kept_transaction_s_calls_not_its_merge(tmp_path: Path) -> None:
    """Each call stays its own change, children first, even when they cancel out or the
    clock went back; the merge that kept them changed nothing of its own."""
    hour = timedelta(hours=1)
    store = GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}, when=NOW + 2 * hour))
    base = store.head()
    assert base is not None
    store.branch(BRANCH, base)
    one = store.commit(base, {"log.txt": b"one\n"}, message("one"), "test", NOW + hour, BRANCH)
    back = store.commit(one, {"log.txt": b"start\n"}, message("back"), "test", NOW, BRANCH)
    kept = NOW + 3 * hour
    merged = store.merge(base, back, "Commit transaction\n", "test", kept)
    store.advance(merged, base)
    assert [entry.commit for entry in store.log()] == [back, one, base]
    assert [entry.commit for entry in store.log(since=base)] == [back, one]
    assert store.entry(merged) is None
    assert store.at(kept, merged) == base
    assert store.at(kept + timedelta(seconds=1), merged) == merged


def test_a_write_packs_once_enough_loose_objects_pile_up(
    store: GitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Enough loose objects, and the write after them packs the repository on a thread of its
    own: history, a read and the log answer the same afterwards."""
    monkeypatch.setattr("cliquet.store.PACK_AT", 0)
    start = store.head()
    assert start is not None
    before_read = store.read(start, ("log.txt",))
    base = start
    for line in range(3):
        content = f"start\n{line}\n".encode()
        base = store.commit(base, {"log.txt": content}, message(f"line {line}"), "test", NOW)
        wait_for_pack(store)
        counted = objects(store)
        assert (counted["count"], counted["packs"]) == (0, 1)
    assert store.read(start, ("log.txt",)) == before_read
    assert [entry.subject for entry in store.log(limit=4)] == [
        "line 2",
        "line 1",
        "line 0",
        "given",
    ]
    assert on_disk(store) == "start\n2\n"
    assert store.dirty() == []


def test_what_a_pack_leaves_loose_doesn_t_bring_the_next_one(
    store: GitStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """git before 2.41, as one told not to write cruft packs, keeps for two weeks the loose
    objects no ref names, such as a dropped transaction's: only new ones count."""
    store._git("config", "gc.cruftPacks", "false")
    branch_of(store, ["one", "two", "three", "four", "five"])
    store.drop(BRANCH)
    monkeypatch.setattr("cliquet.store.PACK_AT", 10)
    real, ran = GitStore.pack, 0

    def counted(self: GitStore) -> bool:
        nonlocal ran
        ran += 1
        return real(self)

    monkeypatch.setattr(GitStore, "pack", counted)
    packs = []
    for line in range(4):
        content = f"start\n{line}\n".encode()
        store.commit(store.head(), {"log.txt": content}, message(f"line {line}"), "test", NOW)
        wait_for_pack(store)
        packs.append(ran)
    # Each write makes 4 objects: the third after a pack brings the 12th.
    assert packs == [1, 1, 1, 2]
    assert objects(store)["count"] == 20


def test_a_pack_keeps_a_commit_no_ref_names_yet(store: GitStore) -> None:
    """A commit built with plumbing, as a write builds one before it moves HEAD, survives the
    pack: git's two-week prune grace holds it until the ref that names it moves."""
    building = built_not_referenced(store, b"built\n")
    assert store.head() != building
    store.pack()
    assert store.read(building, ("log.txt",)) == {"log.txt": b"built\n"}


def test_a_failed_pack_logs_and_leaves_the_write_that_landed(
    store: GitStore, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A pack that fails is no part of the write that already landed: it logs one warning
    with git's own text, and the write reads as it did."""
    monkeypatch.setattr("cliquet.store.PACK_AT", 0)
    caplog.set_level(logging.WARNING, logger="cliquet.store")
    real = GitStore._run

    def failing(
        self: GitStore,
        *args: str,
        cwd: Path | None = None,
        input: bytes | None = None,
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        if "gc" in args:
            return subprocess.CompletedProcess(["git", *args], 1, b"", b"fatal: cannot pack")
        return real(self, *args, cwd=cwd, input=input, env=env)

    monkeypatch.setattr(GitStore, "_run", failing)
    commit = store.commit(store.head(), {"log.txt": b"one\n"}, message("one"), "test", NOW)
    wait_for_pack(store)
    assert store.head() == commit
    assert on_disk(store) == "one\n"
    assert store.dirty() == []
    assert store.read(commit, ("log.txt",)) == {"log.txt": b"one\n"}
    logged = [record for record in caplog.records if record.name == "cliquet.store"]
    assert [record.levelno for record in logged] == [logging.WARNING]
    assert "fatal: cannot pack" in logged[0].getMessage()


def test_what_an_app_declares_is_read_from_the_tree_of_each_commit(tmp_path: Path) -> None:
    files = {"ledger.beancount": b"open\n", "2026/01.beancount": b"jan\n", "notes.txt": b"x\n"}
    store = GitStore(scratch_repository(tmp_path, files))
    first = store.head()
    second = store.commit(first, {"2026/02.beancount": b"feb\n"}, message("add"), "test", NOW)
    declared = ["notes.txt", "**/*.beancount"]
    assert store.read_declared(first, declared) == files
    assert store.read_declared(second, declared) == {**files, "2026/02.beancount": b"feb\n"}
    # A name the pattern matches too is read once, and a missing name is left out.
    assert store.read_declared(first, ["2026/*.beancount", "2026/01.beancount", "gone.csv"]) == {
        "2026/01.beancount": b"jan\n"
    }
    # Plain names are read as `read` reads them, and nothing at no commit.
    assert store.read_declared(first, ["notes.txt"]) == store.read(first, ("notes.txt",))
    assert store.read_declared(None, declared) == {}


@pytest.mark.parametrize("again", [False, True])
def test_a_write_that_waited_while_the_repository_moved_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: bool
) -> None:
    folder, elsewhere = tmp_path / "app", tmp_path / "moved"
    folder.mkdir()
    store = GitStore(scratch_repository(folder, {"log.txt": b"start\n"}))
    real = fcntl.flock

    def flock(handle: int, operation: int) -> None:
        """Take the lock once the repository moved, and maybe another came where it was."""
        folder.rename(elsewhere)
        if again:
            store.git_dir.mkdir(parents=True)
            (store.git_dir / "app.lock").touch()
        real(handle, operation)

    with monkeypatch.context() as patched:
        patched.setattr(fcntl, "flock", flock)
        with pytest.raises(Gone, match="moved to another address"), store.write_lock():
            pytest.fail("the lock of a repository that moved was held")
    assert folder.exists() == again
    if not again:
        # So is one that comes after, which makes no folder either.
        with pytest.raises(Gone, match="moved to another address"), store.write_lock():
            pytest.fail("the lock of a repository that moved was held")
        assert not folder.exists()
    with GitStore(elsewhere / "data").write_lock():
        pass


def test_a_store_never_makes_the_folder_its_data_is_in(tmp_path: Path) -> None:
    scratch_repository(tmp_path, {})
    with pytest.raises(Gone, match="moved to another address"):
        GitStore(tmp_path / "gone" / "data")
    with pytest.raises(Gone, match="moved to another address"):
        GitStore(tmp_path / "gone", make=False)
    assert not (tmp_path / "gone").exists()
    # The data's own folder is, as git keeps none that is empty.
    assert GitStore(tmp_path / "fresh").data_dir.is_dir()
