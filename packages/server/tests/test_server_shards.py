"""Owners who share a Fly Sprite: how each is assigned to one, how a change of the setting
brings them in line, how one is removed, and how a Sprite is set up again once it is idle."""

import logging
import threading
from datetime import timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy.exc import OperationalError

import cliquet
from cliquet.scaffold import sdk_code_hash
from cliquet_server.accounts import Accounts
from cliquet_server.apps import Apps
from cliquet_server.db import Database, Shard
from cliquet_server.executor import SandboxAway, SandboxError, SandboxFault, WrongShard
from cliquet_server.executor.sprites import COLD_AFTER, REBUILDING
from cliquet_server.limiter import Once
from cliquet_server.sandbox_time import SandboxTime
from cliquet_server.settings import Settings

from .server_helpers import (
    SDK,
    SPRITES_NOW,
    FakeSandboxes,
    FakeSprites,
    checked,
    host,
    one_unexpected,
    own_sprite,
    sent,
    sprite_url,
    sprites_executor,
    unexpected,
    wait_until,
)

NOW = SPRITES_NOW
SHARD = r"cliquet-shard-[0-9a-f]{34}"
# Every Sprite's sandbox is faked: no test here reaches a Sprite.
pytestmark = pytest.mark.usefixtures("sandboxes")


def shared_sprite(database: Database, name: str, *owners: str) -> Shard:
    """A Sprite made for several owners, set up, with these assigned to it."""
    for owner in owners:
        shard = database.assign_shard(owner, name, f"token-{name}", shared_by=len(owners) + 1)
    made = database.shard_set_up(shard.id, sprite_url(name), sdk_code_hash(SDK), NOW)
    assert made is not None and made.logins == owners
    return made


def shard_of(database: Database, owner: str) -> Shard:
    shard = database.shard(owner)
    assert shard is not None
    return shard


def test_owners_share_a_sprite_until_it_is_full(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    ann, bob = executor.sandbox("ann"), executor.sandbox("bob")
    # Two owners, one Sprite, made and set up once.
    first = shard_of(database, "ann")
    assert api.made() == [first.name] and first.logins == ("ann", "bob")
    assert first.shared and first.ready_at == NOW
    # Each has a client of their own, which names them by their ID, at the same Sprite.
    assert ann is not bob and host(ann) == host(bob) == f"{first.name}.sprites.example"
    for login, client in (("ann", ann), ("bob", bob)):
        headers = sent(client)
        assert headers["x-sandbox-owner-id"] == str(first.owner_id(login))
        assert headers["x-sandbox-shard"] == first.name
        assert headers["x-sandbox-token"] == first.token
    assert sent(ann)["x-sandbox-owner-id"] != sent(bob)["x-sandbox-owner-id"]
    # One more than the setting allows makes a second Sprite, which the next owner joins.
    cyd, dee = executor.sandbox("cyd"), executor.sandbox("dee")
    second = shard_of(database, "cyd")
    assert api.made() == [first.name, second.name] and second.logins == ("cyd", "dee")
    assert host(cyd) == host(dee) != host(ann)
    # Asked again, everyone keeps their client and their Sprite.
    assert executor.sandbox("ann") is ann and executor.sandbox("dee") is dee
    assert len(api.made()) == 2
    executor.close()


def test_a_shared_sprite_has_a_name_no_owner_s_own_can_have(database: Database) -> None:
    import re

    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sandbox("ann")
    name = shard_of(database, "ann").name
    assert re.fullmatch(SHARD, name)
    # Its setup is told that name as its shard, as an owner's own Sprite is told its own.
    setup = next(command for kind, command in api.calls if kind == "exec" and "sudo" in command)
    assert setup[-1] == name
    # Another database, or this one later, picks another name.
    other = sprites_executor(FakeSprites(), database, owners_per_sprite=2)
    for owner in ("bob", "cyd"):
        other.sandbox(owner)
    assert shard_of(database, "cyd").name not in (name, "cliquet-cyd")
    executor.close()
    other.close()


def test_owners_asked_for_at_once_make_one_sprite(database: Database) -> None:
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=4)
    owners = ["ann", "bob", "cyd", "dee"]
    for owner in owners:
        database.create_app(owner, "notes", NOW)
    threads = [threading.Thread(target=executor.sandbox, args=(owner,)) for owner in owners]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert len(api.made()) == 1
    assert sorted(shard_of(database, "ann").logins) == owners
    executor.close()


