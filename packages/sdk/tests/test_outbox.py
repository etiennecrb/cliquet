"""The outbox alone: each effect's state, settled from the trailers of the history when a
write was cut off before it wrote one."""

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cliquet import effects as fx
from cliquet.store import GitStore, effect_value, freed_value, scratch_repository

NOW = datetime(2026, 11, 10, 7, 0, tzinfo=ZoneInfo("Europe/Paris"))
TOLD = {"decision": "d-7", "draft": "m-12"}


@pytest.fixture
def store(tmp_path: Path) -> GitStore:
    return GitStore(scratch_repository(tmp_path, {"log.txt": b"start\n"}))


def commit(store: GitStore, line: str, *trailers: str) -> str:
    """Commit a line of data, with these trailers, as a kept change does."""
    head = store.head()
    text = (store.data_dir / "log.txt").read_text() + line + "\n"
    lines = "\n".join(["App-Action: tell_customer", "App-Caller: robin", *trailers])
    made = store.commit(head, {"log.txt": text.encode()}, f"{line}\n\n{lines}\n", "robin", NOW)
    return made


def asked(key: str, arguments: dict[str, str] = TOLD) -> str:
    return f"App-Effect: {effect_value(key, 'tell_customer', arguments)}"


def freed(key: str) -> str:
    return f"App-Effect-Freed: {freed_value(key)}"


def test_an_effect_whose_state_is_missing_is_settled_as_waiting(store: GitStore) -> None:
    made = commit(store, "told", asked("tell_customer:d-7"))
    outbox = fx.Outbox(store.git_dir)
    assert outbox.load("tell_customer:d-7") is None

    outbox.settle(store)

    state = outbox.load("tell_customer:d-7")
    assert state is not None
    assert (state.status, state.commit, state.arguments) == (fx.WAITING, made, TOLD)
    assert state.asked == NOW.isoformat()
    # Settling again writes nothing new.
    path = outbox.path("tell_customer:d-7")
    assert path is not None
    before = path.read_bytes()
    outbox.settle(store)
    assert path.read_bytes() == before


def test_a_kept_state_is_left_as_it_is(store: GitStore) -> None:
    made = commit(store, "told", asked("tell_customer:d-7"))
    outbox = fx.Outbox(store.git_dir)
    state = fx.asked_state("tell_customer:d-7", "tell_customer", TOLD, made, NOW)
    state.set(fx.DONE, NOW + timedelta(minutes=2), result={"message_id": "m-91"})
    outbox.save(state)
    outbox.settle(store)
    assert outbox.load("tell_customer:d-7") == state


def test_a_freed_key_is_freed_and_asked_again_is_waiting(store: GitStore) -> None:
    first = commit(store, "told", asked("tell_customer:d-7"), asked("tell_customer:d-8"))
    outbox = fx.Outbox(store.git_dir)
    outbox.settle(store)
    commit(store, "undone", freed("tell_customer:d-7"))
    outbox.settle(store)
    state = outbox.load("tell_customer:d-7")
    assert state is not None and (state.status, state.commit) == (fx.FREED, first)
    assert outbox.asked(store, "tell_customer:d-7") is None
    other = outbox.asked(store, "tell_customer:d-8")
    assert other is not None and other.status == fx.WAITING
    # Asked again, then cut off before its state was written: the freed state is older.
    again = commit(store, "told again", asked("tell_customer:d-7", {"decision": "d-7"}))
    state = outbox.asked(store, "tell_customer:d-7")
    assert state is not None
    assert (state.status, state.commit, state.arguments) == (fx.WAITING, again, {"decision": "d-7"})


def test_a_key_never_asked_is_not_asked_and_writes_nothing(store: GitStore) -> None:
    commit(store, "told", asked("tell_customer:d-7"))
    outbox = fx.Outbox(store.git_dir)
    assert outbox.asked(store, "tell_customer:d-70") is None
    assert outbox.asked(store, "tell_customer:d") is None
    assert not outbox.folder.exists()
    # Found by its own key, lazily, with no settle first.
    state = outbox.asked(store, "tell_customer:d-7")
    assert state is not None and state.status == fx.WAITING
    assert [one.key for one in outbox.every()] == ["tell_customer:d-7"]


def test_ambiguous_is_computed_from_the_claim(store: GitStore) -> None:
    state = fx.asked_state("tell_customer:d-7", "tell_customer", TOLD, "0" * 40, NOW)
    state.set(fx.CLAIMED, NOW, claim="c-0123456789abcdef")
    live = {"c-0123456789abcdef"}

    def holds(claim: str, key: str, now: datetime) -> bool:
        return claim in live

    assert fx.status(state, holds, NOW) == fx.CLAIMED
    live.clear()
    assert fx.status(state, holds, NOW) == fx.AMBIGUOUS
    state.set(fx.FAILED, NOW, reason="mailbox full")
    assert fx.status(state, holds, NOW) == fx.FAILED
