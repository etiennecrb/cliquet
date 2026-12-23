"""An app published again, or deleted, while it still has calls under way: the code of the version
before changes nothing any more."""

import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import unexpected
from inbox_app import Desk, desk_at
from test_runtime import LOG_APP, NOW, OWNER, READER, branches, data, git, make_app
from test_runtime_programs import execute

from cliquet.mcp_server import AppServer
from cliquet.runtime import EVERYONE, Committed, Executed, Replaced, Runtime

TOLD = (
    "Not done: the app was published again before this could be done. Nothing was changed. "
    "Try again in a minute."
)
NEXT_APP = LOG_APP.replace("All lines.", "Every line.")


def live(rt: Runtime) -> Runtime:
    """The app of `rt` as a server runs it: it says which commit the code it runs is of."""
    return Runtime(
        rt.store.root,
        engine=rt.engine,
        clock=lambda: NOW,
        owner=EVERYONE,
        code_at=rt.store.head(),
    )


@pytest.fixture
def rt(tmp_path: Path) -> Runtime:
    return live(make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}))


def publish(rt: Runtime, **files: str) -> str:
    """Commit files of the app as a publish does, by name without its suffix, and the commit."""
    for name, content in files.items():
        (rt.store.root / {"app": "app.py", "log": "data/log.txt"}.get(name, name)).write_text(
            content
        )
    git(rt.store.root, "add", "-A")
    git(rt.store.root, "commit", "-q", "-m", "Publish")
    head = rt.store.head()
    assert head is not None
    return head


def test_a_call_of_the_version_before_changes_nothing(rt: Runtime) -> None:
    kept = rt.call(OWNER, "append", {"line": "one"}, "r-1")
    assert isinstance(kept, Committed)
    head = publish(rt, app=NEXT_APP, log="migrated\n")

    with pytest.raises(Replaced):
        rt.call(OWNER, "append", {"line": "two"})
    with pytest.raises(Replaced):
        rt.revert(OWNER, kept.commit or "")
    answer = AppServer(rt, OWNER).call("append", {"line": "two"})
    assert answer.is_error
    assert [part.text for part in answer.content if part.type == "text"] == [TOLD]

    assert (rt.store.head(), data(rt)) == (head, "migrated\n")
    # A call kept before the publish is still answered: it isn't made again.
    again = rt.call(OWNER, "append", {"line": "one"}, "r-1")
    assert again == Committed(kept.commit, ["log.txt"], replayed=True)
    # Reads take no lock, and build on nothing.
    assert rt.query_json(READER, "lines", {}) == ["migrated"]


def test_a_program_under_way_at_a_publish_keeps_nothing(rt: Runtime) -> None:
    runs = []

    def main(app: Any, cliquet: Any) -> None:
        runs.append(app.lines())
        app.append(line="one")
        if len(runs) == 1:
            publish(rt, app=NEXT_APP, log="migrated\n")

    # Its data moved, so it would run again, on the data of a version whose code isn't its own.
    with pytest.raises(Replaced):
        execute(rt, main)
    assert runs == [["start"]]
    assert data(rt) == "migrated\n"
    assert git(rt.store.root, "for-each-ref", "refs/app/programs/") == ""

    # One that changes nothing reads on.
    def read(app: Any, cliquet: Any) -> Any:
        return app.lines()

    answer = execute(rt, read, read_only=True)
    assert isinstance(answer, Executed)
    assert answer.value == ["migrated"]


def test_a_transaction_of_the_version_before_is_not_begun(rt: Runtime) -> None:
    begun = rt.begin(OWNER)
    rt.call(OWNER, "append", {"line": "one"}, transaction=begun)
    head = publish(rt, app=NEXT_APP)
    # One begun before the publish keeps nothing, as for any change made since.
    outcome = rt.commit_transaction(OWNER, begun)
    assert not isinstance(outcome, Committed)
    with pytest.raises(Replaced):
        rt.begin(OWNER)
    assert (rt.store.head(), branches(rt)) == (head, [])


def test_a_publish_of_the_same_code_stops_no_call(rt: Runtime) -> None:
    publish(rt, **{"instructions.md": "Append a line a day.\n"})
    assert isinstance(rt.call(OWNER, "append", {"line": "one"}), Committed)
    assert data(rt) == "start\none\n"


def test_a_change_says_which_code_made_it(rt: Runtime) -> None:
    """A version may start while the next one goes live: the files on the disk are then the
    next one's, and never tell what runs."""
    before = rt.store.head()
    code = git(rt.store.root, "rev-parse", "HEAD:app.py").strip()
    publish(rt, app=NEXT_APP)
    late = Runtime(rt.store.root, engine=rt.engine, clock=lambda: NOW, code_at=before)
    with pytest.raises(Replaced):
        late.call(OWNER, "append", {"line": "one"})
    publish(rt, app=LOG_APP)
    late.call(OWNER, "append", {"line": "one"})
    assert f"App-Code: {code}" in git(rt.store.root, "log", "-1", "--format=%B").splitlines()


def test_a_call_of_an_app_deleted_meanwhile_says_so(rt: Runtime, caplog: Any) -> None:
    server = AppServer(rt, OWNER)
    real = rt.engine.run_action

    def deleted(*args: Any, **kwargs: Any) -> Any:
        shutil.rmtree(rt.store.root)
        return real(*args, **kwargs)

    rt.engine.run_action = deleted  # ty: ignore[invalid-assignment]
    # The call under way, then one that was waiting for it, and a read.
    for name, arguments in (
        ("append", {"line": "one"}),
        ("append", {"line": "two"}),
        ("lines", {}),
    ):
        answer = server.call(name, arguments)
        assert answer.is_error
        assert [part.text for part in answer.content if part.type == "text"] == [
            "Not done: the app was moved to another address or deleted meanwhile, so this call "
            "changed nothing. List your apps to find it."
        ]
    assert unexpected(caplog) == []


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def test_an_item_its_handler_can_no_longer_apply_is_not_added(desk: Desk) -> None:
    """Sent again, it is applied by the new version's handler."""
    desk.rt = live(desk.rt)
    app = desk.rt.app_file.read_text()
    publish(desk.rt, app=app + "\n# The next version.\n")
    with pytest.raises(Replaced):
        desk.add("status", "4471", fields={"status": "solved"})
    assert desk.rt.inbox.find("status", "helpdesk", "4471") is None
    # An agent applies an item of a kind with no handler, by the version it then calls.
    assert desk.add()["new"] is True
