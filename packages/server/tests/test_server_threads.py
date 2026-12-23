"""What the server's threads share: a lock for each key, and a thread for what is done every so
often."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from cliquet_server.threads import KeyedLocks, Repeated

from .server_helpers import one_unexpected, unexpected


def test_every_thread_gets_the_same_lock_for_a_key() -> None:
    locks: KeyedLocks[str, threading.Lock] = KeyedLocks(threading.Lock)
    with ThreadPoolExecutor(8) as threads:
        got = list(threads.map(lambda _: locks["shop"], range(200)))
    assert set(got) == {locks["shop"]}


def test_each_key_has_a_lock_of_its_own() -> None:
    locks: KeyedLocks[str, threading.Lock] = KeyedLocks(threading.Lock)
    with locks["shop"]:
        assert locks["shop"].locked()
        assert not locks["till"].locked()


def test_a_turn_that_fails_is_logged_and_the_next_is_taken(
    caplog: pytest.LogCaptureFixture,
) -> None:
    turns: list[int] = []
    third = threading.Event()

    def turn() -> None:
        turns.append(len(turns))
        if len(turns) == 1:
            raise ValueError("the drawer is stuck")
        if len(turns) == 3:
            third.set()

    tidied = Repeated("tidy", turn, every=0.001, failed="unexpected: nothing was tidied")
    tidied.start()
    assert third.wait(timeout=30)
    tidied.close()
    assert not tidied.is_alive()
    assert one_unexpected(caplog, ValueError).getMessage() == "unexpected: nothing was tidied"


def test_the_first_turn_comes_right_after_what_runs_first(
    caplog: pytest.LogCaptureFixture,
) -> None:
    done: list[str] = []
    turned = threading.Event()

    def first() -> None:
        done.append("first")
        raise ValueError("the key is lost")

    def turn() -> None:
        done.append("turn")
        turned.set()

    # The turn after it is an hour away.
    tidied = Repeated(
        "tidy", turn, every=3600, failed="unexpected: nothing was tidied", first=first
    )
    tidied.start()
    assert turned.wait(timeout=30)
    tidied.close()
    assert not tidied.is_alive() and done == ["first", "turn"]
    assert one_unexpected(caplog, ValueError).getMessage() == "unexpected: nothing was tidied"


def test_a_turn_that_a_close_cuts_off_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    began = threading.Event()

    def turn() -> None:
        began.set()
        assert tidied._closing.wait(timeout=30)
        raise RuntimeError("Cannot send a request, as the client has been closed.")

    tidied = Repeated("tidy", turn, every=0.001, failed="unexpected: nothing was tidied")
    tidied.start()
    assert began.wait(timeout=30)
    tidied.close()
    assert not tidied.is_alive()
    assert unexpected(caplog) == []


def test_one_that_never_started_closes_too() -> None:
    Repeated("tidy", lambda: None, every=1, failed="unexpected: nothing was tidied").close()
