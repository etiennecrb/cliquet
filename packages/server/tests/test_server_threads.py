"""What the server's threads share: a lock for each key."""

import threading
from concurrent.futures import ThreadPoolExecutor

from cliquet_server.threads import KeyedLocks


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
