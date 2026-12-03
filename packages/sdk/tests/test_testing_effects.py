"""The harness runs an app with effects as the runtime does, so an app's tests can show what a
call asked for, that a repeat sends nothing new, and that an unreported effect turns ambiguous:
the customer commitments of issue #27."""

from typing import Any

import pytest
from conftest import WriteApp, module_name
from effects_app import COMMITMENTS, DATA, KEY
from test_runtime import NOW

from cliquet.manifest import load_app
from cliquet.testing import Connection, World, given


@pytest.fixture
def office(write_app: WriteApp) -> tuple[Any, World]:
    """The commitments app, and a world of it whose owner is sam."""
    path = write_app(COMMITMENTS, header="")
    m = load_app(path, module_name(path)).module
    return m, given(m.commitments, dict(DATA), now=NOW, owner="sam")


def run(world: World, token: str = "tok-a") -> Connection:
    """A run of the communication routine, with its token."""
    return world.connect("communication", id="robin", token_id=token)


def test_an_app_with_an_effect_lists_and_dismisses_what_needs_you(
    office: tuple[Any, World],
) -> None:
    m, world = office
    owner = world.connect("owner", id="sam")
    run(world).call(m.tell_customer, decision="d-7", draft="m-12").expect_ok()
    assert owner.needs_you()["items"] == []
    # The owner stops it early: whatever went out, it is ambiguous.
    owner.release_claim(KEY)
    (item,) = owner.needs_you()["items"]
    assert (item["source"], item["key"]) == ("effect", KEY)
    assert owner.dismiss(KEY) is True
    assert owner.needs_you()["items"] == []