def test_owners_who_wait_for_a_setup_that_fails_are_told_and_try_nothing(
    database: Database,
) -> None:
    api = FakeSprites()
    api.setup_code, api.setup_output = 1, "it went boom"
    started, go_on = threading.Event(), threading.Event()
    real = api.create

    def create(name: str) -> dict[str, Any]:
        started.set()
        assert go_on.wait(timeout=30)
        return real(name)

    api.create = create  # type: ignore[method-assign]
    executor = sprites_executor(api, database, owners_per_sprite=4)
    said: dict[str, str] = {}
    # Each owner's call, as it comes to wait for the Sprite.
    waiting: list[str] = []
    lock_of = executor._sprite_lock

    def sprite_lock(name: str) -> Any:
        waiting.append(threading.current_thread().name)
        return lock_of(name)

    executor._sprite_lock = sprite_lock  # type: ignore[method-assign]
    raised: dict[str, SandboxError] = {}

    def ask(owner: str) -> None:
        try:
            executor.sandbox(owner)
        except SandboxError as error:
            said[owner] = str(error)
            raised[owner] = error

    first = threading.Thread(target=ask, args=("ann",), name="ann")
    first.start()
    assert started.wait(timeout=30)
    # Three more owners are assigned to the Sprite that is being set up, and wait for it.
    others = [
        threading.Thread(target=ask, args=(owner,), name=owner) for owner in ("bob", "cyd", "dee")
    ]
    for thread in others:
        thread.start()
    wait_until(lambda: sorted(waiting) == ["ann", "bob", "cyd", "dee"], "the others never asked")
    assert len(shard_of(database, "ann").owners) == 4
    go_on.set()
    for thread in [first, *others]:
        thread.join(timeout=30)
    # One setup was tried, and everyone who waited for it reads why it failed.
    assert len(api.made()) == 1
    assert set(said) == {"ann", "bob", "cyd", "dee"}
    assert all(text == "setting up the sandbox failed: it went boom" for text in said.values())
    # In Cliquet's words, as the failure of a setup they didn't make, which the log has whole.
    for owner in ("bob", "cyd", "dee"):
        assert type(raised[owner]) is SandboxFault and raised[owner].__cause__ is raised["ann"]
    # The next call tries again.
    api.setup_code = 0
    executor.sandbox("bob")
    assert len(api.made()) == 2 and shard_of(database, "bob").ready_at == NOW
    executor.close()


def test_an_account_deleted_during_a_setup_leaves_the_sprite_to_the_others(
    database: Database,
) -> None:
    for owner in ("ann", "bob"):
        database.create_app(owner, "notes", NOW)
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2)
    bob = executor.sandbox("bob")
    database.forget_shard("ann", NOW)
    waiting: list[str] = []
    lock_of = executor._sprite_lock

    def sprite_lock(name: str) -> Any:
        waiting.append(threading.current_thread().name)
        return lock_of(name)

    executor._sprite_lock = sprite_lock  # type: ignore[method-assign]
    said: dict[str, Exception] = {}

    def ask(owner: str) -> None:
        try:
            executor.sandbox(owner)
        except SandboxError as error:
            said[owner] = error

    real = database.shard_set_up
    cyd = threading.Thread(target=ask, args=("cyd",), name="cyd")

    def deleted_meanwhile(shard_id: int, url: str, sdk: str, now: Any) -> Shard | None:
        # Ann's account is deleted while her call sets the Sprite up, and cyd takes her seat
        # and waits for the setup.
        database.close_account("ann", NOW)
        sprites_executor(FakeSprites(), database, owners_per_sprite=2).destroy("ann")
        cyd.start()
        wait_until(lambda: "cyd" in waiting, "cyd never waited for the Sprite")
        return real(shard_id, url, sdk, now)

    database.shard_set_up = deleted_meanwhile  # type: ignore[method-assign]
    with pytest.raises(SandboxFault, match="account was deleted"):
        executor.sandbox("ann")
    cyd.join(timeout=30)
    # The Sprite was set up, once, for the others: cyd was told nothing of ann's account, and
    # bob's client speaks to the new Sprite, with its new token.
    shard = shard_of(database, "bob")
    assert shard.logins == ("bob", "cyd") and shard.ready_at == NOW
    assert said == {} and api.made() == ["cliquet-shard-one"]
    assert api.destroyed() == ["cliquet-shard-one"], "destroyed once made"
    assert sent(bob)["x-sandbox-token"] == shard.token != "token-cliquet-shard-one"
    assert executor.sandbox("bob") is bob
    executor.close()


def test_another_process_s_executor_uses_the_sprite_as_it_is(database: Database) -> None:
    # The command line runs its own executor beside the server's.
    api = FakeSprites()
    server = sprites_executor(api, database, owners_per_sprite=2)
    ann = server.sandbox("ann")
    beside = sprites_executor(api, database, owners_per_sprite=2)
    bob = beside.sandbox("bob")
    assert len(api.made()) == 1 and host(bob) == host(ann)
    assert shard_of(database, "bob").logins == ("ann", "bob")
    server.close()
    beside.close()


