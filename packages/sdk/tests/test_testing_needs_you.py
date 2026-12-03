"""The harness reads what needs each caller, so an app's tests can show that a run that drops
a request leaves it there for the right roles, and that a completion takes it off: the morning
of issue #29, an investigation routine whose run crashes."""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import WriteApp, module_name
from tally_app import tally
from test_needs_you import COMMITMENTS

from cliquet.manifest import load_app
from cliquet.testing import Connection, Denied, InvalidArguments, World, given

# 07:00 in Paris, where the routine runs.
NOW = datetime(2026, 11, 10, 7, 0, tzinfo=ZoneInfo("Europe/Paris"))
NOTHING: dict[str, Any] = {"items": [], "more": 0, "not_kept": 0}


def office(write_app: WriteApp) -> tuple[Any, World]:
    """The commitments app, and a world of it whose owner is sam."""
    path = write_app(COMMITMENTS, header="")
    m = load_app(path, module_name(path)).module
    return m, given(m.commitments, {"log.txt": ""}, now=NOW, owner="sam")


def run(world: World, token: str) -> Connection:
    """A run of the investigation routine, with its own token."""
    return world.connect("investigator", id="robin", token_id=token)


def keys(connection: Connection) -> list[str]:
    """The keys of what needs this caller, oldest first."""
    return [item["key"] for item in connection.needs_you()["items"]]


def test_a_dropped_investigation_waits_for_the_right_roles_until_completed(
    write_app: WriteApp,
) -> None:
    m, world = office(write_app)
    owner = world.connect("owner", id="sam")
    product = world.connect("product_owner", id="pat")
    # Run A claims r-12, then crashes: its claim expires at 07:30.
    run(world, "tok-a").take_claim(["investigation:r-12"])
    assert owner.needs_you() == NOTHING
    world.advance(minutes=30)
    dropped = {
        "source": "claim",
        "key": "investigation:r-12",
        "roles": ["investigator"],
        "since": "2026-11-10T07:30:00+01:00",
        "what": "investigation:r-12 was dropped at 2026-11-10T07:30:00+01:00, when its claim "
        "expired, before it was completed: claim it again, or complete it.",
    }
    listed = {"items": [dropped], "more": 0, "not_kept": 0}
    # The owner and the investigators see it; a product owner, who can't claim it, doesn't.
    assert owner.needs_you() == run(world, "tok-b").needs_you() == listed
    assert product.needs_you() == NOTHING
    # At 07:45 run B claims it and records its findings: once kept, it is off the list, and
    # B's claim, holding nothing else, ended.
    world.advance(minutes=15)
    b = run(world, "tok-b").take_claim(["investigation:r-12"])
    b.call(m.record_findings, request="r-12", findings="Asked by 3 customers").expect_ok()
    assert owner.needs_you() == NOTHING
    run(world, "tok-c").take_claim(["investigation:r-12"]).release()
    # Released unfinished, it is dropped again; a decision, which claims nothing, takes it off
    # with the decision's own key.
    assert keys(owner) == ["investigation:r-12"]
    product.call(m.decide, request="r-12", decision="later").expect_ok()
    assert owner.needs_you() == NOTHING


def test_the_owner_dismisses_what_nothing_can_complete(write_app: WriteApp) -> None:
    _, world = office(write_app)
    owner = world.connect("owner", id="sam")
    investigator = run(world, "tok-a")
    investigator.take_claim(["investigation:typo", "investigation:r-13"]).release()
    assert keys(owner) == ["investigation:r-13", "investigation:typo"]
    assert owner.needs_you(limit=1)["more"] == 1
    with pytest.raises(Denied, match="Only the app's owner may dismiss"):
        investigator.dismiss("investigation:typo")
    assert owner.dismiss("investigation:typo") is True
    assert owner.dismiss("investigation:typo") is False
    assert keys(investigator) == ["investigation:r-13"]
    for limit in (0, 101):
        with pytest.raises(InvalidArguments, match="from 1 to 100"):
            owner.needs_you(limit=limit)


def test_an_app_whose_actions_complete_nothing_has_no_list() -> None:
    owner = given(tally, {"amounts.txt": "1\n"}, now=NOW).connect()
    for reading in (owner.needs_you, lambda: owner.dismiss("item:tea")):
        with pytest.raises(TypeError, match="No action of tally completes anything"):
            reading()
