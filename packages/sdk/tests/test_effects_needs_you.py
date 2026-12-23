"""What needs you lists effects: waiting, failed and ambiguous ones, for their roles and the
owner, until they are done, claimed again or freed, or the owner dismisses them."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from effects_app import ACCOUNT_OWNER, KEY, OTHER, OWNER, RUN_A, UNTIL, Office, office_at
from test_runtime import NOW

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet import tools
from cliquet.errors import Denied
from cliquet.roles import access
from cliquet.runtime import Caller, count_needs_you

ASKED = NOW.isoformat()


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def items(office: Office, caller: Caller = OWNER) -> list[dict[str, Any]]:
    """What needs the caller now, checked against its count, from the runtime and the files."""
    found = office.rt.needs_you(caller)
    count = office.rt.needs_you_count(caller)
    assert count == len(found["items"]) + found["more"] + found["not_kept"]
    owner = office.rt.is_owner(caller)
    roles = [] if owner or caller.role is None else [caller.role]
    counted = count_needs_you(
        office.rt.manifest,
        office.rt.store.data_dir,
        office.rt.store.git_dir,
        owner=owner,
        roles=roles,
        now=office.clock[0],
    )
    assert counted == count
    return found["items"]


def test_a_waiting_effect_needs_its_roles_and_the_owner(office: Office) -> None:
    office.tell()
    path = office.rt.outbox.path(KEY)
    assert path is not None
    # Cut off before its state was written: settled as waiting once read under the lock.
    path.unlink()
    office.tell()
    item = {
        "source": "effect",
        "key": KEY,
        "roles": ["communication"],
        "since": ASKED,
        "what": f"{KEY} was asked for at {ASKED}, and nobody performs it: claim it with "
        "cliquet.take_claim, perform it, then report it, or undo the change that asked for it.",
    }
    assert items(office) == items(office, OTHER) == [item]
    assert items(office, ACCOUNT_OWNER) == []
    # Once the claim the cut-off write took ends, it stays waiting, then claimed, needs nobody.
    office.at(16)
    assert [one["key"] for one in items(office)] == [KEY]
    taken = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(taken, cl.Record) and items(office) == []


def test_a_claimed_effect_needs_nobody_and_turns_ambiguous(office: Office) -> None:
    office.tell()
    assert items(office) == []
    office.at(16)
    (item,) = items(office, OTHER)
    assert (item["key"], item["since"]) == (KEY, UNTIL)
    assert item["what"] == (
        f"{KEY}'s claim ended at {UNTIL} without a report, so it may have gone out: check "
        f'whether it was performed, then report it with cliquet.effect_done(key="{KEY}") or '
        f'cliquet.effect_failed(key="{KEY}").'
    )
    office.rt.report(OTHER, fx.DONE, key=KEY, result={"checked": "sent mail"})
    assert items(office) == []


def test_an_effect_released_early_is_ambiguous_since_its_release(office: Office) -> None:
    office.claimed()
    released = office.at(4)
    office.rt.release_claim(OWNER, key=KEY)
    (item,) = items(office)
    assert item["since"] == released.isoformat()
    # It is one item: the claim drops nothing of its own.
    office.at(30)
    office.rt.claims.sweep(office.clock[0])
    assert [one["source"] for one in items(office)] == ["effect"]


def test_a_failed_effect_needs_you_until_claimed_again_or_undone(office: Office) -> None:
    done = office.tell()
    claim = (done.effects or [{}])[0]["claim"]
    reported = office.at(3)
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    (item,) = items(office, OTHER)
    assert item["since"] == reported.isoformat()
    assert item["what"].startswith(f"{KEY} was reported failed at {reported.isoformat()}: mailbox")
    assert done.commit is not None
    office.rt.revert(RUN_A, done.commit)
    assert items(office) == []


def test_the_owner_dismisses_an_effect_until_its_status_changes(office: Office) -> None:
    claim = office.claimed()
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    with pytest.raises(Denied):
        office.rt.dismiss(OTHER, KEY)
    assert office.rt.dismiss(OWNER, KEY) is True
    assert office.rt.dismiss(OWNER, KEY) is False
    assert items(office) == items(office, OTHER) == []
    assert office.state().status == fx.FAILED
    # Claimed again, then unreported: it needs you again.
    office.at(5)
    office.rt.take_claim(OTHER, [KEY])
    assert office.rt.dismiss(OWNER, KEY) is False
    office.at(21)
    assert [one["key"] for one in items(office)] == [KEY]
    assert office.rt.dismiss(OWNER, "tell_customer:d-8") is False


def test_needs_you_is_a_function_of_an_app_with_an_effect(office: Office) -> None:
    def names(role: str, owner: bool = False) -> list[str]:
        usable = access(office.rt.manifest, role, owner=owner)
        wanted = ("needs_you", "dismiss")
        return [tool.name for tool in tools.built_ins(usable) if tool.name in wanted]

    assert names("communication") == ["needs_you"]
    assert names("owner", owner=True) == ["needs_you", "dismiss"]


class Uneffecting:
    """The app's engine, as a version that no longer has its effect."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.manifest = {
            **engine.manifest,
            "actions": [
                {key: value for key, value in action.items() if key not in ("effect", "completes")}
                for action in engine.manifest["actions"]
            ],
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)


def test_a_version_without_the_effect_hides_its_effects(office: Office) -> None:
    claim = office.claimed()
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    assert len(items(office)) == 1
    engine = office.rt.engine
    office.rt.new_version(Uneffecting(engine))  # ty: ignore[invalid-argument-type]
    assert office.rt.needs_you(OWNER)["items"] == []
    assert office.rt.needs_you_count(OWNER) == 0
    assert office.rt.effects_for_view(OWNER) == []
    assert not office.rt.dismiss(OWNER, KEY)
    with pytest.raises(Denied):
        office.rt.report(OWNER, fx.DONE, key=KEY, result=None)
    # Hidden, never deleted: the version that has it again shows it.
    office.rt.new_version(engine)
    assert [item["key"] for item in items(office)] == [KEY]