def test_one_probe_wakes_a_sprite_for_all_its_owners(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    api.state = "cold"
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sandbox("ann")
    executor.sandbox("bob")
    # The Sprite was just woken for ann: bob's call asks nothing more of it.
    assert api.calls == [("get", "cliquet-shard-one")]
    assert len(sandboxes.timeouts) == 1
    executor.close()


def test_a_shared_sprite_that_is_gone_is_set_up_again_for_all_its_owners(
    database: Database,
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    api.state = "warm"
    now = 1000.0
    executor = sprites_executor(
        api, database, owners_per_sprite=2, wakes=Once(COLD_AFTER, clock=lambda: now)
    )
    ann, bob = executor.sandbox("ann"), executor.sandbox("bob")
    api.missing = True
    now += COLD_AFTER + 1
    # Bob's call finds it gone: it is made once, and both clients speak to the new one.
    assert executor.sandbox("bob") is bob
    assert api.made() == ["cliquet-shard-one"]
    token = shard_of(database, "ann").token
    assert token != "token-cliquet-shard-one"
    assert sent(ann)["x-sandbox-token"] == sent(bob)["x-sandbox-token"] == token
    assert shard_of(database, "ann").logins == ("ann", "bob")
    executor.close()


# Removing an owner


def test_removing_an_owner_leaves_a_shared_sprite_to_the_others(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shard = shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    ann, bob = executor.sandbox("ann"), executor.sandbox("bob")
    api.calls.clear()
    executor.destroy("ann")
    # The Sprite is asked to remove ann, by her ID, and nothing is destroyed.
    assert sandboxes.removals == [
        (
            "cliquet-shard-one.sprites.example",
            "cliquet-shard-one",
            str(shard.owner_id("ann")),
            "ann",
        )
    ]
    assert api.destroyed() == []
    assert database.shard("ann") is None and shard_of(database, "bob").logins == ("bob",)
    # Her client is closed and forgotten, and bob keeps his.
    assert ann._closed and executor.sandbox("bob") is bob
    # Her place is free for the next owner.
    executor.sandbox("cyd")
    assert shard_of(database, "cyd").logins == ("bob", "cyd") and api.made() == []
    executor.close()


def test_removing_the_last_owner_destroys_the_sprite(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.destroy("ann")
    assert api.destroyed() == []
    executor.destroy("bob")
    # Nobody is left: the Sprite goes whole, with its record, and is asked to remove nobody.
    assert api.destroyed() == ["cliquet-shard-one"]
    assert [removal[3] for removal in sandboxes.removals] == ["ann"]
    assert database.shards() == []
    executor.close()


def test_a_removal_the_sprite_did_not_confirm_is_kept_to_be_tried_again(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    sandboxes.removal_error = SandboxAway(
        "the sandbox can't be reached. Error e-1 has the details."
    )
    with pytest.raises(SandboxAway, match="can't be reached"):
        executor.destroy("ann")
    # She is still assigned to it: nothing says she was removed.
    assert shard_of(database, "ann").logins == ("ann", "bob")
    assert api.destroyed() == []
    # So is she when Sprites can't say whether the Sprite is there.
    sandboxes.removal_error = None
    api.get_fails = True
    with pytest.raises(SandboxError, match="Sprites answered 500"):
        executor.destroy("ann")
    assert shard_of(database, "ann").logins == ("ann", "bob")
    api.get_fails = False
    executor.destroy("ann")
    assert database.shard("ann") is None and shard_of(database, "bob").logins == ("bob",)
    executor.close()


def test_an_owner_is_gone_from_a_sprite_that_is_gone(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    api.missing = True
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.destroy("ann")
    # Sprites no longer has it: there is nothing to remove her from.
    assert sandboxes.removals == [] and database.shard("ann") is None
    executor.close()


def test_a_sprite_that_was_never_set_up_keeps_nothing_of_its_owners(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    for owner in ("ann", "bob"):
        database.assign_shard(owner, "cliquet-shard-one", "token", shared_by=2)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.destroy("ann")
    assert sandboxes.removals == [] and api.calls == []
    assert shard_of(database, "bob").logins == ("bob",)
    executor.close()


@pytest.mark.parametrize("nobody_left", [False, True])
def test_an_owner_assigned_to_a_sprite_as_it_is_destroyed_gets_it_anew(
    database: Database, nobody_left: bool
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    if nobody_left:
        database.unassign_shard("ann")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    real = api.destroy

    def destroy(name: str) -> None:
        # A new owner's first call is assigned to it, then waits for its lock.
        database.assign_shard("bob", "cliquet-shard-two", "a-token", shared_by=2)
        real(name)

    api.destroy = destroy  # type: ignore[method-assign]
    if nobody_left:
        executor.bring_in_line()
    else:
        executor.destroy("ann")
    assert api.calls == [("destroy", "cliquet-shard-one")]
    api.destroy = real  # type: ignore[method-assign]
    bob = executor.sandbox("bob")
    # It was destroyed for everyone, so it is made again before bob's first call.
    assert api.made() == ["cliquet-shard-one"]
    shard = shard_of(database, "bob")
    assert (shard.name, shard.logins) == ("cliquet-shard-one", ("bob",))
    assert sent(bob)["x-sandbox-token"] == shard.token != "token-cliquet-shard-one"
    executor.close()


def test_a_last_owner_s_sprite_that_can_t_be_destroyed_keeps_its_record(
    database: Database,
) -> None:
    own_sprite(database, "ann")
    api = FakeSprites()
    api.destroy_fails = True
    executor = sprites_executor(api, database)
    with pytest.raises(SandboxError, match="Sprites answered 500"):
        executor.destroy("ann")
    assert shard_of(database, "ann").name == "cliquet-ann"
    api.destroy_fails = False
    executor.destroy("ann")
    assert database.shards() == []
    executor.close()


def test_a_deleted_account_leaves_its_shared_sprite_once_it_confirms(
    settings: Settings, database: Database, sandboxes: FakeSandboxes
) -> None:
    for owner in ("ann", "bob"):
        database.create_app(owner, "notes", NOW)
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    apps = Apps(settings, database, executor, clock=lambda: NOW)
    accounts = Accounts(apps)
    # The Sprite can't be reached: the deletion stops, with the account closed.
    sandboxes.removal_error = SandboxAway(
        "the sandbox can't be reached. Error e-1 has the details."
    )
    with pytest.raises(SandboxAway):
        accounts.delete("ann")
    assert database.person_by_login("ann") is None
    assert shard_of(database, "ann").logins == ("ann", "bob")
    assert database.deleted_logins_with_rows() == ["ann"] and accounts.left("ann")
    # The server's next start finishes it, as any deletion that stopped.
    sandboxes.removal_error = None
    assert accounts.finish() == ["ann"]
    assert [removal[3] for removal in sandboxes.removals] == ["ann", "ann"]
    assert database.shard("ann") is None and not accounts.left("ann")
    assert shard_of(database, "bob").logins == ("bob",) and api.destroyed() == []
    apps.close()
    executor.close()


# A change of the setting


def test_sharing_turned_on_destroys_each_owner_s_own_sprite_at_boot(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    for owner in ("ann", "bob", "cyd"):
        own_sprite(database, owner)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.bring_in_line()
    # Only what the database names is destroyed, and nobody is assigned yet.
    assert api.calls == [("destroy", f"cliquet-{owner}") for owner in ("ann", "bob", "cyd")]
    assert database.shards() == [] and database.sandbox_logins() == []
    assert caplog.records[0].getMessage() == (
        "sandbox cliquet-ann: destroyed, as the settings no longer ask for it: its 1 owners "
        "are assigned again at their next call"
    )
    # Each is assigned at their next call: two share a Sprite, the third starts another.
    for owner in ("cyd", "ann", "bob"):
        executor.sandbox(owner)
    assert [shard.logins for shard in database.shards()] == [("ann", "cyd"), ("bob",)]
    assert len(api.made()) == 2 and all("shard-" in name for name in api.made())
    executor.close()


def test_an_owner_who_calls_before_the_boot_s_turn_is_folded_at_once(
    database: Database,
) -> None:
    for owner in ("ann", "bob"):
        own_sprite(database, owner)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    client = executor.sandbox("bob")
    # Bob's own Sprite went first, and he is on a shared one, which ann's is not.
    assert api.destroyed()[0] == "cliquet-bob"
    shard = shard_of(database, "bob")
    assert shard.shared and host(client) == f"{shard.name}.sprites.example"
    assert shard_of(database, "ann").name == "cliquet-ann"
    # The boot's turn then finds only ann's to fold.
    api.calls.clear()
    executor.bring_in_line()
    assert api.calls == [("destroy", "cliquet-ann")]
    executor.close()


def test_one_owner_per_sprite_keeps_every_owner_s_own_as_it_is(database: Database) -> None:
    for owner in ("ann", "bob"):
        own_sprite(database, owner)
    api = FakeSprites()
    executor = sprites_executor(api, database)
    executor.bring_in_line()
    assert api.calls == []
    assert [shard.name for shard in database.shards()] == ["cliquet-ann", "cliquet-bob"]
    assert host(executor.sandbox("ann")) == "cliquet-ann.sprites.example"
    assert api.made() == []
    executor.close()


def test_a_lower_setting_sheds_the_owners_beyond_it(
    database: Database, sandboxes: FakeSandboxes, caplog: pytest.LogCaptureFixture
) -> None:
    shard = shared_sprite(database, "cliquet-shard-one", "ann", "bob", "cyd", "dee")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        executor.bring_in_line()
    # The first two stay. The Sprite removes the others, and nothing is destroyed.
    assert [removal[3] for removal in sandboxes.removals] == ["cyd", "dee"]
    assert sandboxes.removals[0][:3] == (
        "cliquet-shard-one.sprites.example",
        "cliquet-shard-one",
        str(shard.owner_id("cyd")),
    )
    assert api.destroyed() == [] and shard_of(database, "ann").logins == ("ann", "bob")
    assert database.shard("cyd") is None
    assert (
        "sandbox cliquet-shard-one: cyd leaves it, as it holds more than 2 owners, and is "
        "assigned again at their next call" in [record.getMessage() for record in caplog.records]
    )
    # Each is assigned again at their next call, to a Sprite with room.
    executor.sandbox("dee")
    executor.sandbox("cyd")
    assert [one.logins for one in database.shards()] == [("ann", "bob"), ("cyd", "dee")]
    executor.close()


def test_back_to_one_owner_per_sprite_leaves_each_shared_sprite_to_its_first_owner(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database)
    # Bob calls before the boot's turn: he leaves the shared Sprite for one of his own.
    bob = executor.sandbox("bob")
    assert [removal[3] for removal in sandboxes.removals] == ["bob"]
    assert host(bob) == "cliquet-bob.sprites.example" and api.made() == ["cliquet-bob"]
    assert not shard_of(database, "bob").shared
    executor.bring_in_line()
    # Ann keeps the Sprite she has, under its name: nothing of hers is set up again.
    ann = executor.sandbox("ann")
    assert host(ann) == "cliquet-shard-one.sprites.example"
    assert api.made() == ["cliquet-bob"] and api.destroyed() == ["cliquet-bob"]
    assert shard_of(database, "ann").logins == ("ann",)
    # Raised again, the Sprite ann kept has room, and bob's own is folded.
    again = sprites_executor(api, database, owners_per_sprite=2)
    again.bring_in_line()
    assert api.destroyed()[-1] == "cliquet-bob"
    again.sandbox("bob")
    assert shard_of(database, "bob").logins == ("ann", "bob")
    executor.close()
    again.close()


def test_an_owner_a_sprite_can_t_remove_stays_on_it_until_the_next_start(
    database: Database, sandboxes: FakeSandboxes, caplog: pytest.LogCaptureFixture
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob", "cyd")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    sandboxes.removal_error = SandboxAway(
        "the sandbox can't be reached. Error e-1 has the details."
    )
    with caplog.at_level(logging.WARNING, logger="cliquet_server.executor.sprites"):
        executor.bring_in_line()
    assert [record.getMessage() for record in caplog.records] == [
        "sandbox cliquet-shard-one: not brought in line at boot: the sandbox can't be reached. "
        "Error e-1 has the details."
    ]
    assert shard_of(database, "cyd").logins == ("ann", "bob", "cyd")
    sandboxes.removal_error = None
    executor.bring_in_line()
    assert database.shard("cyd") is None
    executor.close()


def test_a_sprite_nobody_is_assigned_to_is_destroyed_at_boot(database: Database) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    database.unassign_shard("ann")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.bring_in_line()
    assert api.calls == [("destroy", "cliquet-shard-one")] and database.shards() == []
    executor.close()


def test_a_shared_sprite_named_with_another_prefix_is_folded(database: Database) -> None:
    shared_sprite(database, "other-shard-one", "ann", "bob")
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sandbox("bob")
    assert api.destroyed()[0] == "other-shard-one"
    assert shard_of(database, "bob").name.startswith("cliquet-shard-")
    assert database.shard("ann") is None
    executor.close()


def test_the_server_s_start_brings_the_sprites_in_line_without_waiting(
    database: Database,
) -> None:
    own_sprite(database, "ann")
    api = FakeSprites()
    held = threading.Event()
    real = api.destroy

    def slow(name: str) -> None:
        assert held.wait(timeout=30)
        real(name)

    api.destroy = slow  # type: ignore[method-assign]
    executor = sprites_executor(api, database, owners_per_sprite=2)
    # The start goes on while Sprites is slow: the keeper works in its own thread.
    executor.sweep({"ann"})
    assert api.calls == [] and shard_of(database, "ann").name == "cliquet-ann"
    held.set()
    wait_until(lambda: database.shards() == [], "ann's own Sprite was never folded")
    assert api.calls == [("destroy", "cliquet-ann")]
    # Asked again, as nothing does, it starts no second keeper.
    keeper = executor._keeper
    executor.sweep(set())
    assert executor._keeper is keeper
    executor.close()
    assert keeper is not None
    keeper.join(timeout=30)
    assert not keeper.is_alive()


# Setting a Sprite up again, once idle


def test_a_forgotten_sprite_is_set_up_again_once_its_calls_have_ended(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2, held_for=0.05)
    ann, bob = executor.sandbox("ann"), executor.sandbox("bob")
    api.calls.clear()
    # Nothing was asked: nothing is set up again.
    executor.rebuild_forgotten()
    assert api.calls == []

    # One of ann's calls runs when the operator asks, through bob's login.
    with caplog.at_level(logging.INFO, logger="cliquet_server.executor.sprites"):
        with ann._calls():
            marked = database.forget_shard("bob", NOW + timedelta(minutes=1))
            assert marked is not None and marked.logins == ("ann", "bob")
            rebuild = threading.Thread(target=executor.rebuild_forgotten)
            rebuild.start()
            # It waits for the call: the Sprite is as it was, and new calls are held back.
            traffic = executor._traffic_in("cliquet-shard-one")
            wait_until(lambda: traffic.held, "new calls were never held back")
            with pytest.raises(SandboxAway) as held, bob._calls():
                pass
            assert str(held.value) == REBUILDING and held.value.passes
            assert api.calls == [] and rebuild.is_alive()
        # The call ends: the Sprite is made anew, under its name, with a new token.
        rebuild.join(timeout=30)
    assert not rebuild.is_alive()
    assert api.made() == ["cliquet-shard-one"]
    assert "sandbox cliquet-shard-one: asked to be set up again, with its 2 owners" in [
        record.getMessage() for record in caplog.records
    ]
    shard = shard_of(database, "ann")
    assert (shard.forgotten_at, shard.ready_at, shard.logins) == (None, NOW, ("ann", "bob"))
    assert shard.token != "token-cliquet-shard-one"
    # Both owners' clients, which their started apps hold, speak to the new one, and calls
    # pass again.
    for client in (ann, bob):
        assert sent(client)["x-sandbox-token"] == shard.token
    assert executor.sandbox("ann") is ann
    with bob._calls():
        pass
    # It was asked once: the next minute's turn does nothing.
    api.calls.clear()
    executor.rebuild_forgotten()
    assert api.calls == []
    executor.close()


def test_a_call_waits_a_moment_for_a_sprite_that_is_set_up_again(database: Database) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2, held_for=30)
    ann = executor.sandbox("ann")
    traffic = executor._traffic_in("cliquet-shard-one")
    entered = threading.Event()

    def call() -> None:
        with ann._calls():
            entered.set()

    with traffic.hold(30) as idle:
        assert idle
        waiting = threading.Thread(target=call)
        waiting.start()
        # Held back, it has not begun.
        assert not entered.wait(timeout=0.05)
    # The Sprite takes calls again: it goes through, with no error.
    assert entered.wait(timeout=30)
    waiting.join(timeout=30)
    executor.close()


def test_a_sprite_whose_calls_never_end_is_set_up_again_all_the_same(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2, idle_wait=0.05)
    ann = executor.sandbox("ann")
    with ann._calls():
        database.forget_shard("ann", NOW)
        with caplog.at_level(logging.WARNING, logger="cliquet_server.executor.sprites"):
            executor.rebuild_forgotten()
    assert api.made() == ["cliquet-shard-one"]
    assert [record.getMessage() for record in caplog.records] == [
        "sandbox cliquet-shard-one: calls still ran in it after 0 s, and are cut off"
    ]
    executor.close()


def test_a_running_server_reads_what_was_forgotten_each_minute(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cliquet_server.executor import sprites

    monkeypatch.setattr(sprites, "FORGOTTEN_READ_EVERY", 0.01)
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2)
    ann = executor.sandbox("ann")
    executor.sweep(set())
    assert api.made() == []
    # The command line marks it in the database, from its own process.
    database.forget_shard("ann", NOW)
    wait_until(lambda: api.made() == ["cliquet-shard-one"], "it was never set up again")
    # The client the owner's started apps hold speaks to the new one, with its new token.
    wait_until(
        lambda: sent(ann)["x-sandbox-token"] == shard_of(database, "ann").token,
        "ann's client was never pointed at the new Sprite",
    )
    assert shard_of(database, "ann").token != "token-cliquet-shard-one"
    executor.close()


@pytest.mark.parametrize("read", ["shards", "forgotten_shards"])
def test_a_read_of_the_database_that_fails_stops_no_later_turn(
    database: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, read: str
) -> None:
    from cliquet_server.executor import sprites

    monkeypatch.setattr(sprites, "FORGOTTEN_READ_EVERY", 0.01)
    shared_sprite(database, "cliquet-shard-one", "ann")
    database.forget_shard("ann", NOW)
    real = getattr(database, read)
    failed: list[OperationalError] = []

    def fails_once() -> list[Shard]:
        if failed:
            return real()
        failed.append(OperationalError("SELECT", {}, Exception("the database is locked")))
        raise failed[0]

    monkeypatch.setattr(database, read, fails_once)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sweep(set())
    wait_until(lambda: api.made() == ["cliquet-shard-one"], "it was never set up again")
    assert one_unexpected(caplog, OperationalError).getMessage() == (
        "unexpected: the Sprites weren't kept in line"
    )
    executor.close()


@pytest.mark.parametrize("turn", ["bring_in_line", "rebuild_forgotten", "_look_for"])
def test_what_a_stop_of_the_server_cuts_off_is_not_unexpected(
    database: Database, caplog: pytest.LogCaptureFixture, turn: str
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sandbox("ann")
    # One Sprite to set up again, and one to destroy, as the settings no longer ask for it.
    database.forget_shard("ann", NOW)
    own_sprite(database, "cyd")

    def cut_off(name: str) -> None:
        executor.close()
        raise RuntimeError("Cannot send a request, as the client has been closed.")

    api.destroy = cut_off  # type: ignore[method-assign]
    if turn == "_look_for":
        executor._look_for("cliquet-shard-one")
    else:
        getattr(executor, turn)()
    assert ("close", "") in api.calls
    assert unexpected(caplog) == []


def test_a_sprite_forgotten_while_no_server_ran_is_set_up_again_at_the_next_start(
    database: Database,
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    own_sprite(database, "cyd")
    database.forget_shard("ann", NOW)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    executor.sweep(set())
    # At the start, with no call to wait for: cyd's own is folded, and the marked one made. Its
    # mark is cleared just before it is made, so wait for the making itself.
    wait_until(lambda: api.made() == ["cliquet-shard-one"], "it was never set up again")
    assert shard_of(database, "ann").forgotten_at is None and api.destroyed()[0] == "cliquet-cyd"
    executor.close()


def test_an_owner_s_call_sets_a_forgotten_sprite_up_before_the_server_s_turn(
    database: Database,
) -> None:
    own_sprite(database, "ann")
    database.forget_shard("ann", NOW)
    api = FakeSprites()
    executor = sprites_executor(api, database)
    client = executor.sandbox("ann")
    assert api.made() == ["cliquet-ann"]
    shard = shard_of(database, "ann")
    assert shard.forgotten_at is None and shard.token != "sandbox-token"
    assert sent(client)["x-sandbox-token"] == shard.token
    executor.close()


def test_a_forgotten_sprite_whose_setup_fails_is_tried_again_by_its_next_call(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    executor = sprites_executor(api, database, owners_per_sprite=2)
    ann = executor.sandbox("ann")
    database.forget_shard("ann", NOW)
    api.setup_code, api.setup_output = 1, "it went boom"
    with caplog.at_level(logging.ERROR, logger="cliquet_server.executor.sprites"):
        executor.rebuild_forgotten()
    assert caplog.records[0].getMessage() == (
        "unexpected: sandbox cliquet-shard-one wasn't set up again"
    )
    # It is not ready, and no longer asked for: the server's turn doesn't make it each minute.
    shard = shard_of(database, "ann")
    assert (shard.ready_at, shard.forgotten_at) == (None, None)
    made = len(api.made())
    executor.rebuild_forgotten()
    assert len(api.made()) == made
    # Calls pass again, and the first that fails has it looked for, and set up.
    assert ann._lost is not None
    with ann._calls():
        pass
    api.setup_code = 0
    ann._lost()
    checked("cliquet-shard-one")
    assert shard_of(database, "ann").ready_at == NOW and len(api.made()) == made + 1
    assert sent(ann)["x-sandbox-token"] == shard_of(database, "ann").token
    executor.close()


def test_a_forgotten_sprite_stays_asked_for_while_sprites_is_away(
    database: Database, caplog: pytest.LogCaptureFixture
) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    away = SandboxAway("can't reach Sprites. Error e-1 has the details.")

    def destroy(name: str) -> None:
        if away is not None:
            raise away

    api.destroy = destroy  # type: ignore[method-assign]
    executor = sprites_executor(api, database, owners_per_sprite=2)
    database.forget_shard("ann", NOW)
    with caplog.at_level(logging.WARNING, logger="cliquet_server.executor.sprites"):
        executor.rebuild_forgotten()
    assert [record.getMessage() for record in caplog.records] == [
        "sandbox cliquet-shard-one: not set up again yet: can't reach Sprites. Error e-1 has "
        "the details."
    ]
    # Nothing was touched: it is as it was, still asked for, and the next minute tries again.
    shard = shard_of(database, "ann")
    assert (shard.ready_at, shard.forgotten_at, shard.token) == (
        NOW,
        NOW,
        "token-cliquet-shard-one",
    )
    away = None
    executor.rebuild_forgotten()
    assert shard_of(database, "ann").forgotten_at is None and api.made() == ["cliquet-shard-one"]
    executor.close()


def test_a_shared_sprite_hears_each_owner_and_refuses_a_call_for_another_shard(
    database: Database, sandboxes: FakeSandboxes
) -> None:
    # Through the wire: what the sandbox receives, and what its refusal does.
    sandboxes.real = True
    shard = shared_sprite(database, "cliquet-shard-one", "ann", "bob")
    # The shard the sandbox at that address is: another, once it was set up for another server.
    serves = ["cliquet-shard-one"]
    received: list[tuple[str, str | None, str | None, str | None]] = []

    def sandbox(request: httpx.Request) -> httpx.Response:
        named = request.headers.get("x-sandbox-shard")
        token = request.headers.get("x-sandbox-token")
        owner = request.headers.get("x-sandbox-owner-id")
        received.append((request.url.path, named, owner, token))
        if request.url.path == "/health":
            health = {"ok": True, "sdk": cliquet.__version__, "launcher": True}
            return httpx.Response(200, json={**health, "shard": serves[0]})
        if named != serves[0]:
            return httpx.Response(421, json={"error": f"this sandbox is {serves[0]}"})
        return httpx.Response(200, json={"result": [owner]})

    api = FakeSprites()
    api.state = "warm"
    made = api.create

    def create(name: str) -> dict[str, Any]:
        serves[0] = name  # the Sprite made anew is the shard it is told
        return made(name)

    api.create = create  # type: ignore[method-assign]
    executor = sprites_executor(
        api, database, owners_per_sprite=2, transport=httpx.MockTransport(sandbox)
    )
    ann, bob = executor.sandbox("ann"), executor.sandbox("bob")
    request = {"op": "query"}
    ann_id, bob_id = str(shard.owner_id("ann")), str(shard.owner_id("bob"))
    assert ann.run("ann", "notes", "v1", request) == {"result": [ann_id]}
    assert bob.run("bob", "notes", "v1", request) == {"result": [bob_id]}
    # Each owner's call names them by their ID, and the Sprite as the shard it is meant for.
    calls = [one for one in received if one[0] != "/health"]
    assert calls == [
        ("/apps/ann/notes/versions/v1/run", "cliquet-shard-one", ann_id, shard.token),
        ("/apps/bob/notes/versions/v1/run", "cliquet-shard-one", bob_id, shard.token),
    ]
    # The sandbox at that address is now another shard: it refuses, and does nothing.
    serves[0] = "cliquet-shard-elsewhere"
    with pytest.raises(WrongShard):
        ann.run("ann", "notes", "v1", request)
    # The refusal had the Sprite looked for, in the background: it answers as another
    # sandbox, so it is set up anew, and both owners' clients follow it.
    checked("cliquet-shard-one")
    assert api.made() == ["cliquet-shard-one"]
    token = shard_of(database, "ann").token
    assert token != shard.token
    received.clear()
    assert bob.run("bob", "notes", "v1", request) == {"result": [bob_id]}
    assert received == [
        ("/apps/bob/notes/versions/v1/run", "cliquet-shard-one", bob_id, token),
    ]
    executor.close()


def test_a_client_follows_a_sprite_another_process_set_up_again(database: Database) -> None:
    shared_sprite(database, "cliquet-shard-one", "ann")
    api = FakeSprites()
    api.state = "warm"
    server = sprites_executor(api, database, owners_per_sprite=2)
    ann = server.sandbox("ann")
    # The command line's executor finds the mark first, and sets the Sprite up again.
    database.forget_shard("ann", NOW)
    beside = sprites_executor(api, database, owners_per_sprite=2)
    beside.sandbox("ann")
    token = shard_of(database, "ann").token
    assert sent(ann)["x-sandbox-token"] != token
    # The server's next failed call has its client pointed at it, and nothing made again.
    assert ann._lost is not None
    ann._lost()
    checked("cliquet-shard-one")
    assert sent(ann)["x-sandbox-token"] == token and len(api.made()) == 1
    server.close()
    beside.close()


def test_a_deleted_owner_s_account_is_refused_a_sprite(database: Database) -> None:
    database.create_app("ann", "notes", NOW)
    database.close_account("ann", NOW)
    executor = sprites_executor(FakeSprites(), database, owners_per_sprite=2)
    with pytest.raises(SandboxFault, match="account was deleted"):
        executor.sandbox("ann")
    assert database.shards() == []
    executor.close()


# Sandbox time


def test_two_owners_of_one_sprite_are_each_counted_their_own_sandbox_time(
    settings: Settings, database: Database
) -> None:
    for owner in ("ann", "bob"):
        database.create_app(owner, "notes", NOW)
    api = FakeSprites()
    executor = sprites_executor(api, database, owners_per_sprite=2)
    moment = [NOW]
    meter = SandboxTime(
        database, per_owner=60, per_server=None, base_url="http://x", clock=lambda: moment[0]
    )
    apps = Apps(settings, database, executor, clock=lambda: moment[0], meter=meter)
    assert host(executor.sandbox("ann")) == host(executor.sandbox("bob"))

    def later(seconds: int) -> None:
        moment[0] += timedelta(seconds=seconds)

    # Ann's call runs for 50 s, and bob's for the 20 s in its middle, in the same Sprite.
    with apps.busy("ann"):
        later(10)
        with apps.busy("bob"):
            later(20)
        later(20)
    assert (meter.used("ann"), meter.used("bob")) == (50.0, 20.0)
    # Two calls of one owner that overlap count once, whoever else runs meanwhile.
    with apps.busy("bob"), apps.busy("ann"), apps.busy("bob"):
        later(30)
    assert (meter.used("ann"), meter.used("bob")) == (80.0, 50.0)
    meter.write()
    assert database.sandbox_time("2026-11") == {"ann": 80, "bob": 50}
    apps.close()
    executor.close()
