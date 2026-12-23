"""An app that moves to another address the instant the lock that kept a change is let go: the
answer still says that the change was kept, so nobody makes it twice."""

from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from effects_app import RUN_A, Office, office_at
from test_runtime import git

from cliquet import effects as fx
from cliquet import programs
from cliquet.mcp_server import AppServer
from cliquet.runtime import GONE_RUN, Committed, Executed, NotKept
from cliquet.store import GitStore

ARGUMENTS = {"decision": "d-7", "draft": "m-12"}


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def moves_once(office: Office, monkeypatch: pytest.MonkeyPatch, kept: Callable[[], object]) -> Path:
    """Have the app go elsewhere, as a move that waited for its write lock does, as soon as the
    lock under which `kept` changed is let go: where it goes."""
    here = office.rt.store.root
    there = here.with_name("moved")
    before = kept()
    real = GitStore.write_lock

    @contextmanager
    def write_lock(self: GitStore) -> Generator[None]:
        with real(self):
            yield
            changed = not there.exists() and kept() != before
        if changed:
            here.rename(there)

    monkeypatch.setattr(GitStore, "write_lock", write_lock)
    return there


def tell(app: Any) -> None:
    app.tell_customer(**ARGUMENTS)


def tell_again_then_withdraw(app: Any) -> None:
    app.tell_customer(**ARGUMENTS)
    app.withdraw(decision="d-9")


def told(office: Office) -> None:
    office.tell()


CHANGES: dict[str, tuple[Callable[[Office], object], Callable[[Office], Any]]] = {
    "a program": (lambda _: None, lambda office: office.execute(tell)),
    "a program answered an effect asked before": (
        told,
        lambda office: office.execute(tell_again_then_withdraw),
    ),
    "an action": (lambda _: None, lambda office: office.rt.call(RUN_A, "tell_customer", ARGUMENTS)),
    "an action that completes": (
        told,
        lambda office: office.rt.call(RUN_A, "withdraw", {"decision": "d-7"}),
    ),
    "an undo": (
        lambda office: office.rt.call(RUN_A, "tell_customer", ARGUMENTS),
        lambda office: office.rt.revert(RUN_A, office.rt.store.head() or ""),
    ),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_change_kept_as_the_app_moves_is_answered_so(
    office: Office, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    prepare, make = CHANGES[change]
    prepare(office)
    there = moves_once(office, monkeypatch, office.rt.store.head)
    done = make(office)
    assert isinstance(done, Executed | Committed), done
    assert done.commit == git(there, "rev-parse", "HEAD").strip()
    assert not office.folder.exists()


def test_an_assistant_s_change_kept_as_the_app_moves_is_answered_so(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = AppServer(office.rt, RUN_A)
    there = moves_once(office, monkeypatch, office.rt.store.head)
    answer = server.call("tell_customer", ARGUMENTS)
    assert not answer.is_error, answer.content
    assert there.exists()
    # The next one finds no app, and is told where to look.
    again = server.call("tell_customer", ARGUMENTS)
    assert again.is_error
    assert [part.text for part in again.content if part.type == "text"] == [
        "Not done: the app was moved to another address or deleted meanwhile, so this call "
        "changed nothing. List your apps to find it."
    ]
    assert not office.folder.exists()


def test_a_transaction_committed_as_the_app_moves_is_answered_so(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    transaction = office.rt.begin(RUN_A)
    office.tell(transaction=transaction)
    there = moves_once(office, monkeypatch, office.rt.store.head)
    done = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(done, Committed)
    assert done.commit == git(there, "rev-parse", "HEAD").strip()


def test_a_program_that_reported_as_the_app_moves_is_told_what_stays(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    claim = office.claimed()

    def reports(app: Any, cliquet: Any) -> None:
        cliquet.effect_done(claim=claim)

    def status() -> object:
        return office.state().status if office.folder.exists() else None

    assert status() == fx.CLAIMED
    moves_once(office, monkeypatch, status)
    done = office.execute(reports)
    assert isinstance(done, NotKept) and done.failed == GONE_RUN
    said = programs.not_kept(done)
    assert "The app was moved to another address or deleted while the program ran." in said
    assert "took effect as it ran, and stays" in said and "before you send it again" in said
