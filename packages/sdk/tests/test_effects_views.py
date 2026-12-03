"""Queries and views see effects, as `ctx.effects`: a ticket's screen shows "sent 07:02" or
"failed: mailbox full", to those who may see each effect, and an app with no effect sees none."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import HEADER
from effects_app import ACCOUNT_OWNER, KEY, OTHER, OWNER, READER, RUN_A, Office, office_at
from test_runtime import make_app

from cliquet import effects as fx
from cliquet.context import Caller


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def outbox(office: Office, caller: Caller = OWNER) -> str:
    """The items of the outbox view, as the caller's browser gets it."""
    return str(office.rt.view(caller, "outbox"))


def test_a_view_shows_each_effect_s_status(office: Office) -> None:
    office.rt.call(ACCOUNT_OWNER, "approve_message", {"draft": "m-12"})
    claim = office.claimed("d-7")
    assert "d-7: claimed until 18:45" in outbox(office)
    office.at(2)
    office.rt.report(RUN_A, fx.DONE, claim, result={"message_id": "m-91"})
    office.at(5)
    other = office.claimed("d-9")
    office.at(7)
    office.rt.report(RUN_A, fx.FAILED, other, reason="mailbox full")
    screen = outbox(office)
    # Those not done first, then those done: sent at 18:32, in the app's zone.
    assert screen.index("d-9: failed: mailbox full") < screen.index("d-7: done 18:32")
    # Its roles see it as the owner does; anyone else sees none.
    assert outbox(office, OTHER) == screen
    for caller in (ACCOUNT_OWNER, READER):
        assert "d-7" not in outbox(office, caller)


def test_a_query_sees_each_effect_since_its_status_began(office: Office) -> None:
    office.claimed("d-7")
    asked = "2026-11-10T18:30:00+01:00"
    assert office.rt.query_json(OWNER, "sent", {}) == [f"{KEY} claimed {asked} None"]
    # Unreported, it is ambiguous since its claim ended.
    office.at(16)
    assert office.rt.query_json(OWNER, "sent", {}) == [
        f"{KEY} ambiguous 2026-11-10T18:45:00+01:00 None"
    ]
    office.rt.report(OTHER, fx.DONE, key=KEY, result={"checked": "sent mail"})
    assert office.rt.query_json(OWNER, "sent", {}) == [
        f"{KEY} done 2026-11-10T18:46:00+01:00 {{'checked': 'sent mail'}}"
    ]


def test_what_changed_since_is_the_data_s_not_the_effects(office: Office) -> None:
    before = office.rt.version(OWNER)
    office.tell("d-7")
    # Both sides see the effect as it is now: only the data changed, and `sent` reads none.
    changes = office.rt.changes_since(OWNER, "sent", {}, before)
    assert changes["added"] == changes["removed"] == []


def test_reading_effects_writes_nothing(office: Office) -> None:
    office.tell("d-7")
    office.at(16)
    state = office.state()
    office.rt.query_json(OWNER, "sent", {})
    outbox(office)
    assert office.state() == state and state.status == fx.CLAIMED


# An app with no effect: its query reads what `ctx.effects` holds.
NO_EFFECT = (
    HEADER
    + """\
\"\"\"A count, with no effect.\"\"\"

from cliquet import App, QueryContext

counter = App("counter", files=["count.txt"])


@counter.query()
def seen(ctx: QueryContext) -> str:
    \"\"\"What the query sees of effects.\"\"\"
    return repr(ctx.effects)
"""
)


def test_an_app_with_no_effect_sees_none(tmp_path: Path) -> None:
    rt = make_app(tmp_path / "counter", NO_EFFECT, {"count.txt": "0"})
    assert rt.query_json(Caller("sam", None), "seen", {}) == "()"
